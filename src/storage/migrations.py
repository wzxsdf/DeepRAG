# ponytail: 版本化数据库迁移(WP-08基础; FIX-02按真实MySQL验收重写, 20261223) —
# schema_migrations表记录已应用版本, 按序幂等应用.
# 真实MySQL暴露的三个缺陷(离线FakeMySQL曾掩盖): ① GET_LOCK/RELEASE_LOCK的%s参数从未绑定
# (空args触发%格式化→TypeError, init-db在新库上根本进不了迁移); ② 锁/DDL/释放经池散落在
# 不同连接 — MySQL命名锁是会话级, 必须同连接获取/迁移/释放; ③ "拿不到锁本轮跳过"会让其它
# 副本带着未升级schema继续服务, 滚动升级留下旧结构运行.
# 现实现: 从池取一条专用连接 → GET_LOCK(等待, 超时fail-fast) → 重读已应用版本 → 同连接执行
# DDL/INSERT记录 → finally RELEASE_LOCK(失败只告警, 不掩盖迁移异常) → 连接归还池.
# DDL在MySQL隐式提交: 不做跨语句事务回滚假设; 每个迁移自身幂等, 只有成功才INSERT版本记录, 半完成可重跑.
# 新迁移追加到MIGRATIONS末尾, 版本号递增; 不要修改已发布的迁移(存量库已按旧语义应用并记录).

from dataclasses import dataclass
from typing import Any, Awaitable, Callable

LOCK_NAME = "deeprag_migration"
DEFAULT_LOCK_TIMEOUT_SECONDS = 60  # 另一副本持锁时最多等待; 超时初始化失败(fail-fast), 不带旧schema服务


