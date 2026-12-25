# ponytail: JWT auth - passlib bcrypt密码 + jose签发/校验token + get_current_user依赖

import hashlib
import os
import uuid
from datetime import datetime, timedelta, timezone

from fastapi import Depends, HTTPException, status
from fastapi.security import OAuth2PasswordBearer
from jose import JWTError, jwt
from passlib.context import CryptContext

_pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")
_DEV_FALLBACK_SECRET = "deeprag-dev-secret-change-in-prod"  # 仅脚本/单测兜底; API启动时lifespan强制JWT_SECRET非空
ALGORITHM = "HS256"
TOKEN_EXPIRE_HOURS = 24
MCP_TOKEN_TYPE = "mcp"  # 长效接入令牌的typ声明: 仅MCP server认, REST一律拒收(最小权限)


def _jwt_secret() -> str:
    """惰性读取(20261206修配置双轨): 原import时快照os.getenv, 跨进程使用(JWT签发与MCP server子进程
    验签)时env不在的进程会静默回落公开默认密钥→验签必败。现env优先, 缺则走Settings(.env)。"""
    env = os.getenv("JWT_SECRET", "")
    if env:
        return env
    from src.core.config import get_settings
    return get_settings().jwt_secret or _DEV_FALLBACK_SECRET

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/api/v1/auth/login", auto_error=False)


def hash_password(p: str) -> str:
    return _pwd_context.hash(p)


def verify_password(plain: str, hashed: str) -> bool:
    if not hashed:
        return False
    return _pwd_context.verify(plain, hashed)


def create_access_token(user_id: str, token_version: int = 0) -> str:
    """签发登录 JWT；ver 与 users.token_version 比对，管理员禁用/重置密码后即撤销。"""
    now = datetime.now(timezone.utc)
    return jwt.encode({"sub": user_id, "ver": int(token_version or 0), "iat": now,
                       "exp": now + timedelta(hours=TOKEN_EXPIRE_HOURS)},
                      _jwt_secret(), algorithm=ALGORITHM)


def decode_claims(token: str) -> dict | None:
    """整包claims校验(签名+过期); 无效→None. 需要typ等声明时用这个, 别再手写jwt.decode."""
    try:
        return jwt.decode(token, _jwt_secret(), algorithms=[ALGORITHM])
    except JWTError:
        return None


def decode_token(token: str) -> str | None:
    claims = decode_claims(token)
    return claims.get("sub") if claims else None


def hash_mcp_token(token: str) -> str:
    """接入令牌指纹(sha256). 库里只存指纹不存令牌本身; JWT自带签名, 无需慢哈希(不可离线爆破)."""
    return hashlib.sha256(token.encode()).hexdigest()


def create_mcp_token(user_id: str, days: int) -> str:
    """MCP接入令牌(20261206): 登录JWT只活24h, 照原方式配MCP第二天必auth_error → 单独签发长效令牌.
    typ=mcp声明让REST API拒收; 吊销靠users.mcp_token_hash比对(重新生成即覆盖)."""
    now = datetime.now(timezone.utc)
    return jwt.encode({"sub": user_id, "typ": MCP_TOKEN_TYPE, "jti": uuid.uuid4().hex,
                       "iat": now, "exp": now + timedelta(days=days)}, _jwt_secret(), algorithm=ALGORITHM)


async def get_current_user(token: str = Depends(oauth2_scheme)) -> dict:
    """解token→查users表→返 {user_id, tenant_id, email}. 业务接口用Depends保护.
    P3: 优先复用lifespan共享池(/query强制鉴权后每请求都查users, 独立建池connect/close开销不可接受);
    无共享池场景(脚本/单测)兜底独立短连接."""
    if not token:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "未认证", headers={"WWW-Authenticate": "Bearer"})
    claims = decode_claims(token)
    if not claims or not claims.get("sub"):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "token无效或已过期")
    if claims.get("typ") == MCP_TOKEN_TYPE:
        # ponytail: 接入令牌最小权限 — 只供MCP server检索, 不能打REST API(泄露面收敛, 且无改密/删库等写路径)
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "接入令牌仅限MCP使用, 不能调用REST API",
                            headers={"WWW-Authenticate": "Bearer"})
    user_id = claims["sub"]

    sql = "SELECT id, tenant_id, email, name, role, is_active, token_version FROM users WHERE id = %s"
    shared = None
    try:  # lazy import(避免模块级依赖lifespan的装配顺序)
        from src.core.lifespan import get_mysql
        shared = get_mysql()
    except Exception:
        shared = None
    if shared is not None and getattr(shared, "pool", None) is not None:
        row = await shared.fetchrow(sql, user_id)
    else:
        from src.storage.mysql import MySQLStore
        mysql = MySQLStore(host=os.getenv("MYSQL_HOST", ""), port=int(os.getenv("MYSQL_PORT", "3306")),
                           db=os.getenv("MYSQL_DATABASE", os.getenv("MYSQL_DB", "deeprag")),
                           user=os.getenv("MYSQL_USER", ""), password=os.getenv("MYSQL_PASSWORD", ""))
        await mysql.connect()
        try:
            row = await mysql.fetchrow(sql, user_id)
        finally:
            await mysql.close()
    if not row:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "用户不存在")
    if not row.get("is_active", 1):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "账号已停用")
    if int(claims.get("ver", 0)) != int(row.get("token_version") or 0):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "会话已失效，请重新登录")
    return {"user_id": row["id"], "tenant_id": row["tenant_id"] or "default",
            "email": row["email"], "name": row.get("name", ""),
            "role": row.get("role") or "user"}


async def require_admin(user: dict = Depends(get_current_user)) -> dict:
    """管理员依赖：角色每次从数据库读取，修改/停用立即生效。"""
    if user.get("role") != "admin":
        raise HTTPException(status.HTTP_403_FORBIDDEN, "需要管理员权限")
    return user
