# ponytail: 注册/登录路由 — 经UserRepository; DDL(name/password_hash列)收敛到lifespan ensure_schema
import uuid
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from src.core.config import get_settings
from src.core.lifespan import get_mysql
from src.security.accounts import hash_invite_code, normalize_email, valid_email, validate_password
from src.security.auth import (
    create_access_token,
    create_mcp_token,
    get_current_user,
    hash_mcp_token,
    hash_password,
    verify_password,
)
from src.storage.mysql import MySQLStore
from src.storage.repositories import UserRepository
from src.storage.repositories_v11 import InviteRepository

from .ratelimit import enforce_login_rate, enforce_register_rate, record_login_failure, reset_login

router = APIRouter(prefix="/api/v1/auth", tags=["auth"])


class RegisterRequest(BaseModel):
    email: str
    password: str
    name: str = ""
    invite_code: str | None = None


class LoginRequest(BaseModel):
    email: str
    password: str


class ChangePasswordRequest(BaseModel):
    current_password: str
    new_password: str


class AuthResponse(BaseModel):
    token: str
    user: dict


class McpTokenResponse(BaseModel):
    token: str
    expires_at: str  # ISO8601 UTC


class McpTokenStatus(BaseModel):
    active: bool
    expires_at: str | None
    expire_days: int


def _iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@router.post("/register", response_model=AuthResponse)
async def register(req: RegisterRequest, request: Request, mysql: MySQLStore = Depends(get_mysql)):
    enforce_register_rate(request)  # ponytail: 同IP注册限流(429), 防批量注册
    s = get_settings()
    email = normalize_email(req.email)
    if not valid_email(email):
        raise HTTPException(400, "邮箱格式不合法")
    password_error = validate_password(req.password, s.auth_min_password_length)
    if password_error:
        raise HTTPException(400, password_error)
    mode = (s.registration_mode or "open").lower()
    if mode == "closed":
        raise HTTPException(403, "当前不开放自助注册")
    name = req.name.strip()[:100]
    repo = UserRepository(mysql)
    if await repo.find_by_email(email):
        raise HTTPException(400, "邮箱已注册")
    user_id = str(uuid.uuid4())
    # ponytail: 注册固定default租户(20261204) — 实际隔离靠KB owner_id; 真租户分配列入后续企业化路线
    if mode == "invite":
        if not req.invite_code:
            raise HTTPException(400, "当前仅邀请注册，请提供邀请码")
        result = await InviteRepository(mysql).redeem_and_create(
            hash_invite_code(req.invite_code), user_id=user_id, tenant_id="default",
            email=email, name=name, password_hash=hash_password(req.password))
        if result == "email_exists":
            raise HTTPException(400, "邮箱已注册")
        if result != "ok":
            raise HTTPException(400, "邀请码无效、已过期或已用完")
    else:
        await repo.create(user_id, "default", email, name, hash_password(req.password))
    return AuthResponse(token=create_access_token(user_id),
                        user={"id": user_id, "email": email, "name": name,
                              "tenant_id": "default", "role": "user"})


@router.post("/login", response_model=AuthResponse)
async def login(req: LoginRequest, request: Request, mysql: MySQLStore = Depends(get_mysql)):
    # ponytail: 登录限流(20261204) — (邮箱,IP)滑动窗口, 只数失败; 超限429先于密码校验
    email = normalize_email(req.email)
    rate_key = enforce_login_rate(request, email)
    repo = UserRepository(mysql)
    u = await repo.find_by_email(email)
    if not u or not u.is_active or not verify_password(req.password, u.password_hash or ""):
        record_login_failure(rate_key)
        raise HTTPException(401, "邮箱或密码错误")
    reset_login(rate_key)
    return AuthResponse(token=create_access_token(u.id, u.token_version),
                        user={"id": u.id, "email": u.email, "name": u.name or "",
                              "tenant_id": u.tenant_id or "default", "role": u.role})


@router.get("/me")
async def me(user: dict = Depends(get_current_user)):
    """前端校验token: 返回当前用户信息."""
    return user


@router.post("/change-password")
async def change_password(req: ChangePasswordRequest, user: dict = Depends(get_current_user),
                          mysql: MySQLStore = Depends(get_mysql)):
    """修改本人密码；成功后撤销该用户所有旧登录会话与 MCP 令牌，需要重新登录."""
    from src.security.accounts import validate_password
    from src.storage.repositories_v11 import AccountAdminRepository

    repo = UserRepository(mysql)
    current = await repo.find_by_email(normalize_email(user["email"]))
    if not current or not verify_password(req.current_password, current.password_hash or ""):
        raise HTTPException(400, "当前密码不正确")
    s = get_settings()
    problem = validate_password(req.new_password, s.auth_min_password_length)
    if problem:
        raise HTTPException(400, problem)
    if req.current_password == req.new_password:
        raise HTTPException(400, "新密码不能与当前密码相同")
    await AccountAdminRepository(mysql).set_password_hash(current.id, hash_password(req.new_password))
    return {"password_changed": True, "sessions_revoked": True}


@router.post("/mcp-token", response_model=McpTokenResponse)
async def issue_mcp_token(user: dict = Depends(get_current_user), mysql: MySQLStore = Depends(get_mysql)):
    """签发/轮换MCP接入令牌(20261206, 长效默认90天): 给Claude Code/Cursor的DEEPRAG_MCP_TOKEN用.
    单活 — 重新生成会使旧令牌立即失效; 令牌只此一次返回(库里只存指纹), 丢了就重新生成."""
    days = get_settings().mcp_token_expire_days
    expires = datetime.now(timezone.utc) + timedelta(days=max(1, days))
    token = create_mcp_token(user["user_id"], days)
    await UserRepository(mysql).set_mcp_token(user["user_id"], hash_mcp_token(token),
                                              expires.replace(tzinfo=None))
    return McpTokenResponse(token=token, expires_at=_iso_utc(expires))


@router.get("/mcp-token", response_model=McpTokenStatus)
async def mcp_token_status(user: dict = Depends(get_current_user),
                           mysql: MySQLStore = Depends(get_mysql)):
    """是否已有有效接入令牌(不返回令牌本身). 前端面板据此显示状态/到期时间."""
    days = get_settings().mcp_token_expire_days
    reg = await UserRepository(mysql).get_mcp_token(user["user_id"]) or {}
    exp = reg.get("mcp_token_expires_at")
    if exp is not None and exp.tzinfo is None:  # DATETIME读回为naive, 入库口径即UTC
        exp = exp.replace(tzinfo=timezone.utc)
    active = bool(reg.get("mcp_token_hash")) and exp is not None and exp > datetime.now(timezone.utc)
    return McpTokenStatus(active=active, expires_at=_iso_utc(exp) if exp else None, expire_days=days)
