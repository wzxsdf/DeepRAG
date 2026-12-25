# ponytail: Repository层 — 手写SQL(不用ORM), 返领域模型, 按实体分; 接MySQLStore执行层
# 收敛: API层内联SQL + worker内联UPDATE + 运行时DDL(ensure_schema); MySQLStore退化为纯执行层
# 编排(purge/delete_kb跨存储)留模块函数(不抽Service, YAGNI), 只下沉SQL到此

from datetime import datetime

from src.domain.models import (
    ConversationMessage,
    ConversationSummary,
    DocumentDetail,
    DocumentListItem,
    KBWithCount,
    KnowledgeBase,
    User,
)
from src.storage.mysql import MySQLStore


async def _ensure_index(mysql: MySQLStore, table: str, index_name: str, cols_sql: str):
    """幂等建二级索引(架构优化③): MySQL无CREATE INDEX IF NOT EXISTS, SHOW INDEX探测后再建.
    失败仅告警不阻塞启动(并发启动竞态/权限不足等, 索引缺失只影响性能不影响正确性)."""
    existing = await mysql.fetch(f"SHOW INDEX FROM {table} WHERE Key_name=%s", index_name)
    if existing:
        return
    try:
        await mysql.execute(f"CREATE INDEX {index_name} ON {table} ({cols_sql})")
        from src.core.logging import log
        log.info("index_created", table=table, index=index_name)
    except Exception as e:
        from src.core.logging import log
        log.warning("index_create_failed", table=table, index=index_name,
                    error=type(e).__name__, msg=str(e))


class UserRepository:
    def __init__(self, mysql: MySQLStore):
        self._m = mysql

    async def ensure_schema(self):
        """收敛运行时DDL: seed default tenant + users补name/password_hash列(幂等). 替代auth._ensure_users_schema."""
        await self._m.execute("INSERT IGNORE INTO tenants (id, name) VALUES ('default', 'Default Tenant')")
        cols = {r["Field"] for r in await self._m.fetch("SHOW COLUMNS FROM users")}
        if "name" not in cols:
            await self._m.execute("ALTER TABLE users ADD COLUMN name VARCHAR(100) DEFAULT ''")
        if "password_hash" not in cols:
            await self._m.execute("ALTER TABLE users ADD COLUMN password_hash VARCHAR(100)")
        # ponytail: MCP接入令牌登记(20261206) — 只存指纹; 单活: 重新生成即覆盖, 旧令牌立即失效
        if "mcp_token_hash" not in cols:
            await self._m.execute("ALTER TABLE users ADD COLUMN mcp_token_hash CHAR(64) NULL")
        if "mcp_token_expires_at" not in cols:
            await self._m.execute("ALTER TABLE users ADD COLUMN mcp_token_expires_at DATETIME NULL")

    async def set_mcp_token(self, user_id: str, token_hash: str | None, expires_at: datetime | None):
        """登记接入令牌(指纹+到期时间, UTC naive入库); 传None=清除. 覆盖式 → 旧令牌立即失效."""
        await self._m.execute(
            "UPDATE users SET mcp_token_hash=%s, mcp_token_expires_at=%s WHERE id=%s",
            token_hash, expires_at, user_id)

    async def get_mcp_token(self, user_id: str) -> dict | None:
        """接入令牌登记(指纹+到期); 未生成过为None. 令牌本身不可恢复(只存指纹)."""
        r = await self._m.fetchrow(
            "SELECT mcp_token_hash, mcp_token_expires_at FROM users WHERE id=%s", user_id)
        return dict(r) if r else None

    async def find_by_email(self, email: str) -> User | None:
        r = await self._m.fetchrow(
            "SELECT id, tenant_id, email, name, password_hash, role, is_active, token_version "
            "FROM users WHERE email=%s", email)
        return User(**{**r, "is_active": bool(r.get("is_active", 1))}) if r else None

    async def create(self, id: str, tenant_id: str, email: str, name: str, password_hash: str,
                     role: str = "user"):
        await self._m.execute(
            "INSERT INTO users (id, tenant_id, email, name, password_hash, role) "
            "VALUES (%s,%s,%s,%s,%s,%s)",
            id, tenant_id, email, name, password_hash, role)