class MigrationLockError(RuntimeError):
    """迁移锁获取失败(GET_LOCK返回0=等待超时/NULL=内部错误) — 拒绝带未升级schema继续启动."""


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
    独立worker原子claim(SKIP LOCKED事务), 崩溃后过期租约可被重新认领, 退避重试有调度时间."""
    # FIX-02(真实MySQL集成测试发现): API-first启动路径只有repo ensure_schema(不建indexing_jobs),
    # 空库直接迁移时SHOW COLUMNS会1146 — 这里兜底建表. 注意不带FK: 裸库上父表链(tenants→…
    # →document_versions)尚不存在, 带FK会直接建表失败; canonical定义(含FK)以mysql_schema.sql为准,
    # init-db先跑的部署(推荐路径)本语句为no-op, 表结构与schema.sql完全一致.
    await mysql.execute(
        "CREATE TABLE IF NOT EXISTS indexing_jobs ("
        " id VARCHAR(50) PRIMARY KEY,"
        " version_id VARCHAR(50),"
        " stage VARCHAR(50) DEFAULT 'PARSING',"
        " status VARCHAR(20) DEFAULT 'PENDING',"
        " retry_count INTEGER DEFAULT 0,"
        " attempts INT NOT NULL DEFAULT 0,"
        " worker_id VARCHAR(80) NULL,"
        " lease_expires_at DATETIME NULL,"
        " next_run_at DATETIME NULL,"
        " error_msg TEXT,"
        " created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,"
        " updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP"
        ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4")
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
    # FIX-02(20261223验收): 旧库升级时, 迁移前崩溃遗留的 RUNNING 且无租约 的任务,
    # 认领候选(RUNNING AND lease_expires_at<NOW())永远扫不到 → 会永久卡死, 重置为PENDING可被认领.
    # 幂等性: 重置后status='PENDING'不再匹配该条件; 正常RUNNING(有租约)的行不受影响; 重跑命中0行.
    await mysql.execute(
        "UPDATE indexing_jobs SET status='PENDING', worker_id=NULL "
        "WHERE status='RUNNING' AND lease_expires_at IS NULL")


async def _m003_message_metadata(mysql) -> None:
    """WP-05: 会话消息metadata列 — 持久化assistant回答的source/grounded/citations等,
    刷新后历史能恢复引用卡片与来源徽章(基线只存role/content, 引用全丢)."""
    # 同002: 空库直接迁移时表可能尚不存在(ConversationRepository.ensure_schema通常已建, 这里兜底)
    await mysql.execute(
        "CREATE TABLE IF NOT EXISTS conversation_messages ("
        "id BIGINT AUTO_INCREMENT PRIMARY KEY, conversation_id VARCHAR(64) NOT NULL, "
        "user_id VARCHAR(50) DEFAULT 'default', role VARCHAR(16) NOT NULL, content TEXT NOT NULL, "
        "created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, "
        "INDEX idx_conv (conversation_id), INDEX idx_user (user_id)"
        ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4")
    cols = {r["Field"] for r in await mysql.fetch("SHOW COLUMNS FROM conversation_messages")}
    if "metadata" not in cols:
        await mysql.execute("ALTER TABLE conversation_messages ADD COLUMN metadata TEXT NULL")


async def _m004_cache_epochs(mysql) -> None:
    """FIX-05: 查询缓存世代表 — 跨进程权威世代. 旧实现世代存Redis且失效失败只置本进程停用标志,
    worker失效失败时API进程继续命中旧答案到TTL; 现以DB单行自增为权威, 任何进程读世代都拿新值."""
    await mysql.execute(
        "CREATE TABLE IF NOT EXISTS cache_epochs ("
        " tenant_id VARCHAR(50) PRIMARY KEY,"
        " epoch BIGINT NOT NULL DEFAULT 0,"
        " updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP"
        ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4")


async def _m005_v11_identity_usage(mysql) -> None:
    """v1.1: 管理员/邀请码/审计 + 配额覆盖/用量账本.

    新装由 mysql_schema.sql 直接包含; 存量库在这里幂等补列/建表。
    users 的 role/is_active/token_version 默认值让旧账号保持普通可用用户,
    管理员由部署后的 `deeprag admin bootstrap` 显式授予。
    """
    # 与002/003同理：允许空库直接 apply_pending_migrations（不先跑 schema.sql），
    # 这里给出自包含兜底；正常 init-db 路径已由 mysql_schema.sql 建好同结构表。
    await mysql.execute(
        "CREATE TABLE IF NOT EXISTS users ("
        " id VARCHAR(50) PRIMARY KEY, tenant_id VARCHAR(50), email VARCHAR(100) UNIQUE NOT NULL,"
        " name VARCHAR(100) DEFAULT '', password_hash VARCHAR(100) NULL,"
        " role VARCHAR(20) NOT NULL DEFAULT 'user', is_active TINYINT(1) NOT NULL DEFAULT 1,"
        " token_version INT NOT NULL DEFAULT 0, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,"
        " mcp_token_hash CHAR(64) NULL, mcp_token_expires_at DATETIME NULL"
        ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4")
    cols = {r["Field"] for r in await mysql.fetch("SHOW COLUMNS FROM users")}
    plans = [
        ("role", "ADD COLUMN role VARCHAR(20) NOT NULL DEFAULT 'user'"),
        ("is_active", "ADD COLUMN is_active TINYINT(1) NOT NULL DEFAULT 1"),
        ("token_version", "ADD COLUMN token_version INT NOT NULL DEFAULT 0"),
    ]
    for col, ddl in plans:
        if col not in cols:
            await mysql.execute(f"ALTER TABLE users {ddl}")
    await mysql.execute(
        "CREATE TABLE IF NOT EXISTS invite_codes ("
        " id VARCHAR(50) PRIMARY KEY, code_hash CHAR(64) NOT NULL UNIQUE,"
        " email VARCHAR(100) NULL, role VARCHAR(20) NOT NULL DEFAULT 'user',"
        " expires_at DATETIME NOT NULL, max_uses INT NOT NULL DEFAULT 1,"
        " used_count INT NOT NULL DEFAULT 0, revoked_at DATETIME NULL,"
        " created_by VARCHAR(50) NOT NULL, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,"
        " INDEX idx_invite_summary (revoked_at, expires_at)"
        ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4")
    await mysql.execute(
        "CREATE TABLE IF NOT EXISTS audit_logs ("
        " id BIGINT AUTO_INCREMENT PRIMARY KEY, actor_user_id VARCHAR(50) NOT NULL,"
        " action VARCHAR(80) NOT NULL, target_type VARCHAR(40) NULL, target_id VARCHAR(100) NULL,"
        " details JSON NULL, request_id VARCHAR(64) NULL,"
        " created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,"
        " INDEX idx_audit_actor (actor_user_id, created_at),"
        " INDEX idx_audit_target (target_type, target_id)"
        ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4")
    await mysql.execute(
        "CREATE TABLE IF NOT EXISTS user_quota_overrides ("
        " user_id VARCHAR(50) PRIMARY KEY, updates_per_minute INT NULL,"
        " daily_queries INT NULL, monthly_queries INT NULL, monthly_tokens BIGINT NULL,"
        " monthly_cost_micros BIGINT NULL, max_storage_bytes BIGINT NULL,"
        " max_documents INT NULL, max_kbs INT NULL, max_pending_jobs INT NULL,"
        " updated_by VARCHAR(50) NULL,"
        " updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP"
        ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4")
    await mysql.execute(
        "CREATE TABLE IF NOT EXISTS usage_ledger ("
        " id BIGINT AUTO_INCREMENT PRIMARY KEY, request_id VARCHAR(64) NULL,"
        " user_id VARCHAR(50) NOT NULL, purpose VARCHAR(30) NOT NULL,"
        " model VARCHAR(160) NOT NULL, prompt_tokens BIGINT NOT NULL DEFAULT 0,"
        " completion_tokens BIGINT NOT NULL DEFAULT 0, cost_micros BIGINT NOT NULL DEFAULT 0,"
        " estimated TINYINT(1) NOT NULL DEFAULT 0, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,"
        " INDEX idx_usage_user_time (user_id, created_at), INDEX idx_usage_request (request_id)"
        ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4")
    await mysql.execute(
        "CREATE TABLE IF NOT EXISTS quota_counters ("
        " counter_key VARCHAR(191) PRIMARY KEY, used_value BIGINT NOT NULL DEFAULT 0,"
        " updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP"
        ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4")


async def _m006_v11_runtime_controls(mysql) -> None:
    """v1.1: 运维紧急停用开关 + 查询级模型并发租约.

    开关持久化在 MySQL（管理员 API 可即时切换，无需重启）；并发租约带 expires_at，
    进程崩溃/请求异常未释放时到期自动回收。
    """
    await mysql.execute(
        "CREATE TABLE IF NOT EXISTS ops_switches ("
        " name VARCHAR(64) PRIMARY KEY, enabled TINYINT(1) NOT NULL DEFAULT 0,"
        " reason VARCHAR(255) NULL, updated_by VARCHAR(50) NULL,"
        " updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP"
        ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4")
    await mysql.execute(
        "CREATE TABLE IF NOT EXISTS model_call_leases ("
        " lease_id VARCHAR(64) PRIMARY KEY, user_id VARCHAR(50) NULL,"
        " kind VARCHAR(20) NOT NULL DEFAULT 'query', acquired_at DATETIME NOT NULL,"
        " expires_at DATETIME NOT NULL, INDEX idx_model_lease_expires (expires_at)"
        ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4")


MIGRATIONS: list[Migration] = [
    Migration("001", "upload_tickets: 上传票据表(归属/幂等/过期)", _m001_upload_tickets),
    Migration("002", "indexing_jobs租约列(attempts/worker/lease/退避)", _m002_job_lease_columns),
    Migration("003", "conversation_messages.metadata(历史引用恢复)", _m003_message_metadata),
    Migration("004", "cache_epochs: 查询缓存跨进程世代(失效权威)", _m004_cache_epochs),
    Migration("005", "v1.1 身份管理/审计/配额覆盖/用量账本", _m005_v11_identity_usage),
    Migration("006", "v1.1 运维紧急停用开关 + 模型并发租约", _m006_v11_runtime_controls),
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


async def apply_pending_migrations(mysql, log=None,
                                   lock_timeout: int = DEFAULT_LOCK_TIMEOUT_SECONDS) -> list[str]:
    """应用所有未记录的迁移, 返回本次应用的版本号列表(空=无待应用). 幂等: 已记录的跳过.
    FIX-02: 全程持同一条专用连接 — GET_LOCK(带参数, 等待而非跳过) → 拿到锁后重读已应用版本
    (等待期间另一实例可能已做完) → 同连接DDL/记录 → finally同连接RELEASE_LOCK.
    锁超时抛MigrationLockError让启动/初始化失败(带清楚原因), 而不是带旧schema继续服务."""
    say = log or (lambda _msg: None)
    async with mysql.dedicated_conn() as conn:
        # MySQL命名锁语义: 1=获得, 0=等待超时, NULL=内部错误 — 只有1才继续
        row = await conn.fetchrow("SELECT GET_LOCK(%s, %s) AS ok", LOCK_NAME, int(lock_timeout))
        got = (row or {}).get("ok")
        if got != 1:
            raise MigrationLockError(
                f"迁移锁{LOCK_NAME}获取失败(GET_LOCK→{got!r}, 等待{int(lock_timeout)}s): "
                "另一实例可能长时间持锁或连接异常; 拒绝带未升级schema继续启动")
        try:
            applied = await _ensure_migration_table(conn)
            done: list[str] = []
            for m in MIGRATIONS:
                if m.version in applied:
                    continue
                await m.apply(conn)  # DDL隐式提交; 迁移自身幂等, 中途失败可安全重跑
                await conn.execute(
                    "INSERT INTO schema_migrations (version, name) VALUES (%s, %s)", m.version, m.name)
                done.append(m.version)
                say(f"✓ 迁移 {m.version} {m.name}")
            return done
        finally:
            # 释放失败只告警不掩盖原始迁移异常; 连接归还池前尽力释放,
            # 仍未释放的锁会随该会话结束(连接关闭)由服务端回收
            try:
                await conn.execute("DO RELEASE_LOCK(%s)", LOCK_NAME)
            except Exception as release_err:
                say(f"· RELEASE_LOCK失败(锁将随连接关闭释放): {release_err}")


async def pending_versions(mysql) -> list[str]:
    """未应用的版本号(诊断/doctor用)."""
    applied = await _ensure_migration_table(mysql)
    return [m.version for m in MIGRATIONS if m.version not in applied]
