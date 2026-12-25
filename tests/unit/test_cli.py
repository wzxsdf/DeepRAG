# deeprag CLI(20261207): 入口装配 / SQL切分 / init-db幂等 — 全部离线(假MySQLStore), 不依赖外部服务

import re
import subprocess
import sys
from pathlib import Path

import pytest

from src.cli import db as cli_db
from src.cli.main import build_parser, main
from src.evaluation.baseline import trials_dir

REPO = Path(__file__).resolve().parents[2]


class FakeMySQL:
    """够用的MySQL语义子集: 记录执行过的SQL; SHOW TABLES/COLUMNS/INDEX 按"已存在"集合应答;
    CREATE INDEX 撞已有索引时报1061(真实MySQL行为); fail 里的子串命中则抛错。"""

    def __init__(self, existing_columns=frozenset(), existing_indexes=frozenset(), fail=()):
        self.executed: list[str] = []
        self.tables: set[str] = set()
        self.columns = set(existing_columns)
        self.indexes = set(existing_indexes)
        self.fail = tuple(fail)
        self.migrations_applied: list[str] = []

    # FIX-02: 迁移在专用连接上执行; 假对象自任连接(编排单测, SQL正确性由tests/integration真实MySQL用例证明)
    def dedicated_conn(self):
        import contextlib

        @contextlib.asynccontextmanager
        async def _session():
            yield self
        return _session()

    async def begin(self):
        pass

    async def commit(self):
        pass

    async def rollback(self):
        pass

    async def execute(self, sql, *args):
        self.executed.append(sql)
        if any(f in sql for f in self.fail):
            raise Exception(f"1064 You have an error in your SQL syntax near '{sql[:30]}'")
        index_m = cli_db._INDEX_RE.match(sql)
        alter_m = re.match(r"ALTER TABLE `?(\w+)`? ADD COLUMN (\w+)", sql)
        table_m = cli_db._TABLE_RE.match(sql)
        if sql.startswith("INSERT INTO schema_migrations"):
            self.migrations_applied.append(args[0])
        if index_m:
            name, table = index_m.groups()
            if name in self.indexes:
                raise Exception("1061 (42000): Duplicate key name '%s'" % name)
            self.indexes.add(name)
        elif alter_m:
            self.columns.add(f"{alter_m.group(1)}.{alter_m.group(2)}")
        elif table_m:
            table = table_m.group(1)
            self.tables.add(table)
            for line in sql.splitlines()[1:]:
                m = re.match(r"\s*`?(\w+)`?\s+(VARCHAR|CHAR|INT|BIGINT|TIMESTAMP|JSON|TEXT)", line, re.I)
                if m:
                    self.columns.add(f"{table}.{m.group(1)}")

    async def fetchrow(self, sql, *args):
        if "GET_LOCK" in sql:
            return {"ok": 1}  # 迁移锁总是拿到(单副本语义)
        return None

    async def fetch(self, sql, *args):
        if sql.startswith("SHOW TABLES LIKE"):
            exists = args[0] in self.tables or any(c.startswith(args[0] + ".") for c in self.columns)
            return [{"Tables_in_x": args[0]}] if exists else []
        if sql.startswith("SELECT version FROM schema_migrations"):
            return [{"version": v} for v in self.migrations_applied]
        if sql.startswith("SHOW COLUMNS FROM") and "LIKE" in sql:
            table = re.search(r"FROM `(\w+)`", sql).group(1)
            return [{"Field": args[0]}] if f"{table}.{args[0]}" in self.columns else []
        if sql.startswith("SHOW COLUMNS FROM"):
            table = re.search(r"FROM (\w+)", sql).group(1)
            return [{"Field": c.split(".", 1)[1]} for c in self.columns if c.startswith(table + ".")]
        if sql.startswith("SHOW INDEX FROM"):
            return [{"Key_name": args[0]}] if args[0] in self.indexes else []
        raise AssertionError(f"假MySQL没实现的查询: {sql}")


SCHEMA_COLUMNS = frozenset(  # 一张"存量库": 表都在, 但缺生命周期列和二级索引
    f"{t}.{c}" for t, cols in {
        "tenants": "id name created_at", "users": "id tenant_id email created_at",
        "knowledge_bases": "id tenant_id owner_id name embedding_model config_json created_at",
        "documents": "id kb_id title active_version_id acl_policy created_at",
        "document_versions": "id document_id oss_key sha256 file_size status created_at",
        "chunks": "id version_id parent_id page heading_path content_hash oss_key created_at",
        "indexing_jobs": "id version_id stage status retry_count error_msg created_at updated_at",
        "conversations": "id user_id created_at", "messages": "id conversation_id role content citations created_at",
        "conversation_messages": "id conversation_id user_id role content created_at",
    }.items() for c in cols.split())


def _run(coro):
    import asyncio

    return asyncio.run(coro)


def test_split_sql_statements_drops_comments_and_keeps_quoted_semicolons():
    sql = (
        "-- 注释里有分号; 会把后面的语句切开\n"
        "CREATE TABLE a (x VARCHAR(10) DEFAULT 'a;b');\n\n"
        "CREATE TABLE b (y VARCHAR(10) DEFAULT \"c;d\" -- 行内注释; 带分号\n, z INT);\n"
        "CREATE INDEX i1 ON a (x);"
    )
    assert cli_db.split_sql_statements(sql) == [
        "CREATE TABLE a (x VARCHAR(10) DEFAULT 'a;b')",
        'CREATE TABLE b (y VARCHAR(10) DEFAULT "c;d" \n, z INT)',
        "CREATE INDEX i1 ON a (x)",
    ]