class KBRepository:
    def __init__(self, mysql: MySQLStore):
        self._m = mysql

    async def ensure_schema(self):
        """P3: knowledge_bases补owner_id列(幂等, 存量库NULL=公共/legacy兼容). 收敛到lifespan调用."""
        cols = {r["Field"] for r in await self._m.fetch("SHOW COLUMNS FROM knowledge_bases")}
        if "owner_id" not in cols:
            await self._m.execute("ALTER TABLE knowledge_bases ADD COLUMN owner_id VARCHAR(50) NULL")
        # 架构优化③: 归属过滤/软删过滤列索引(存量库幂等补建)
        await _ensure_index(self._m, "knowledge_bases", "idx_kb_owner", "owner_id")
        await _ensure_index(self._m, "knowledge_bases", "idx_kb_deleted", "deleted_at")

    async def create(self, id: str, tenant_id: str, name: str, owner_id: str | None = None):
        await self._m.execute("INSERT IGNORE INTO tenants (id, name) VALUES ('default','Default')")
        await self._m.execute(
            "INSERT INTO knowledge_bases (id, tenant_id, owner_id, name) VALUES (%s,%s,%s,%s)",
            id, tenant_id, owner_id, name)

    async def list_with_doc_count(self, user_id: str | None = None) -> list[KBWithCount]:
        """KB列表(含文档数). P3: 传user_id则只返回公共库+该用户私有库; None=不过滤(监控/脚本用).
        WP-01: 带出owner_id供路由计算can_write(前端据此隐藏写控件)."""
        sql = ("SELECT kb.id, kb.name, kb.owner_id, kb.created_at, COUNT(d.id) AS doc_count "
               "FROM knowledge_bases kb LEFT JOIN documents d "
               "ON d.kb_id=kb.id AND d.deleted_at IS NULL "
               "WHERE kb.deleted_at IS NULL")
        args: tuple = ()
        if user_id is not None:
            sql += " AND (kb.owner_id IS NULL OR kb.owner_id=%s)"
            args = (user_id,)
        sql += " GROUP BY kb.id,kb.name,kb.owner_id,kb.created_at ORDER BY kb.created_at DESC"
        rows = await self._m.fetch(sql, *args)
        return [KBWithCount(id=r["id"], name=r["name"], doc_count=r["doc_count"],
                            created_at=r["created_at"], owner_id=r.get("owner_id"))
                for r in rows]

    async def list_visible_ids(self, user_id: str) -> list[str]:
        """当前用户可见的KB id列表(公共库+本人私有库, 过滤已软删). 与list_with_doc_count同一归属口径,
        供/query在请求未显式限定kb_ids时服务端解析检索范围(修复: 空kb_ids曾直通检索全租户含他人私有库)."""
        rows = await self._m.fetch(
            "SELECT id FROM knowledge_bases WHERE deleted_at IS NULL AND (owner_id IS NULL OR owner_id=%s)",
            user_id)
        return [r["id"] for r in rows]

    async def get(self, kb_id: str) -> KnowledgeBase | None:
        r = await self._m.fetchrow("SELECT * FROM knowledge_bases WHERE id=%s AND deleted_at IS NULL", kb_id)
        if not r:
            return None
        return KnowledgeBase(id=r["id"], tenant_id=r["tenant_id"], name=r["name"], status=r.get("status", "ACTIVE"),
                             owner_id=r.get("owner_id"), deleted_at=r.get("deleted_at"),
                             deleted_by=r.get("deleted_by"), created_at=r.get("created_at"))
    async def get_many(self, kb_ids: list[str]) -> dict[str, KnowledgeBase]:
        """批量取KB(一次IN查询, id→KB映射; 不存在/已软删的不在结果里)。
        /query显式kb_ids的逐个可见性校验原来N次串行get(每次一行SQL), 热路径收敛为1次。"""
        if not kb_ids:
            return {}
        placeholders = ",".join("%s" for _ in kb_ids)
        rows = await self._m.fetch(
            f"SELECT * FROM knowledge_bases WHERE id IN ({placeholders}) AND deleted_at IS NULL", *kb_ids)
        return {r["id"]: KnowledgeBase(
            id=r["id"], tenant_id=r["tenant_id"], name=r["name"], status=r.get("status", "ACTIVE"),
            owner_id=r.get("owner_id"), deleted_at=r.get("deleted_at"),
            deleted_by=r.get("deleted_by"), created_at=r.get("created_at")) for r in rows}


    async def find_including_deleted(self, kb_id: str) -> dict | None:
        # 幂等检查: 故意不过滤deleted_at(已删→返回deleted_at非空, 调用方据此判幂等)
        return await self._m.fetchrow("SELECT id, deleted_at FROM knowledge_bases WHERE id=%s", kb_id)

    async def rename(self, kb_id: str, name: str):
        await self._m.execute("UPDATE knowledge_bases SET name=%s WHERE id=%s", name, kb_id)

    async def set_status(self, kb_id: str, status: str):
        await self._m.execute("UPDATE knowledge_bases SET status=%s WHERE id=%s", status, kb_id)

    async def list_document_ids(self, kb_id: str) -> list[str]:
        rows = await self._m.fetch("SELECT id FROM documents WHERE kb_id=%s AND deleted_at IS NULL", kb_id)
        return [r["id"] for r in rows]

    async def soft_delete(self, kb_id: str, user_id: str = "default"):
        await self._m.execute_transaction([
            ("UPDATE knowledge_bases SET deleted_at=NOW(), deleted_by=%s, status='DELETED' "
             "WHERE id=%s AND deleted_at IS NULL", (user_id, kb_id)),
        ])


