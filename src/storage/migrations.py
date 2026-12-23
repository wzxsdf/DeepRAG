# ponytail: 版本化数据库迁移(WP-08基础, 20261223) — schema_migrations表记录已应用版本, 按序幂等应用.
# 与init-db的"探测再建"同口径: 每个迁移自带的apply必须幂等(表/列存在检查), 半失败重跑可续.
# 多副本安全: GET_LOCK('deeprag_migration')串行化, 拿不到锁直接跳过(另一副本在做).
# 新迁移追加到MIGRATIONS末尾, 版本号递增; 不要修改已发布的迁移(存量库已按旧语义应用并记录).

from dataclasses import dataclass
from typing import Any, Awaitable, Callable

LOCK_NAME = "deeprag_migration"


@dataclass
class Migration:
    version: str                                   # 如"001", schema_migrations主键
    name: str
    apply: Callable[[Any], Awaitable[None]]        # async (mysql) -> None, 必须幂等


async def _m001_upload_tickets(mysql) -> None:
    """WP-02: 上传票据表 — presign时绑定user/kb/key/大小, confirm凭票校验, 不再把裸oss_key当授权凭据."""
    if await mysql.fetch("SHOW TABLES LIKE %s", "upload_tickets"):
        return
    await mysql.execute(
        "CREATE TABLE upload_tickets ("
        " id VARCHAR(50) PRIMARY KEY,"
        " user_id VARCHAR(50) NOT NULL,"
        " kb_id VARCHAR(50) NOT NULL,"
        " title VARCHAR(200) NOT NULL,"
        " oss_key VARCHAR(500) NOT NULL,"
        " file_size BIGINT NOT NULL,"
        " status VARCHAR(20) NOT NULL DEFAULT 'PENDING',"   # PENDING/CONFIRMED/EXPIRED/FAILED
        " document_id VARCHAR(50) NULL,"                     # 首次confirm时绑定(幂等回放返回同一结果)
        " version_id VARCHAR(50) NULL,"
        " job_id VARCHAR(50) NULL,"
        " error_msg TEXT NULL,"
        " created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,"
        " expires_at DATETIME NOT NULL,"
        " confirmed_at DATETIME NULL,"
        " INDEX idx_ut_user (user_id, status),"
        " INDEX idx_ut_expires (expires_at)"
        ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4")


async def _m002_job_lease_columns(mysql) -> None:
    """WP-03: 入库任务租约列 — attempts/worker_id/lease_expires_at/next_run_at.
    独立worker原子claim(等价单条UPDATE), 崩溃后过期租约可被重新认领, 退避重试有调度时间."""
    cols = {r["Field"] for r in await mysql.fetch("SHOW COLUMNS FROM indexing_jobs")}
    plans = [
        ("attempts", "ADD COLUMN attempts INT NOT NULL DEFAULT 0"),
        ("worker_id", "ADD COLUMN worker_id VARCHAR(80) NULL"),
        ("lease_expires_at", "ADD COLUMN lease_expires_at DATETIME NULL"),
        ("next_run_at", "ADD COLUMN next_run_at DATETIME NULL"),
    ]
    for col, ddl in plans:
        if col not in cols:
            await mysql.execute(f"ALTER TABLE indexing_jobs {ddl}")


async def _m003_message_metadata(mysql) -> None:
    """WP-05: 会话消息metadata列 — 持久化assistant回答的source/grounded/citations等,
    刷新后历史能恢复引用卡片与来源徽章(基线只存role/content, 引用全丢)."""
    cols = {r["Field"] for r in await mysql.fetch("SHOW COLUMNS FROM conversation_messages")}
    if "metadata" not in cols:
        await mysql.execute("ALTER TABLE conversation_messages ADD COLUMN metadata TEXT NULL")


MIGRATIONS: list[Migration] = [
    Migration("001", "upload_tickets: 上传票据表(归属/幂等/过期)", _m001_upload_tickets),
    Migration("002", "indexing_jobs租约列(attempts/worker/lease/退避)", _m002_job_lease_columns),
    Migration("003", "conversation_messages.metadata(历史引用恢复)", _m003_message_metadata),
]


async def _ensure_migration_table(mysql) -> set[str]:
    """建schema_migrations(幂等)并返回已应用版本集合."""
    await mysql.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations ("
        " version VARCHAR(10) PRIMARY KEY,"
        " name VARCHAR(200) NOT NULL,"
        " applied_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP"
        ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4")
    return {r["version"] for r in await mysql.fetch("SELECT version FROM schema_migrations")}


async def apply_pending_migrations(mysql, log=None) -> list[str]:
    """应用所有未记录的迁移, 返回本次应用的版本号列表. 幂等: 已记录的跳过."""
    say = log or (lambda _msg: None)
    applied = await _ensure_migration_table(mysql)
    done: list[str] = []
    # MySQL命名锁: 多副本同时启动时只有一个做DDL, 其余本轮跳过(下次启动/重启再补)
    got_lock = (await mysql.fetchrow("SELECT GET_LOCK(%s, 0) AS ok") or {}).get("ok")
    if not got_lock:
        say("· 迁移锁被其他实例持有, 本轮跳过")
        return done
    try:
        for m in MIGRATIONS:
            if m.version in applied:
                continue
            await m.apply(mysql)
            await mysql.execute(
                "INSERT INTO schema_migrations (version, name) VALUES (%s, %s)", m.version, m.name)
            done.append(m.version)
            say(f"✓ 迁移 {m.version} {m.name}")
    finally:
        await mysql.execute("DO RELEASE_LOCK(%s)", LOCK_NAME)
    return done


async def pending_versions(mysql) -> list[str]:
    """未应用的版本号(诊断/doctor用)."""
    applied = await _ensure_migration_table(mysql)
    return [m.version for m in MIGRATIONS if m.version not in applied]
