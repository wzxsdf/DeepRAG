# ponytail: doctor 的离线单测 — 假客户端注入, 不连 MySQL/Qdrant、不发任何 API 请求。
# 覆盖: 密钥脱敏、.env 定位、JWT 只报有无、MySQL 表/列缺失、Qdrant 维度、对象存储、模型配置、报告格式。

import re
from types import SimpleNamespace

import pytest

from src.cli import doctor
from src.cli.db import LIFECYCLE_COLUMNS
from src.cli.main import build_parser


def _settings(**overrides):
    defaults = dict(
        jwt_secret="",
        mysql_host="localhost",
        mysql_port=3306,
        mysql_db="deeprag",
        mysql_password="",
        qdrant_api_key="",
        litellm_api_key="",
        litellm_base_url="",
        litellm_model="gpt-4o-mini",
        embedding_api_key="",
        embedding_base_url="",
        embedding_model="BAAI/bge-m3",
        embedding_dimensions=1024,
        rerank_model="BAAI/bge-reranker-v2-m3",
        tavily_api_key="",
        storage_backend="local",
        local_storage_dir="data/objects",
        oss_endpoint="",
        oss_bucket="deeprag-dev",
        oss_access_key_id="",
        oss_access_key_secret="",
        redis_password="",
        langfuse_secret_key="",
    )
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


class FakeDB:
    def __init__(self, tables, columns):
        self.tables = set(tables)
        self.columns = set(columns)

    async def fetch(self, sql, *args):
        if sql.startswith("SHOW TABLES LIKE"):
            return [{"Tables_in_x": args[0]}] if args[0] in self.tables else []
        if sql.startswith("SHOW COLUMNS FROM") and "LIKE" in sql:
            table = re.search(r"FROM `(\w+)`", sql).group(1)
            return [{"Field": args[0]}] if f"{table}.{args[0]}" in self.columns else []
        raise AssertionError(f"假MySQL没实现的查询: {sql}")


class FakeQdrant:
    def __init__(self, exists=False, size=None, version="1.15.0", fail=None):
        self.exists = exists
        self.size = size
        self.version = version
        self.fail = fail

    def info(self):
        if self.fail:
            raise RuntimeError(self.fail)
        return {"version": self.version}

    def collection_exists(self, name):
        if self.fail:
            raise RuntimeError(self.fail)
        return self.exists

    def get_collection(self, name):
        vectors = {"dense": SimpleNamespace(size=self.size)}
        return SimpleNamespace(config=SimpleNamespace(params=SimpleNamespace(vectors=vectors)))


def test_redact_replaces_every_secret_value():
    text = "auth failed: key=sk-abc and pw=hunter2"
    assert doctor.redact(text, ("sk-abc", "hunter2")) == "auth failed: key=*** and pw=***"
    assert doctor.redact("nothing to hide", ("",)) == "nothing to hide"


def test_check_jwt_secret_reports_presence_only():
    ok = doctor.check_jwt_secret(_settings(jwt_secret="super-secret-value"))
    assert ok.ok and "super-secret-value" not in ok.detail
    missing = doctor.check_jwt_secret(_settings(jwt_secret=""))
    assert not missing.ok and missing.hint