class DocumentRepository:
    def __init__(self, mysql: MySQLStore):
        self._m = mysql

    async def ensure_schema(self):
        """架构优化③: documents/document_versions/chunks 查询列幂等补索引
        (kb_id列表/软删过滤/version回溯/parent回溯; conversation_messages建表已内联索引, 无需此处)."""
        await _ensure_index(self._m, "documents", "idx_doc_kb", "kb_id")
        await _ensure_index(self._m, "documents", "idx_doc_deleted", "deleted_at")
        await _ensure_index(self._m, "document_versions", "idx_dv_document", "document_id")
        await _ensure_index(self._m, "chunks", "idx_chunk_version", "version_id")

    async def create(self, id: str, kb_id: str, title: str):
        await self._m.execute("INSERT IGNORE INTO knowledge_bases (id, tenant_id, name) VALUES ('default','default','Default KB')")
        await self._m.execute("INSERT INTO documents (id, kb_id, title) VALUES (%s,%s,%s)", id, kb_id, title)

    async def list_active(self, kb_id: str | None = None,
                          accessible_owner: str | None = None) -> list[DocumentListItem]:
        """文档列表. P3: accessible_owner(用户id)时只列出公共库+该用户私有库的文档; kb_id为精确过滤."""
        sql = ("SELECT d.id, d.title, d.kb_id, dv.status AS version_status, j.stage, j.status AS job_status, d.created_at "
               "FROM documents d LEFT JOIN document_versions dv ON dv.document_id=d.id "
               "LEFT JOIN indexing_jobs j ON j.version_id=dv.id "
               "LEFT JOIN knowledge_bases kb ON kb.id=d.kb_id WHERE d.deleted_at IS NULL")
        args: tuple = ()
        if kb_id:
            sql += " AND d.kb_id=%s"
            args = (kb_id,)
        if accessible_owner is not None:
            # ponytail: 可见性=公共库(owner NULL)+本用户私有库. 原写法IN(NULL,%s)在三值逻辑下恒为NULL(假),
            # 公共库文档对包括owner在内的所有用户永久隐藏 — 改IS NULL OR直判
            sql += " AND (kb.owner_id IS NULL OR kb.owner_id=%s)"
            args = (*args, accessible_owner)
        sql += " ORDER BY d.created_at DESC LIMIT 100"
        rows = await self._m.fetch(sql, *args)
        return [DocumentListItem(id=r["id"], title=r["title"], kb_id=r["kb_id"],
                                status=r.get("version_status") or r.get("job_status") or "UNKNOWN",
                                stage=r.get("stage"), created_at=r.get("created_at")) for r in rows]

    async def get_detail(self, doc_id: str) -> DocumentDetail | None:
        r = await self._m.fetchrow(
            "SELECT d.id, d.title, d.kb_id, dv.status AS version_status, dv.id AS version_id, j.stage, j.status AS job_status, j.error_msg "
            "FROM documents d LEFT JOIN document_versions dv ON dv.document_id=d.id "
            "LEFT JOIN indexing_jobs j ON j.version_id=dv.id WHERE d.id=%s AND d.deleted_at IS NULL", doc_id)
        if not r:
            return None
        return DocumentDetail(document_id=r["id"], title=r["title"], version_id=r.get("version_id"),
                             status=r.get("version_status") or r.get("job_status") or "UNKNOWN",
                             stage=r.get("stage"), error_msg=r.get("error_msg"), kb_id=r.get("kb_id"))

    async def find_for_delete(self, doc_id: str) -> dict | None:
        # 幂等检查: 返回{deleted_at}行(NULL=未删/时间戳=已删)或None(记录不存在), 调用方据此区分404/幂等/删除
        # P3: 带kb_id供归属校验
        return await self._m.fetchrow("SELECT deleted_at, kb_id FROM documents WHERE id=%s", doc_id)

    async def set_active_version(self, document_id: str, version_id: str) -> int:
        """原子切换文档活动版本，仅允许已索引版本成为当前版本."""
        return await self._m.execute(
            "UPDATE documents d JOIN document_versions v ON v.document_id=d.id "
            "SET d.active_version_id=%s WHERE d.id=%s AND v.id=%s "
            "AND v.status IN ('INDEXED','READY')",
            version_id, document_id, version_id)


    async def purge_with_versions(self, doc_id: str, version_ids: list[str], user_id: str = "default"):
        """事务级联: 物理删 chunks/jobs/versions + 软删 document. Qdrant/OSS由调用方事务外删(幂等).
        替代MySQLStore.delete_document_data."""
        soft = ("UPDATE documents SET deleted_at=NOW(), deleted_by=%s WHERE id=%s AND deleted_at IS NULL",
                (user_id, doc_id))
        if not version_ids:
            await self._m.execute_transaction([soft])
            return
        ph = ",".join(["%s"] * len(version_ids))
        await self._m.execute_transaction([
            (f"DELETE FROM chunks WHERE version_id IN ({ph})", tuple(version_ids)),
            (f"DELETE FROM indexing_jobs WHERE version_id IN ({ph})", tuple(version_ids)),
            ("DELETE FROM document_versions WHERE document_id=%s", (doc_id,)),
            soft,
        ])

    async def count(self) -> int:
        # ponytail: 过滤软删(监控口径应反映真实可见文档; 原全量计数含已删行偏大)
        r = await self._m.fetchrow("SELECT COUNT(*) AS c FROM documents WHERE deleted_at IS NULL")
        return (r or {}).get("c", 0)

    async def count_active_by_kb(self, kb_id: str) -> int:
        """指定KB下的可见文档数(SEED_DEMO判断default库是否为空, 为空才灌演示语料)."""
        r = await self._m.fetchrow(
            "SELECT COUNT(*) AS c FROM documents WHERE kb_id=%s AND deleted_at IS NULL", kb_id)
        return (r or {}).get("c", 0)


    async def get_active_version_ids(
        self,
        tenant_id: str,
        kb_ids: list[str] | None = None,
    ) -> list[str] | None:
        """获取当前可检索版本，旧库 active pointer 为空时回退到已索引最新版本."""
        sql = (
            "SELECT d.id AS document_id, d.active_version_id, "
            "(SELECT v2.id FROM document_versions v2 "
            " WHERE v2.document_id=d.id AND v2.status IN ('INDEXED','READY') "
            " ORDER BY v2.created_at DESC LIMIT 1) AS fallback_version_id "
            "FROM documents d JOIN knowledge_bases kb ON kb.id=d.kb_id "
            "WHERE d.deleted_at IS NULL AND kb.deleted_at IS NULL AND kb.tenant_id=%s"
        )
        args: list = [tenant_id]
        if kb_ids:
            placeholders = ",".join(["%s"] * len(kb_ids))
            sql += f" AND d.kb_id IN ({placeholders})"
            args.extend(kb_ids)
        rows = await self._m.fetch(sql, *args)
        version_ids = [r.get("active_version_id") or r.get("fallback_version_id") for r in rows
                       if r.get("active_version_id") or r.get("fallback_version_id")]
        return version_ids if rows else None


