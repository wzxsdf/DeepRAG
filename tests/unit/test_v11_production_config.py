"""v1.1 production profile guardrails (local development remains permissive)."""

import json
from types import SimpleNamespace

import pytest

from src.core.config import Settings, get_settings
from src.core.lifespan import _validate_production_settings
from src.security.accounts import hash_invite_code, normalize_email, validate_password


def _prod(**over):
    values = dict(
        app_env="production", jwt_secret="x" * 48, mysql_password="very-strong-db-password",
        redis_password="very-strong-redis-password", qdrant_api_key="very-strong-qdrant-key",
        public_base_url="https://rag.example.com", api_cors_origins="https://rag.example.com",
        seed_demo=False, registration_mode="invite", storage_backend="local",
        local_storage_dir="data/objects", query_monthly_cost_budget_micros=50_000_000,
        global_monthly_cost_budget_micros=200_000_000,
        usage_price_table_json=json.dumps({"*": {"input_micros_per_million": 2_000_000,
                                                  "output_micros_per_million": 8_000_000}}),
    )
    values.update(over)
    return Settings(_env_file=None, **values)


def test_production_profile_accepts_hardened_settings():
    _validate_production_settings(_prod())
    _validate_production_settings(Settings(_env_file=None))  # development default is unchanged


@pytest.mark.parametrize("override,needle", [
    ({"jwt_secret": "short"}, "JWT_SECRET"),
    ({"mysql_password": "deeprag_dev"}, "MYSQL_PASSWORD"),
    ({"jwt_secret": "replace-with-a-long-random-token-value"}, "JWT_SECRET"),
    ({"mysql_password": "replace-with-strong-db-password"}, "MYSQL_PASSWORD"),
    ({"redis_password": ""}, "REDIS_PASSWORD"),
    ({"qdrant_api_key": "replace-with-strong-qdrant-api-key"}, "QDRANT_API_KEY"),
    ({"public_base_url": "http://rag.example.com"}, "PUBLIC_BASE_URL"),
    ({"public_base_url": "https://localhost"}, "PUBLIC_BASE_URL"),
    ({"seed_demo": True}, "SEED_DEMO"),
    ({"registration_mode": "open"}, "REGISTRATION_MODE"),
    ({"api_cors_origins": "https://rag.example.com,http://localhost:5173"}, "API_CORS"),
    ({"query_monthly_cost_budget_micros": 0}, "费用额度"),
    ({"usage_price_table_json": ""}, "USAGE_PRICE_TABLE_JSON"),
    ({"usage_price_table_json": "not-json"}, "USAGE_PRICE_TABLE_JSON"),
])
def test_production_profile_rejects_unsafe_defaults(override, needle):
    with pytest.raises(RuntimeError, match=needle):
        _validate_production_settings(_prod(**override))


def test_public_base_url_drives_signed_object_urls(tmp_path):
    from src.storage.factory import build_object_store

    s = Settings(_env_file=None, app_env="development", storage_backend="local",
                 local_storage_dir=str(tmp_path), local_storage_base_url="http://localhost:8000",
                 public_base_url="https://rag.example.com/", jwt_secret="test-secret")
    store = build_object_store(s)
    assert store.base_url == "https://rag.example.com"
    assert s.public_base_url.rstrip("/") == "https://rag.example.com"


def test_proxy_headers_ignored_unless_explicitly_trusted(monkeypatch):
    from apps.api import ratelimit

    s = get_settings()
    req = SimpleNamespace(headers={"x-forwarded-for": "203.0.113.7, 10.0.0.2"},
                          client=SimpleNamespace(host="172.18.0.5"))
    monkeypatch.setattr(s, "trust_proxy_headers", False)
    assert ratelimit.client_ip(req) == "172.18.0.5"
    monkeypatch.setattr(s, "trust_proxy_headers", True)
    assert ratelimit.client_ip(req) == "203.0.113.7"


def test_account_helper_rules():
    assert normalize_email("  User@Example.COM ") == "user@example.com"
    assert hash_invite_code(" abc ") == hash_invite_code("abc") and len(hash_invite_code("abc")) == 64
    assert validate_password("short") is not None
    assert validate_password("x" * 73) is not None
    assert validate_password("long-enough-pass") is None


def test_production_compose_sets_resource_limits_and_only_caddy_publishes_ports():
    yaml = pytest.importorskip("yaml")
    from pathlib import Path

    path = Path(__file__).resolve().parents[2] / "docker-compose.prod.yml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    services = data["services"]
    for name in ("mysql", "redis", "qdrant", "api", "worker", "web", "caddy"):
        svc = services[name]
        assert svc.get("mem_limit"), f"{name} 缺少 mem_limit"
        assert svc.get("cpus"), f"{name} 缺少 cpus"
        assert svc.get("pids_limit"), f"{name} 缺少 pids_limit"
        assert svc.get("logging"), f"{name} 缺少日志轮转"
    # only the reverse proxy may publish host ports; data/api/web stay internal
    for name, svc in services.items():
        if name == "caddy":
            assert svc.get("ports")
        else:
            assert "ports" not in svc, f"{name} 不应发布宿主机端口"
    # API/worker run as non-root uid 10001; a one-shot root init fixes the objects volume owner.
    assert services["api"].get("user") == "10001:10001"
    assert services["worker"].get("user") == "10001:10001"
    assert services["objects-init"].get("user") == "0:0"
    assert services["api"]["depends_on"]["objects-init"]["condition"] == "service_completed_successfully"
    assert services["worker"]["depends_on"]["objects-init"]["condition"] == "service_completed_successfully"