def test_real_schema_splits_into_intact_statements():
    stmts = cli_db.schema_statements()
    tables = [s for s in stmts if s.upper().startswith("CREATE TABLE")]
    indexes = [s for s in stmts if s.upper().startswith("CREATE INDEX")]
    assert (len(tables), len(indexes)) == (19, 9)  # v1.1:+5 identity/audit/quota +2 runtime-control tables
    assert all("--" not in s for s in stmts)
    # 回归: 注释"运行时主用表; 20261204自包含化"曾把这张表的CREATE从中间切开
    conv = next(s for s in tables if "conversation_messages (" in s)
    assert conv.startswith("CREATE TABLE IF NOT EXISTS conversation_messages") and "INDEX idx_conv" in conv


def test_init_db_on_fresh_database_creates_everything():
    mysql = FakeMySQL()
    result = _run(cli_db.init_db(mysql))
    assert len(result["created"]) == 28 and not result["existing"] and not result["altered"]
    assert not result["failed"]
    assert result["runtime"] == ["UserRepository", "ConversationRepository", "KBRepository",
                                 "DocumentRepository"]
    assert "conversation_messages" in mysql.tables and "idx_conv_user" in mysql.indexes
    assert result["migrated"] == ["001", "002", "003", "004", "005", "006"], "迁移001~006必须全部记录为已应用"


def test_init_db_is_idempotent():
    mysql = FakeMySQL()
    first = _run(cli_db.init_db(mysql))
    second = _run(cli_db.init_db(mysql))
    assert len(first["created"]) == 28
    assert second["created"] == [] and len(second["existing"]) == 28
    assert second["altered"] == [] and second["failed"] == []
    assert second["migrated"] == [], "已应用的迁移不得重复执行"


def test_init_db_patches_existing_tables_and_missing_indexes():
    mysql = FakeMySQL(existing_columns=SCHEMA_COLUMNS)
    result = _run(cli_db.init_db(mysql))
    assert sorted(result["altered"]) == sorted(
        f"{t}.{c}" for t, c, _ in cli_db.LIFECYCLE_COLUMNS)
    assert "knowledge_bases" in result["existing"] and "idx_kb_owner" in result["created"]
    assert "knowledge_bases.status" in mysql.columns and not result["failed"]
    # 再跑一遍: 不再补列
    assert _run(cli_db.init_db(mysql))["altered"] == []


def test_init_db_reports_real_failures():
    mysql = FakeMySQL(fail=("CREATE INDEX idx_doc_kb",))
    result = _run(cli_db.init_db(mysql))
    assert "idx_doc_kb" in result["failed"] and len(result["failed"]) == 1


def test_parser_wires_subcommands_and_flags():
    parser = build_parser()
    run = parser.parse_args(["eval", "run", "--only", "crag", "--resumable", "--max-q", "10"])
    assert (run.only, run.resumable, run.max_q) == ("crag", True, 10)
    agg = parser.parse_args(["eval", "aggregate", "--v2", "20261129_053117"])
    assert (agg.v2, agg.trial_ids) == (True, ["20261129_053117"])
    cal = parser.parse_args(["eval", "calibrate-rerank", "--pos-n", "5"])
    assert cal.pos_n == 5
    check = parser.parse_args(["mcp-check", "--", "deeprag-mcp", "--port", "x"])
    assert check.command == ["deeprag-mcp", "--port", "x"]
    lb = parser.parse_args(["bench", "longbench", "--data", "d", "--datasets", "a, b", "--per-dataset", "3",
                            "--qdrant-port", "16333", "--allow-web", "--retry-rounds", "1"])
    assert (lb.datasets, lb.per_dataset, lb.qdrant_port, lb.allow_web) == ("a, b", 3, 16333, True)
    assert lb.qdrant_host is None and not lb.allow_remote_qdrant and not lb.keep_collection
    assert lb.retry_rounds == 1 and lb.timeout == 300
    assert parser.parse_args(["bench", "score", "--workspace", "w"]).workspace == "w"


def test_main_without_command_prints_help_and_returns_2(capsys):
    assert main([]) == 2
    assert "init-db" in capsys.readouterr().out


def test_main_version_flag(capsys):
    with pytest.raises(SystemExit) as e:
        main(["--version"])
    assert e.value.code == 0
    assert capsys.readouterr().out.startswith("deeprag ")


def test_trials_dir_resolves_inside_repo():
    assert trials_dir() == REPO / "docs" / "trials"


def test_legacy_scripts_forward_to_cli():
    # 旧入口必须继续可用(README/文章里引用着): --help 走到对应子命令即退出, 不触碰任何外部服务
    # WP-09: 子进程统一UTF-8(env注入, 不删断言"变绿") — 中文Windows子进程默认按本地代码页(GBK)输出,
    # 父进程按utf-8解码曾报UnicodeDecodeError; CI与本地行为不再随控制台代码页漂移
    import os

    env = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}
    for script, marker in [("run_w2_eval.py", "deeprag eval run"), ("aggregate_baseline.py", "deeprag eval aggregate"),
                           ("calibrate_rerank.py", "deeprag eval calibrate-rerank"),
                           ("test_mcp_stdio.py", "deeprag mcp-check")]:
        proc = subprocess.run([sys.executable, str(REPO / "scripts" / script), "--help"],
                              capture_output=True, text=True, encoding="utf-8",
                              env=env, timeout=60)
        assert proc.returncode == 0, (script, proc.stderr[-300:])
        assert marker in proc.stdout