class DocumentVersionRepository:
    def __init__(self, mysql: MySQLStore):
        self._m = mysql

    async def create(self, version_id: str, document_id: str, oss_key: str, file_size: int, sha256: str):
        await self._m.execute(
            "INSERT INTO document_versions (id, document_id, oss_key, file_size, sha256, status) "
            "VALUES (%s,%s,%s,%s,%s,'UPLOADED')", version_id, document_id, oss_key, file_size, sha256)

    async def get_ids(self, document_id: str) -> list[str]:
        rows = await self._m.fetch("SELECT id FROM document_versions WHERE document_id=%s", document_id)
        return [r["id"] for r in rows]

    async def get_oss_keys(self, document_id: str) -> list[str]:
        rows = await self._m.fetch("SELECT oss_key FROM document_versions WHERE document_id=%s", document_id)
        return [r["oss_key"] for r in rows if r.get("oss_key")]

    async def latest_oss_key(self, document_id: str) -> str | None:
        r = await self._m.fetchrow(
            "SELECT oss_key FROM document_versions WHERE document_id=%s ORDER BY created_at DESC LIMIT 1", document_id)
        return (r or {}).get("oss_key")

    async def update_status(self, version_id: str, status: str):
        await self._m.execute("UPDATE document_versions SET status=%s WHERE id=%s", status, version_id)


def _owns_job_row(row: dict | None, worker_id: str) -> bool:
    """fencing判据(发布/终态/取消三处共用; FIX-03): FOR UPDATE取到的行存在 + 仍归属该worker
    + status=RUNNING + 租约未过期(与DB当前时间NOW()同行取出, 避免应用/DB时钟偏移)."""
    return bool(row and row.get("worker_id") == worker_id and row.get("status") == "RUNNING"
                and row.get("lease_expires_at") is not None
                and row.get("db_now") is not None
                and row["lease_expires_at"] > row["db_now"])


