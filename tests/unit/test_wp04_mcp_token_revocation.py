"""WP-04: MCP token 轮换必须立即生效 — server只缓存服务对象(MySQL池/Retriever), 不缓存授权结果;
每次kb_list/kb_search/kb_ask调用都重新验签+比对users.mcp_token_hash.

基线bug: server._deps首次解析token后把(user_id,tenant_id)一起缓存进_deps_cache,
Web端重新生成/清除令牌后, 旧进程直到重启仍能用旧token检索 — 与README"重新生成即旧令牌失效"承诺不符.
测试注入"已预热"的缓存(基线形态_deps_cache/修复形态_infra_cache都置为假对象),
覆盖假users表的hash模拟轮换, 断言下一次工具调用即auth_error且池不被重建."""

import json
from types import SimpleNamespace

import pytest

from src.mcp_server.core import McpAuthError


class FakeUserMySQL:
    """假MySQL池: fetchrow返回可变users行(轮换=现场覆盖hash); connect计数断言池不被重建."""

    def __init__(self, row):
        self.row = row
        self.connect_count = 0

    async def connect(self):
        self.connect_count += 1

    async def close(self):
        return None

    async def fetchrow(self, sql, *args):
        if "FROM users" in sql:
            return self.row
        return None

    async def fetch(self, sql, *args):
        return []

    async def execute(self, sql, *args):
        return 1


@pytest.fixture
def mcp_env(monkeypatch):
    monkeypatch.setenv("JWT_SECRET", "s3cret")
    monkeypatch.delenv("DEEPRAG_ENV_FILE", raising=False)
    from src.security.auth import create_mcp_token, hash_mcp_token

    tok = create_mcp_token("user_a", 30)
    monkeypatch.setenv("DEEPRAG_MCP_TOKEN", tok)
    from src.mcp_server import server

    mysql = FakeUserMySQL({"tenant_id": "default", "mcp_token_hash": hash_mcp_token(tok)})
    fake_retriever = SimpleNamespace()
    # 基线形态: 预热过的deps缓存(含授权结果) — 修复前工具永远复用它(复现bug)
    from src.mcp_server.core import McpDeps

    server._deps_cache = McpDeps(mysql=mysql, retriever=fake_retriever,
                                 user_id="user_a", tenant_id="default")
    # 修复形态: 只缓存服务对象, 授权每次现查
    server._infra_cache = SimpleNamespace(mysql=mysql, retriever=fake_retriever)
    yield server, mysql, tok
    server._deps_cache = None
    server._infra_cache = None


@pytest.mark.asyncio
async def test_kb_list_auth_error_after_rotation_without_restart(mcp_env):
    """token轮换/清空 → 同一进程下一次调用即auth_error; 恢复后才能成功."""
    server, mysql, tok = mcp_env
    assert json.loads(await server.kb_list()) == {"kbs": []}  # 初始可用
    # Web端重新生成令牌: 库里hash被覆盖, 进程不重启
    mysql.row["mcp_token_hash"] = "0" * 64
    out = await server.kb_list()
    assert out.startswith("auth_error"), f"轮换后下一次调用必须auth_error, got: {out}"
    # 清除令牌同样失效
    mysql.row["mcp_token_hash"] = None
    assert (await server.kb_list()).startswith("auth_error")
    # 恢复原令牌后恢复可用(证明是每次现查, 不是一次性拉黑)
    from src.security.auth import hash_mcp_token

    mysql.row["mcp_token_hash"] = hash_mcp_token(tok)
    assert json.loads(await server.kb_list()) == {"kbs": []}
    # 共享池复用: 全程不重建连接
    assert mysql.connect_count == 0


@pytest.mark.asyncio
async def test_kb_search_and_ask_auth_error_after_rotation(mcp_env):
    """三个工具口径一致: 授权失败发生在任何检索/预热之前."""
    server, mysql, _tok = mcp_env
    mysql.row["mcp_token_hash"] = "0" * 64
    out_search = await server.kb_search("关键词")
    out_ask = await server.kb_ask("问题")
    assert out_search.startswith("auth_error"), out_search
    assert out_ask.startswith("auth_error"), out_ask


@pytest.mark.asyncio
async def test_missing_token_auth_error(mcp_env, monkeypatch):
    server, _mysql, _tok = mcp_env
    monkeypatch.setenv("DEEPRAG_MCP_TOKEN", "")
    assert (await server.kb_list()).startswith("auth_error")


@pytest.mark.asyncio
async def test_invalid_signature_auth_error(mcp_env, monkeypatch):
    server, _mysql, _tok = mcp_env
    monkeypatch.setenv("DEEPRAG_MCP_TOKEN", "not-a-jwt")
    assert (await server.kb_list()).startswith("auth_error")


@pytest.mark.asyncio
async def test_expired_mcp_token_auth_error(mcp_env, monkeypatch):
    """过期令牌(负TTL)即使hash未轮换也立即失效(decode_claims验exp)."""
    server, mysql, _tok = mcp_env
    from src.security.auth import create_mcp_token, hash_mcp_token

    monkeypatch.setenv("DEEPRAG_MCP_TOKEN", create_mcp_token("user_a", -1))
    mysql.row["mcp_token_hash"] = hash_mcp_token(create_mcp_token("user_a", -1))
    assert (await server.kb_list()).startswith("auth_error")


@pytest.mark.asyncio
async def test_user_deleted_auth_error(mcp_env):
    server, mysql, _tok = mcp_env
    mysql.row = None  # 用户被删/不存在
    assert (await server.kb_list()).startswith("auth_error")


@pytest.mark.asyncio
async def test_login_jwt_still_accepted_per_call(mcp_env, monkeypatch):
    """登录JWT(24h exp, typ≠mcp)口径不变: 不比对指纹, 但每次调用仍验签名/exp/用户存在."""
    server, _mysql, _tok = mcp_env
    from src.security.auth import create_access_token

    monkeypatch.setenv("DEEPRAG_MCP_TOKEN", create_access_token("user_a"))
    assert json.loads(await server.kb_list()) == {"kbs": []}


@pytest.mark.asyncio
async def test_resolve_with_injected_pool_does_not_reconnect(mcp_env):
    """共享池注入: resolve复用传入池查users表, 不connect/close(区别于CLI短连接口径)."""
    from src.mcp_server.core import resolve_token_user_async

    server, mysql, tok = mcp_env
    assert await resolve_token_user_async(tok, mysql=mysql) == ("user_a", "default")
    assert mysql.connect_count == 0


@pytest.mark.asyncio
async def test_resolve_injected_pool_user_missing(mcp_env):
    from src.mcp_server.core import resolve_token_user_async

    server, mysql, tok = mcp_env
    mysql.row = None
    with pytest.raises(McpAuthError, match="用户不存在"):
        await resolve_token_user_async(tok, mysql=mysql)
