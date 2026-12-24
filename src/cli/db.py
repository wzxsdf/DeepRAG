# ponytail: init-db(20261207, 原scripts/init_mysql.py迁入) — schema建表 + 存量表补列 + repositories运行时DDL, 全程幂等。
# 与lifespan启动收敛同口径: 跑完后不必先起API, seed/脚本即可直接用库。

import re
from importlib.resources import files

# 存量表补列(CREATE TABLE IF NOT EXISTS不改已有表, 须ALTER) — 与原脚本一致
LIFECYCLE_COLUMNS = [
    ("knowledge_bases", "status", "ADD COLUMN status VARCHAR(20) DEFAULT 'ACTIVE'"),
    ("knowledge_bases", "deleted_at", "ADD COLUMN deleted_at TIMESTAMP NULL"),
    ("knowledge_bases", "deleted_by", "ADD COLUMN deleted_by VARCHAR(50)"),
    ("documents", "deleted_at", "ADD COLUMN deleted_at TIMESTAMP NULL"),
    ("documents", "deleted_by", "ADD COLUMN deleted_by VARCHAR(50)"),
]

# MySQL没有 CREATE INDEX IF NOT EXISTS: 重复执行报1061(Duplicate key name) → 视为已存在(并发竞态时的兜底)
_EXISTING_ERRORS = ("already exists", "Duplicate key name")
_TABLE_RE = re.compile(r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?`?(\w+)`?", re.IGNORECASE)
_INDEX_RE = re.compile(r"CREATE\s+INDEX\s+(\w+)\s+ON\s+(\w+)", re.IGNORECASE)


def split_sql_statements(sql: str) -> list[str]:
    """按`;`切分SQL语句: 丢弃 `--` 注释、保留引号串内的分号。
    原脚本按裸分号split: schema注释里的分号(如"运行时主用表; 20261204自包含化")会把紧随其后的
    CREATE TABLE 从中间切开成语法错误 — 一直没暴露只因API启动时ensure_schema兜底建了那张表。"""
    statements: list[str] = []
    buf: list[str] = []
    i, n = 0, len(sql)
    while i < n:
        ch = sql[i]
        if ch in "'\"`":  # 引号串原样保留(反斜杠转义; '' 双写引号两次进出引号态, 净效果等价)
            j = i + 1
            while j < n and sql[j] != ch:
                j += 2 if sql[j] == "\\" else 1
            buf.append(sql[i:j + 1])
            i = j + 1
        elif sql.startswith("--", i):  # 行内注释丢弃(换行保留, 充当空白)
            j = sql.find("\n", i)
            i = n if j < 0 else j
        elif ch == ";":
            text = "".join(buf).strip()
            if text:
                statements.append(text)
            buf = []
            i += 1
        else:
            buf.append(ch)
            i += 1
    text = "".join(buf).strip()
    if text:
        statements.append(text)
    return statements


def schema_statements() -> list[str]:
    """src/storage/mysql_schema.sql → 语句列表(随包分发, 任意工作目录可用)。"""
    text = files("src.storage").joinpath("mysql_schema.sql").read_text(encoding="utf-8")
    return split_sql_statements(text)


async def init_db(mysql, log=None, migration_lock_timeout: int | None = None) -> dict[str, list[str]]:
    """对已连接的MySQLStore执行初始化。返回 {created, existing, altered, runtime, failed}(单测可断言)。
    log: 可选的进度回调(str → None); failed非空表示有非"已存在"类的错误。
    migration_lock_timeout: 迁移锁等待秒(FIX-02); None→migrations模块默认。
    迁移锁超时抛MigrationLockError(init-db以非零退出, 不带旧schema假装成功)。"""
    out: dict[str, list[str]] = {"created": [], "existing": [], "altered": [], "runtime": [],
                                 "migrated": [], "failed": []}
    say = log or (lambda _msg: None)
    for stmt in schema_statements():
        index_m, table_m = _INDEX_RE.match(stmt), _TABLE_RE.match(stmt)
        if index_m:  # 先探测再建(幂等不靠解析报错文本; 报错文本兜底留给并发竞态)
            name, table = index_m.groups()
            kind, probe = "索引", f"SHOW INDEX FROM {table} WHERE Key_name=%s"
        elif table_m:
            name, kind, probe = table_m.group(1), "表", "SHOW TABLES LIKE %s"
        else:
            out["failed"].append(stmt[:40])
            say(f"✗ schema里有不认识的语句: {stmt[:60]}")
            continue
        if await mysql.fetch(probe, name):
            out["existing"].append(name)
            say(f"· {kind} {name} 已存在")
            continue
        try:
            await mysql.execute(stmt)
            out["created"].append(name)
            say(f"✓ {kind} {name}")
        except Exception as e:
            if any(marker in str(e) for marker in _EXISTING_ERRORS):
                out["existing"].append(name)
                say(f"· {kind} {name} 已存在")
            else:
                out["failed"].append(name)
                say(f"✗ {kind} {name} → {e}")

    for table, col, add_sql in LIFECYCLE_COLUMNS:
        if await mysql.fetch(f"SHOW COLUMNS FROM `{table}` LIKE %s", col):
            continue
        try:
            await mysql.execute(f"ALTER TABLE `{table}` {add_sql}")
            out["altered"].append(f"{table}.{col}")
            say(f"✓ 补列 {table}.{col}")
        except Exception as e:
            out["failed"].append(f"{table}.{col}")
            say(f"✗ 补列 {table}.{col} → {e}")

    # ponytail: 运行时DDL与lifespan逐项同口径(default租户/users补列/会话表/二级索引), 幂等
    from src.storage.repositories import (
        ConversationRepository,
        DocumentRepository,
        KBRepository,
        UserRepository,
    )
    for repo in (UserRepository, ConversationRepository, KBRepository, DocumentRepository):
        await repo(mysql).ensure_schema()
        out["runtime"].append(repo.__name__)

    # WP-08: 版本化迁移(schema_migrations记录, 按序幂等) — 升级路径统一入口, 新装与存量库都跑
    # FIX-02: 与API lifespan共享同一安全实现(专用连接持锁/重读/同连接DDL/释放); 锁超时抛错失败
    from src.storage.migrations import DEFAULT_LOCK_TIMEOUT_SECONDS, apply_pending_migrations
    out["migrated"] = await apply_pending_migrations(
        mysql, log=say,
        lock_timeout=migration_lock_timeout or DEFAULT_LOCK_TIMEOUT_SECONDS)
    return out


async def _run() -> int:
    from src.core.config import get_settings
    from src.storage.mysql import MySQLStore

    cfg = get_settings().mysql_cfg
    lock_timeout = get_settings().migration_lock_timeout_seconds
    mysql = MySQLStore(cfg=cfg)
    await mysql.connect()
    from src.storage.migrations import MigrationLockError
    try:
        result = await init_db(mysql, log=print, migration_lock_timeout=lock_timeout)
    except MigrationLockError as e:  # FIX-02: 锁超时给可读错误并以非零退出, 不打印裸traceback
        print(f"✗ 迁移锁获取失败, init-db中止: {e}")
        return 1
    finally:
        await mysql.close()
    print(f"\n✓ MySQL表初始化完成: {cfg.host}:{cfg.port}/{cfg.db} "
          f"(新建{len(result['created'])} 已存在{len(result['existing'])} 补列{len(result['altered'])})")
    if result["failed"]:
        print(f"✗ 以下语句执行失败: {', '.join(result['failed'])}")
        return 1
    return 0


def run(_args) -> int:
    import asyncio

    return asyncio.run(_run())