class IndexingJobRepository:
    def __init__(self, mysql: MySQLStore):
        self._m = mysql

    async def create(self, job_id: str, version_id: str):
        await self._m.execute(
            "INSERT INTO indexing_jobs (id, version_id, stage, status) VALUES (%s,%s,'PARSING','PENDING')",
            job_id, version_id)

    async def update(self, job_id: str, status: str, stage: str | None = None, error_msg: str | None = None):
        if error_msg:
            await self._m.execute(
                "UPDATE indexing_jobs SET status=%s, stage=%s, error_msg=%s, updated_at=NOW() WHERE id=%s",
                status, stage, error_msg, job_id)
        else:
            await self._m.execute(
                "UPDATE indexing_jobs SET status=%s, stage=%s, updated_at=NOW() WHERE id=%s", status, stage, job_id)

    async def update_by_version(self, version_id: str, status: str, error_msg: str | None = None,
                                stage: str | None = None):
        # ponytail: worker ingestion.py 用(按version_id更新, 非job_id).
        # stage曾永停'PARSING'(建任务初值, 此方法从不更新) — 现显式随版本阶段推进: PARSING/INDEXING/INDEXED→READY, 失败FAILED
        if error_msg:
            await self._m.execute("UPDATE indexing_jobs SET status=%s, stage=%s, error_msg=%s WHERE version_id=%s",
                                 status, stage or "FAILED", error_msg, version_id)
        elif stage:
            await self._m.execute("UPDATE indexing_jobs SET status=%s, stage=%s WHERE version_id=%s",
                                 status, stage, version_id)
        else:
            await self._m.execute("UPDATE indexing_jobs SET status=%s WHERE version_id=%s", status, version_id)

    async def count_by_status(self) -> dict[str, int]:
        rows = await self._m.fetch("SELECT status, COUNT(*) AS c FROM indexing_jobs GROUP BY status")
        return {r["status"]: r["c"] for r in rows}

    # ---------- WP-03: 独立worker的claim/租约/重试/终态(FIX-03按真实MySQL验收重写) ----------

    async def claim_next(self, worker_id: str, lease_seconds: int,
                         max_running_per_user: int = 0) -> dict | None:
        """原子认领下一条可执行任务. FIX-03: 事务内 SELECT...FOR UPDATE SKIP LOCKED 取精确id,
        同事务按id更新租约并按主键取回该行 — 旧实现(派生表UPDATE无参数→真实MySQL TypeError;
        返回按worker_id ORDER BY updated_at猜最新行, 同worker并发认领多任务时有歧义)废弃.
        候选=PENDING到期 或 RUNNING租约过期(NULL租约视为过期, 与迁移002的回收互为双保险).
        多worker并发: 行锁+SKIP LOCKED保证同一任务只被一个事务认领, 其余跳过取下一行/返回None."""
        async with self._m.dedicated_conn() as conn:
            await conn.begin()
            try:
                fair_clause = ""
                fair_args: tuple = ()
                if max_running_per_user and max_running_per_user > 0:
                    fair_clause = (
                        " AND COALESCE(("
                        " SELECT COUNT(*) FROM indexing_jobs j2 "
                        " JOIN document_versions v2 ON v2.id=j2.version_id "
                        " JOIN documents d2 ON d2.id=v2.document_id "
                        " JOIN knowledge_bases k2 ON k2.id=d2.kb_id "
                        " WHERE j2.status='RUNNING' AND j2.lease_expires_at > NOW() "
                        "   AND k2.owner_id = ("
                        "     SELECT k3.owner_id FROM document_versions v3 "
                        "     JOIN documents d3 ON d3.id=v3.document_id "
                        "     JOIN knowledge_bases k3 ON k3.id=d3.kb_id "
                        "     WHERE v3.id=indexing_jobs.version_id"
                        "   )"
                        " ),0) < %s")
                    fair_args = (int(max_running_per_user),)
                row = await conn.fetchrow(
                    "SELECT id FROM indexing_jobs "
                    "WHERE ((status='PENDING' AND (next_run_at IS NULL OR next_run_at <= NOW())) "
                    "   OR (status='RUNNING' AND (lease_expires_at IS NULL OR lease_expires_at < NOW())))"
                    + fair_clause +
                    " ORDER BY COALESCE(next_run_at, created_at) "
                    "LIMIT 1 FOR UPDATE SKIP LOCKED", *fair_args)
                if not row:
                    await conn.rollback()  # 无可认领任务(空事务)
                    return None
                await conn.execute(
                    "UPDATE indexing_jobs "
                    "SET status='RUNNING', worker_id=%s, "
                    "    lease_expires_at=DATE_ADD(NOW(), INTERVAL %s SECOND), "
                    "    attempts=attempts+1, updated_at=NOW() "
                    "WHERE id=%s", worker_id, lease_seconds, row["id"])
                await conn.commit()
            except Exception:
                await conn.rollback()
                raise
        return await self.get(row["id"])

    async def get(self, job_id: str) -> dict | None:
        """按主键取任务行(认领后取回被认领的精确任务; 与按worker_id猜行不同, 无歧义)."""
        r = await self._m.fetchrow("SELECT * FROM indexing_jobs WHERE id=%s", job_id)
        return dict(r) if r else None

    async def try_mark_cancelled(self, job_id: str, worker_id: str,
                                 reason: str = "文档已删除, 任务取消") -> bool:
        """FIX-03: 原子取得取消所有权 — 仅当任务仍归属该worker且RUNNING(租约未过期)时置CANCELLED.
        返回True=本worker真正改了状态, 调用方才可清理Qdrant/chunks; False=已终态(SUCCESS等)/被接管/
        租约过期, 绝不得删数据(旧实现无条件删除曾把SUCCESS版本的chunks删光)."""
        async with self._m.dedicated_conn() as conn:
            await conn.begin()
            try:
                row = await conn.fetchrow(
                    "SELECT status, worker_id, lease_expires_at, NOW() AS db_now "
                    "FROM indexing_jobs WHERE id=%s FOR UPDATE", job_id)
                if not _owns_job_row(row, worker_id):
                    await conn.rollback()
                    return False
                await conn.execute(
                    "UPDATE indexing_jobs SET status='CANCELLED', stage='CANCELLED', error_msg=%s, "
                    "worker_id=NULL, lease_expires_at=NULL, next_run_at=NULL WHERE id=%s",
                    reason[:2000], job_id)
                await conn.commit()
                return True
            except Exception:
                await conn.rollback()
                raise

    async def heartbeat(self, job_id: str, worker_id: str, lease_seconds: int) -> bool:
        """续租(fencing). FIX-03: 事务内显式SELECT...FOR UPDATE判定归属 — 不再用UPDATE rowcount推断
        (NOW()秒级精度下同秒续租写入相同值, 变化行数=0会被误判成'租约已丢').
        返回False=任务已不归属该worker/租约已过期, 调用方必须立即中止处理."""
        async with self._m.dedicated_conn() as conn:
            await conn.begin()
            try:
                row = await conn.fetchrow(
                    "SELECT id FROM indexing_jobs "
                    "WHERE id=%s AND worker_id=%s AND status='RUNNING' AND lease_expires_at > NOW() "
                    "FOR UPDATE", job_id, worker_id)
                if not row:
                    await conn.rollback()
                    return False
                await conn.execute(
                    "UPDATE indexing_jobs SET lease_expires_at=DATE_ADD(NOW(), INTERVAL %s SECOND), "
                    "updated_at=NOW() WHERE id=%s", lease_seconds, job_id)
                await conn.commit()
                return True
            except Exception:
                await conn.rollback()
                raise

    async def release(self, job_id: str, worker_id: str) -> int:
        """清租约标记(fenced) — SUCCESS/FAILED终态时调用, 避免残留worker_id误被claim候选扫到."""
        return await self._m.execute(
            "UPDATE indexing_jobs SET worker_id=NULL, lease_expires_at=NULL "
            "WHERE id=%s AND worker_id=%s", job_id, worker_id)

    async def schedule_retry(self, job_id: str, worker_id: str, error_msg: str, delay_seconds: int) -> int:
        """暂时失败→退避重试: 回到PENDING并设next_run_at(仅仍归属该worker时生效, 防接管后误改)."""
        return await self._m.execute(
            "UPDATE indexing_jobs SET status='PENDING', next_run_at=DATE_ADD(NOW(), INTERVAL %s SECOND), "
            "error_msg=%s, worker_id=NULL, lease_expires_at=NULL "
            "WHERE id=%s AND worker_id=%s AND status='RUNNING'",
            delay_seconds, error_msg[:2000], job_id, worker_id)

    async def mark_failed(self, job_id: str, worker_id: str, error_msg: str) -> int:
        """超过最大尝试→终态FAILED(仅仍归属该worker时生效)."""
        return await self._m.execute(
            "UPDATE indexing_jobs SET status='FAILED', stage='FAILED', error_msg=%s, "
            "worker_id=NULL, lease_expires_at=NULL "
            "WHERE id=%s AND worker_id=%s AND status='RUNNING'", error_msg[:2000], job_id, worker_id)

    async def reset_for_retry(self, job_id: str) -> int:
        """手动重试入口(WP-03): FAILED→PENDING, attempts清零重新计, 清error/租约/退避时间."""
        return await self._m.execute(
            "UPDATE indexing_jobs SET status='PENDING', attempts=0, error_msg=NULL, "
            "worker_id=NULL, lease_expires_at=NULL, next_run_at=NULL "
            "WHERE id=%s AND status='FAILED'", job_id)

    async def get_for_version(self, version_id: str) -> dict | None:
        """任务的最新一条(按updated_at) — 重试入口用它定位active/最新版本的job."""
        r = await self._m.fetchrow(
            "SELECT * FROM indexing_jobs WHERE version_id=%s ORDER BY updated_at DESC LIMIT 1", version_id)
        return dict(r) if r else None


