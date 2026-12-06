"""长效MCP接入令牌(20261206) — 签发 / 指纹 / 最小权限(REST拒收) / 路由只存指纹 / 状态.

背景(v0.3.0 e2e暴露): MCP复用登录JWT, 而登录JWT只活24h → 照文档配置第二天必auth_error。
接入令牌: 长效(默认90天, MCP_TOKEN_EXPIRE_DAYS可配), 单活(重新生成即覆盖 = 旧令牌立即失效),
库里只存sha256指纹; typ=mcp声明让REST API一律拒收(泄露面收敛到"只读检索")。
MCP server侧的验签比对用例在 test_mcp_access.py(与配置定位同文件)。
不依赖mcp SDK(CI依赖闭包不变)。
"""

import hashlib
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import HTTPException


def test_mcp_token_roundtrip_claims(monkeypatch):
    monkeypatch.setenv("JWT_SECRET", "s3cret")
    from src.security.auth import MCP_TOKEN_TYPE, create_mcp_token, decode_claims
    claims = decode_claims(create_mcp_token("user_a", 30))
    assert (claims["sub"], claims["typ"]) == ("user_a", MCP_TOKEN_TYPE)
    days = (datetime.fromtimestamp(claims["exp"], timezone.utc)
            - datetime.fromtimestamp(claims["iat"], timezone.utc)).total_seconds() / 86400
    assert abs(days - 30) < 0.01


def test_hash_mcp_token_is_sha256():
    from src.security.auth import hash_mcp_token
    assert hash_mcp_token("abc") == hashlib.sha256(b"abc").hexdigest()


@pytest.mark.asyncio
async def test_rest_api_rejects_mcp_token(monkeypatch):
    """最小权限: 接入令牌只供MCP server, 不能打REST API(不查库即拒)."""
    monkeypatch.setenv("JWT_SECRET", "s3cret")
    from src.security.auth import create_mcp_token, get_current_user
    with pytest.raises(HTTPException) as ei:
        await get_current_user(token=create_mcp_token("user_a", 30))
    assert ei.value.status_code == 401 and "MCP" in ei.value.detail


@pytest.mark.asyncio
async def test_rest_api_still_accepts_login_token_decode(monkeypatch):
    monkeypatch.setenv("JWT_SECRET", "s3cret")
    from src.security.auth import create_access_token, decode_token
    assert decode_token(create_access_token("user_a")) == "user_a"


class _FakeMySQL:
    def __init__(self, row=None):
        self.row = row
        self.calls = []

    async def connect(self):
        return None

    async def close(self):
        return None

    async def fetchrow(self, sql, *args):
        self.calls.append(sql)
        return self.row

    async def execute(self, sql, *args):
        self.calls.append((sql, args))
        return 1


@pytest.mark.asyncio
async def test_issue_mcp_token_stores_only_hash(monkeypatch):
    monkeypatch.setenv("JWT_SECRET", "s3cret")
    from apps.api.auth import issue_mcp_token
    m = _FakeMySQL()
    res = await issue_mcp_token(user={"user_id": "user_a"}, mysql=m)
    (sql, args), = m.calls
    assert "UPDATE users SET mcp_token_hash=%s" in sql and "WHERE id=%s" in sql
    assert args[0] == hashlib.sha256(res.token.encode()).hexdigest()
    assert res.token not in str(args) + sql, "库里绝不落令牌原文(只存指纹)"
    assert args[2] == "user_a" and res.expires_at.endswith("Z")


@pytest.mark.asyncio
async def test_mcp_token_status_active_and_expired(monkeypatch):
    from apps.api.auth import mcp_token_status
    res = await mcp_token_status(user={"user_id": "user_a"}, mysql=_FakeMySQL(row=None))
    assert res.active is False and res.expires_at is None and res.expire_days > 0
    future = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(days=3)
    res = await mcp_token_status(user={"user_id": "user_a"},
                                 mysql=_FakeMySQL(row={"mcp_token_hash": "f" * 64,
                                                       "mcp_token_expires_at": future}))
    assert res.active is True and res.expires_at is not None
    past = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=1)
    res = await mcp_token_status(user={"user_id": "user_a"},
                                 mysql=_FakeMySQL(row={"mcp_token_hash": "f" * 64,
                                                       "mcp_token_expires_at": past}))
    assert res.active is False, "过期令牌不算有效"