def test_check_env_file_prefers_explicit_path(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text("A=1\n", encoding="utf-8")
    monkeypatch.setenv("DEEPRAG_ENV_FILE", str(env_file))
    result = doctor.check_env_file(cwd=str(tmp_path / "elsewhere"))
    assert result.ok and str(env_file) in result.detail

    monkeypatch.setenv("DEEPRAG_ENV_FILE", str(tmp_path / "missing.env"))
    result = doctor.check_env_file(cwd=str(tmp_path))
    assert not result.ok and "不存在" in result.detail


def test_check_env_file_looks_in_cwd_when_unconfigured(tmp_path, monkeypatch):
    monkeypatch.delenv("DEEPRAG_ENV_FILE", raising=False)
    assert not doctor.check_env_file(cwd=str(tmp_path)).ok
    (tmp_path / ".env").write_text("A=1\n", encoding="utf-8")
    result = doctor.check_env_file(cwd=str(tmp_path))
    assert result.ok and str(tmp_path / ".env") in result.detail


@pytest.mark.parametrize(
    ("tables_ok", "columns_ok", "expected_ok", "marker"),
    [
        (False, True, False, "deeprag init-db"),
        (True, False, False, "生命周期列"),
        (True, True, True, "张表齐全"),
    ],
)
@pytest.mark.asyncio
async def test_check_mysql_tables_and_lifecycle_columns(tables_ok, columns_ok, expected_ok, marker):
    tables = doctor.required_tables()
    columns = {f"{table}.{column}" for table, column, _sql in LIFECYCLE_COLUMNS}
    result = await doctor.check_mysql(
        FakeDB(tables if tables_ok else [], columns if columns_ok else set()), _settings()
    )
    assert result.ok is expected_ok
    assert marker in (result.detail + " " + result.hint)


def test_check_qdrant_missing_collection_is_not_a_failure():
    result = doctor.check_qdrant(FakeQdrant(exists=False), "chunks", 1024, "http://localhost", 6333)
    assert result.ok and "尚未创建" in result.detail


def test_check_qdrant_dimension_mismatch_fails():
    result = doctor.check_qdrant(FakeQdrant(exists=True, size=2048), "chunks", 1024, "localhost", 6333)
    assert not result.ok and "2048" in result.detail and "1024" in result.detail


def test_check_qdrant_connection_error_is_reported():
    result = doctor.check_qdrant(FakeQdrant(fail="connection refused"), "chunks", 1024, "localhost", 6333)
    assert not result.ok and "connection refused" in result.detail


def test_check_object_store_local_writable(tmp_path):
    result = doctor.check_object_store(_settings(storage_backend="local", local_storage_dir=str(tmp_path)))
    assert result.ok and "可写" in result.detail


def test_check_object_store_local_not_writable(tmp_path):
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x", encoding="utf-8")
    result = doctor.check_object_store(
        _settings(storage_backend="local", local_storage_dir=str(blocker / "objects"))
    )
    assert not result.ok and "不可写" in result.detail


def test_check_object_store_oss_requires_all_credentials():
    missing = doctor.check_object_store(_settings(storage_backend="oss", oss_endpoint="ep"))
    assert not missing.ok and "OSS_ACCESS_KEY_ID" in missing.detail

    complete = doctor.check_object_store(
        _settings(
            storage_backend="oss",
            oss_endpoint="ep",
            oss_bucket="b",
            oss_access_key_id="id",
            oss_access_key_secret="secret",
        )
    )
    assert complete.ok


def test_check_object_store_rejects_unknown_backend():
    result = doctor.check_object_store(_settings(storage_backend="nope"))
    assert not result.ok and "nope" in result.detail


def test_check_model_config_requires_endpoints():
    missing = doctor.check_model_config(_settings())
    assert not missing.ok
    for name in ("LITELLM_API_KEY", "LITELLM_BASE_URL", "EMBEDDING_API_KEY", "EMBEDDING_BASE_URL"):
        assert name in missing.detail

    complete = doctor.check_model_config(
        _settings(
            litellm_api_key="k1",
            litellm_base_url="https://llm.example/v1",
            embedding_api_key="k2",
            embedding_base_url="https://embed.example/v1",
        )
    )
    assert complete.ok


def test_format_report_redacts_secret_in_failure_detail():
    checks = [doctor.Check("模型端点", False, "bad key sk-live-123", "rotate it")]
    report = doctor.format_report(checks, ("sk-live-123",))
    assert "sk-live-123" not in report
    assert "✗ 模型端点" in report and "→ rotate it" in report


def test_doctor_subcommand_is_registered():
    args = build_parser().parse_args(["doctor", "--no-call"])
    assert args.no_call is True
    assert args.func is not None