class ChunkRepository:
    def __init__(self, mysql: MySQLStore):
        self._m = mysql

    async def insert(self, chunk_id: str, version_id: str, parent_id: str, page: int,
                     heading_path: str, content_hash: str, oss_key: str):
        await self._m.execute(
            "INSERT INTO chunks (id, version_id, parent_id, page, heading_path, content_hash, oss_key) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s)", chunk_id, version_id, parent_id, page, heading_path, content_hash, oss_key)

    async def get_parent_ids(self, version_ids: list[str]) -> list[str]:
        if not version_ids:
            return []
        ph = ",".join(["%s"] * len(version_ids))
        rows = await self._m.fetch(
            f"SELECT DISTINCT parent_id FROM chunks WHERE version_id IN ({ph}) AND parent_id IS NOT NULL", *version_ids)
        return [r["parent_id"] for r in rows]

    async def delete_by_version(self, version_id: str) -> int:
        """WP-03重试幂等: 清掉本version上次尝试的chunk元数据(仅本version, 不碰其他版本)."""
        return await self._m.execute("DELETE FROM chunks WHERE version_id=%s", version_id)

    async def count(self) -> int:
        # ponytail: 经join过滤软删文档(软删文档的chunks在purge前仍物理存在, 原全量计数偏大)
        r = await self._m.fetchrow(
            "SELECT COUNT(*) AS c FROM chunks c "
            "JOIN document_versions dv ON c.version_id=dv.id "
            "JOIN documents d ON dv.document_id=d.id WHERE d.deleted_at IS NULL")
        return (r or {}).get("c", 0)


class ConversationRepository:
    def __init__(self, mysql: MySQLStore):
        self._m = mysql

    async def ensure_schema(self):
        """收敛运行时建表: conversation_messages(CREATE含user_id + 老库ALTER补). 替代query._ensure_conv_table."""
        await self._m.execute(
            "CREATE TABLE IF NOT EXISTS conversation_messages ("
            "id BIGINT AUTO_INCREMENT PRIMARY KEY, conversation_id VARCHAR(64) NOT NULL, "
            "user_id VARCHAR(50) DEFAULT 'default', role VARCHAR(16) NOT NULL, content TEXT NOT NULL, "
            "created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, "
            "INDEX idx_conv (conversation_id), INDEX idx_user (user_id)"
            ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4")
        cols = {r["Field"] for r in await self._m.fetch("SHOW COLUMNS FROM conversation_messages")}
        if "user_id" not in cols:
            await self._m.execute("ALTER TABLE conversation_messages ADD COLUMN user_id VARCHAR(50) DEFAULT 'default'")

    async def save_message(self, conversation_id: str, user_id: str, role: str, content: str,
                           metadata: dict | None = None):
        """WP-05: metadata(JSON文本)保存assistant回答的source/grounded/citations等 — 历史引用可恢复."""
        import json as _json
        await self._m.execute(
            "INSERT INTO conversation_messages (conversation_id, user_id, role, content, metadata) "
            "VALUES (%s,%s,%s,%s,%s)",
            conversation_id, user_id, role, content,
            _json.dumps(metadata, ensure_ascii=False) if metadata else None)

    async def load_history(self, conversation_id: str, user_id: str | None = None) -> list[ConversationMessage]:
        """P3: 传user_id则按归属过滤(防复用他人conversation_id读历史注入prompt)."""
        sql = "SELECT role, content FROM conversation_messages WHERE conversation_id=%s"
        args: tuple = (conversation_id,)
        if user_id is not None:
            sql += " AND user_id=%s"
            args = (*args, user_id)
        sql += " ORDER BY id"
        rows = await self._m.fetch(sql, *args)
        return [ConversationMessage(conversation_id=conversation_id, role=r["role"], content=r["content"]) for r in rows]

    async def list_conversations(self, user_id: str) -> list[ConversationSummary]:
        # ponytail: 标题取首条user消息(MIN(content)是字典序最小, 会取到assistant回答开头当标题)
        rows = await self._m.fetch(
            "SELECT m.conversation_id, "
            "COALESCE((SELECT m2.content FROM conversation_messages m2 "
            "  WHERE m2.conversation_id=m.conversation_id AND m2.role='user' AND m2.user_id=%s "
            "  ORDER BY m2.id LIMIT 1), MIN(m.content)) AS first_msg, "
            "MAX(m.created_at) AS last_at, COUNT(*) AS msg_cnt "
            "FROM conversation_messages m WHERE m.user_id=%s "
            "GROUP BY m.conversation_id ORDER BY last_at DESC", user_id, user_id)
        return [ConversationSummary(id=r["conversation_id"], title=r["first_msg"] or "",
                                   messages=r["msg_cnt"], updated_at=r["last_at"]) for r in rows]

    async def get_messages(self, conversation_id: str, user_id: str) -> list[ConversationMessage]:
        """WP-05: 带metadata返回(JSON解析失败/缺失→None, 不影响正文)."""
        import json as _json
        rows = await self._m.fetch(
            "SELECT role, content, created_at, metadata FROM conversation_messages "
            "WHERE conversation_id=%s AND user_id=%s ORDER BY id", conversation_id, user_id)
        out = []
        for r in rows:
            meta = None
            if r.get("metadata"):
                try:
                    meta = _json.loads(r["metadata"])
                except (ValueError, TypeError):
                    meta = None
            out.append(ConversationMessage(conversation_id=conversation_id, role=r["role"],
                                           content=r["content"], created_at=r["created_at"],
                                           metadata=meta))
        return out

    async def delete_conversation(self, conversation_id: str, user_id: str) -> int:
        """删除会话全部消息(按归属过滤). 返回影响行数(0=会话不存在或不属于该用户)."""
        return await self._m.execute(
            "DELETE FROM conversation_messages WHERE conversation_id=%s AND user_id=%s",
            conversation_id, user_id)

    async def replace_last_assistant(self, conversation_id: str, user_id: str, content: str,
                                     metadata: dict | None = None) -> bool:
        """FIX-07: 重新生成语义 — 原子替换最后一条assistant回答(不重复存user, 不追加多条assistant).
        返回True=替换了旧行, False=无assistant行(上次未持久化, 如停止在done前) → 调用方改走插入.

        1.0.1: 不能靠UPDATE rowcount判断是否命中 — MySQL默认返回"实际变化行数", 重新生成
        得到完全相同的content+metadata时rowcount=0, 旧实现会误判未替换并追加重复assistant.
        改为同一事务内显式SELECT末条消息id并FOR UPDATE锁定, 再按id更新; 无论值是否变化,
        只要末条assistant存在就返回True."""
        import json as _json
        meta_text = _json.dumps(metadata, ensure_ascii=False) if metadata else None
        async with self._m.dedicated_conn() as conn:
            await conn.begin()
            try:
                row = await conn.fetchrow(
                    "SELECT id FROM conversation_messages WHERE conversation_id=%s "
                    "AND user_id=%s AND role='assistant' ORDER BY id DESC LIMIT 1 FOR UPDATE",
                    conversation_id, user_id)
                if not row:
                    await conn.rollback()
                    return False
                await conn.execute(
                    "UPDATE conversation_messages SET content=%s, metadata=%s WHERE id=%s",
                    content, meta_text, row["id"])
                await conn.commit()
                return True
            except Exception:
                await conn.rollback()
                raise

    async def owns_conversation(self, conversation_id: str, user_id: str) -> bool:
        """FIX-07: 会话归属校验(regenerate入口防跨用户替换他人会话)."""
        r = await self._m.fetchrow(
            "SELECT COUNT(*) AS c FROM conversation_messages WHERE conversation_id=%s AND user_id=%s",
            conversation_id, user_id)
        return bool(r and r["c"])

    async def count_distinct_conversations(self) -> int:
        r = await self._m.fetchrow("SELECT COUNT(DISTINCT conversation_id) AS c FROM conversation_messages")
        return (r or {}).get("c", 0)

    async def count_messages(self) -> int:
        r = await self._m.fetchrow("SELECT COUNT(*) AS c FROM conversation_messages")
        return (r or {}).get("c", 0)


class CacheEpochRepository:
    """FIX-05: 查询缓存世代的DB权威存储 — 跨进程失效的正确性来源.
    旧实现世代存Redis且失效失败只置"本进程"停用标志: 独立worker执行invalidate_scope失败时,
    API进程毫无感知, 旧答案继续命中到TTL. 现bump=DB单行原子自增: 任何进程读世代都拿到新值,
    旧世代key自然不可达, 与Redis可用性完全解耦(Redis挂→miss, 不会读到旧结果)."""

    def __init__(self, mysql: MySQLStore):
        self._m = mysql

    async def get_epoch(self, tenant_id: str) -> str:
        r = await self._m.fetchrow("SELECT epoch FROM cache_epochs WHERE tenant_id=%s", tenant_id)
        return str(r["epoch"]) if r else "0"

    async def bump(self, tenant_id: str) -> int:
        """原子自增(不存在则置1)并返回新世代. 单行UPDATE即跨进程失效点 — 之后所有进程的缓存读
        都落在新世代key上; 失效自此不可能'部分进程不知道'."""
        await self._m.execute(
            "INSERT INTO cache_epochs (tenant_id, epoch) VALUES (%s, 1) "
            "ON DUPLICATE KEY UPDATE epoch=epoch+1", tenant_id)
        r = await self._m.fetchrow("SELECT epoch FROM cache_epochs WHERE tenant_id=%s", tenant_id)
        return int(r["epoch"]) if r else 1


class UploadTicketRepository:
    """WP-02: 上传票据 — presign绑定user/kb/key/大小/过期, confirm凭票校验;
    裸oss_key不再是授权凭据(key泄露也无法跨用户确认). 首次confirm原子claim绑定doc/version/job id,
    重复提交返回同一结果(幂等)."""

    def __init__(self, mysql: MySQLStore):
        self._m = mysql

    async def create(self, upload_id: str, user_id: str, kb_id: str, title: str,
                     oss_key: str, file_size: int, ttl_minutes: int):
        await self._m.execute(
            "INSERT INTO upload_tickets (id, user_id, kb_id, title, oss_key, file_size, status, expires_at) "
            "VALUES (%s,%s,%s,%s,%s,%s,'PENDING', DATE_ADD(NOW(), INTERVAL %s MINUTE))",
            upload_id, user_id, kb_id, title, oss_key, file_size, ttl_minutes)

    async def get(self, upload_id: str) -> dict | None:
        r = await self._m.fetchrow("SELECT * FROM upload_tickets WHERE id=%s", upload_id)
        return dict(r) if r else None

    async def is_expired(self, upload_id: str) -> bool:
        """FIX-04(真实MySQL验收发现): 过期判断必须与DB同钟 — expires_at由MySQL NOW()生成,
        旧实现用Python本地naive now对比, MySQL容器/服务器是UTC而应用机是UTC+8时
        60分钟票据瞬间'过期'8小时(所有新票全部误杀). 以服务器NOW()判定, 任何时区组合都自洽."""
        r = await self._m.fetchrow(
            "SELECT (expires_at <= NOW()) AS expired FROM upload_tickets WHERE id=%s", upload_id)
        return bool(r and r["expired"])

    async def claim(self, upload_id: str, user_id: str, document_id: str, version_id: str, job_id: str) -> bool:
        """原子认领(PENDING→CONFIRMED并绑定id): 并发两confirm只有一个rowcount=1; 过期票不可认领.
        (FIX-04后confirm主路径走confirm_atomic单事务; 本方法保留给需要单独认领的运维/迁移场景.)"""
        rowcount = await self._m.execute(
            "UPDATE upload_tickets SET status='CONFIRMED', document_id=%s, version_id=%s, job_id=%s, "
            "confirmed_at=NOW() WHERE id=%s AND user_id=%s AND status='PENDING' AND expires_at > NOW()",
            document_id, version_id, job_id, upload_id, user_id)
        return rowcount == 1

    async def confirm_atomic(self, upload_id: str, user_id: str, *, document_id: str, version_id: str,
                             job_id: str, oss_key: str, sha256: str) -> bool:
        """FIX-04: 确认原子化 — 票据claim(PENDING→CONFIRMED绑定id)与documents/document_versions/
        indexing_jobs三行INSERT同一事务: 要么票据CONFIRMED且三行齐备, 要么全部回滚票据仍PENDING可重试.
        旧行为(claim独立autocommit+三条INSERT各自autocommit)在INSERT中途崩溃/失败时留下
        'CONFIRMED但无文档'的假成功态, 且FAILED票据的孤儿行不回滚 — 真实MySQL事务消灭该窗口.
        归属/状态判定用事务内SELECT...FOR UPDATE(rowcount在此不承担判定), 并发确认只有一个赢家.
        oss_key=确认区不可变副本key(非raw上传key); 失败返回False由调用方幂等重放/报冲突."""
        async with self._m.dedicated_conn() as conn:
            await conn.begin()
            try:
                row = await conn.fetchrow(
                    "SELECT user_id, status, kb_id, title, file_size, expires_at, NOW() AS db_now "
                    "FROM upload_tickets WHERE id=%s FOR UPDATE", upload_id)
                if (not row or row["user_id"] != user_id or row["status"] != "PENDING"
                        or row["expires_at"] <= row["db_now"]):
                    await conn.rollback()  # 已被并发对手确认/非本人/已过期/状态异常 → 调用方重读取回真值
                    return False
                await conn.execute(
                    "UPDATE upload_tickets SET status='CONFIRMED', document_id=%s, version_id=%s, "
                    "job_id=%s, confirmed_at=NOW() WHERE id=%s", document_id, version_id, job_id, upload_id)
                await conn.execute(
                    "INSERT INTO documents (id, kb_id, title) VALUES (%s, %s, %s)",
                    document_id, row["kb_id"], row["title"])
                await conn.execute(
                    "INSERT INTO document_versions (id, document_id, oss_key, file_size, sha256, status) "
                    "VALUES (%s,%s,%s,%s,%s,'UPLOADED')", version_id, document_id, oss_key,
                    row["file_size"], sha256)
                await conn.execute(
                    "INSERT INTO indexing_jobs (id, version_id, stage, status) VALUES (%s,%s,'PARSING','PENDING')",
                    job_id, version_id)
                await conn.commit()
                return True
            except Exception:
                await conn.rollback()  # 任一INSERT失败: 三行+票据状态全部回滚, 票据仍PENDING可重试
                raise

    async def mark_failed(self, upload_id: str, error: str):
        await self._m.execute(
            "UPDATE upload_tickets SET status='FAILED', error_msg=%s "
            "WHERE id=%s AND status IN ('PENDING','CONFIRMED')", error[:2000], upload_id)

    async def collect_expired(self, limit: int = 100) -> list[dict]:
        """过期PENDING票据置EXPIRED并返回(供孤儿对象清理). 只动PENDING, 不碰已确认票."""
        rows = await self._m.fetch(
            "SELECT id, oss_key FROM upload_tickets "
            "WHERE status='PENDING' AND expires_at <= NOW() LIMIT %s", limit)
        for r in rows:
            await self._m.execute("UPDATE upload_tickets SET status='EXPIRED' WHERE id=%s AND status='PENDING'", r["id"])
        return rows
