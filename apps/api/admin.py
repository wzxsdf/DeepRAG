"""v1.1 管理接口：用户/邀请码/审计。全部依赖数据库角色的管理员权限。"""

from __future__ import annotations

import secrets
import uuid
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from src.core.config import get_settings
from src.core.lifespan import get_mysql, get_oss, get_qdrant
from src.core.logging import request_id_var
from src.security.account_offboarding import cancel_user_jobs, delete_user_account
from src.security.accounts import (
    hash_invite_code,
    new_invite_code,
    normalize_email,
    valid_email,
    validate_password,
)
from src.security.auth import hash_password, require_admin
from src.security.ops_switches import KNOWN_SWITCHES, get_switch, list_switches, set_switch
from src.security.quotas import QuotaService
from src.storage.mysql import MySQLStore
from src.storage.repositories_v11 import (
    AccountAdminRepository,
    AuditLogRepository,
    InviteRepository,
)

router = APIRouter(prefix="/api/v1/admin", tags=["admin"])


async def _audit(mysql: MySQLStore, actor: str, action: str, *, target_type: str | None = None,
                 target_id: str | None = None, details: dict | None = None) -> None:
    await AuditLogRepository(mysql).record(
        actor, action, target_type=target_type, target_id=target_id,
        details=details, request_id=request_id_var.get() or None)


@router.get("/users")
async def list_users(limit: int = Query(100, ge=1, le=200), offset: int = Query(0, ge=0),
                     q: str = "", admin=Depends(require_admin),
                     mysql: MySQLStore = Depends(get_mysql)):
    rows = await AccountAdminRepository(mysql).list(limit=limit, offset=offset, query=q.strip()[:100])
    return [{**r, "is_active": bool(r.get("is_active")), "created_at": str(r.get("created_at"))}
            for r in rows]


class InviteCreate(BaseModel):
    email: str | None = None
    expires_in_hours: int = Field(default=24, ge=1, le=24 * 30)
    max_uses: int = Field(default=1, ge=1, le=100)


@router.post("/invites")
async def create_invite(req: InviteCreate, admin=Depends(require_admin),
                        mysql: MySQLStore = Depends(get_mysql)):
    email = normalize_email(req.email) if req.email else None
    if email is not None and not valid_email(email):
        raise HTTPException(400, "邮箱格式不合法")
    invite_id = str(uuid.uuid4())
    code = new_invite_code()
    await InviteRepository(mysql).create(
        invite_id, hash_invite_code(code), admin["user_id"], expires_in_hours=req.expires_in_hours,
        max_uses=req.max_uses, email=email)
    await _audit(mysql, admin["user_id"], "invite.create", target_type="invite", target_id=invite_id,
                 details={"email": email, "expires_in_hours": req.expires_in_hours,
                          "max_uses": req.max_uses})
    return {"invite_id": invite_id, "code": code, "email": email,
            "expires_in_hours": req.expires_in_hours, "max_uses": req.max_uses}


@router.get("/invites")
async def list_invites(limit: int = Query(100, ge=1, le=200), admin=Depends(require_admin),
                       mysql: MySQLStore = Depends(get_mysql)):
    rows = await InviteRepository(mysql).list(limit=limit)
    return [{**r, "expires_at": str(r.get("expires_at")), "created_at": str(r.get("created_at")),
             "revoked_at": str(r["revoked_at"]) if r.get("revoked_at") else None}
            for r in rows]


@router.delete("/invites/{invite_id}")
async def revoke_invite(invite_id: str, admin=Depends(require_admin),
                        mysql: MySQLStore = Depends(get_mysql)):
    ok = await InviteRepository(mysql).revoke(invite_id)
    if not ok:
        raise HTTPException(404, "邀请码不存在或已撤销")
    await _audit(mysql, admin["user_id"], "invite.revoke", target_type="invite", target_id=invite_id)
    return {"invite_id": invite_id, "status": "REVOKED"}


class PasswordReset(BaseModel):
    new_password: str | None = None


class UserUpdate(BaseModel):
    is_active: bool | None = None
    role: str | None = None


class QuotaUpdate(BaseModel):
    """省略字段=保持原值；显式 null=恢复系统默认；0=对应上限不启用。"""
    updates_per_minute: int | None = Field(default=None, ge=0)
    daily_queries: int | None = Field(default=None, ge=0)
    monthly_queries: int | None = Field(default=None, ge=0)
    monthly_tokens: int | None = Field(default=None, ge=0)
    monthly_cost_micros: int | None = Field(default=None, ge=0)
    max_storage_bytes: int | None = Field(default=None, ge=0)
    max_documents: int | None = Field(default=None, ge=0)
    max_kbs: int | None = Field(default=None, ge=0)
    max_pending_jobs: int | None = Field(default=None, ge=0)


@router.patch("/users/{user_id}")
async def update_user(user_id: str, req: UserUpdate, admin=Depends(require_admin),
                      mysql: MySQLStore = Depends(get_mysql)):
    repo = AccountAdminRepository(mysql)
    target = await repo.get(user_id)
    if not target:
        raise HTTPException(404, "用户不存在")
    if req.role is not None and req.role not in {"user", "admin"}:
        raise HTTPException(422, "角色只能是 user 或 admin")
    new_role = req.role if req.role is not None else target.get("role", "user")
    new_active = bool(req.is_active) if req.is_active is not None else bool(target.get("is_active"))
    if (target.get("role") == "admin" and (new_role != "admin" or not new_active)
            and await repo.count_active_admins() <= 1):
        raise HTTPException(409, "不能停用或降级最后一个活跃管理员")
    changed = []
    cancelled = None
    if req.is_active is not None and bool(req.is_active) != bool(target.get("is_active")):
        if not await repo.set_active(user_id, bool(req.is_active)):
            raise HTTPException(404, "用户不存在")
        changed.append("is_active")
        if not new_active:
            # 停用立即取消该用户待处理/运行中的入库任务并让 worker 心跳失效，
            # 阻止其任务继续发布；重新启用不会自动恢复被取消的任务。
            cancelled = await cancel_user_jobs(mysql, user_id)
    if req.role is not None and req.role != target.get("role"):
        if not await repo.set_role(user_id, req.role):
            raise HTTPException(404, "用户不存在")
        changed.append("role")
    if changed:
        details = {"changed": changed, "is_active": new_active, "role": new_role}
        if cancelled:
            details.update(cancelled)
        await _audit(mysql, admin["user_id"], "user.update", target_type="user", target_id=user_id,
                     details=details)
    out = {"user_id": user_id, "is_active": new_active, "role": new_role, "changed": changed}
    if cancelled is not None:
        out.update(cancelled)
    return out


@router.post("/users/{user_id}/reset-password")
async def reset_password(user_id: str, req: PasswordReset, admin=Depends(require_admin),
                         mysql: MySQLStore = Depends(get_mysql)):
    repo = AccountAdminRepository(mysql)
    target = await repo.get(user_id)
    if not target:
        raise HTTPException(404, "用户不存在")
    password = req.new_password or secrets.token_urlsafe(12)
    error = validate_password(password, get_settings().auth_min_password_length)
    if error:
        raise HTTPException(400, error)
    if not await repo.set_password_hash(user_id, hash_password(password)):
        raise HTTPException(404, "用户不存在")
    await _audit(mysql, admin["user_id"], "user.reset_password", target_type="user", target_id=user_id)
    result = {"user_id": user_id, "password_reset": True, "sessions_revoked": True}
    if req.new_password is None:
        result["temporary_password"] = password
    return result


@router.delete("/users/{user_id}")
async def delete_user(user_id: str, admin=Depends(require_admin),
                      mysql: MySQLStore = Depends(get_mysql),
                      oss=Depends(get_oss), qdrant=Depends(get_qdrant)):
    """注销用户及其数据（私有 KB/文档/向量/对象、会话、上传票据、配额覆盖）。

    先撤销会话并把账号置为停用，再逐文档清理 Qdrant/对象存储与 MySQL 子表，最后单事务
    删除业务行与 users 行。审计日志与 usage_ledger 记账行按合规/成本目的保留（不含正文或
    密码）。不能删除自己，也不能删除最后一个活跃管理员。
    """
    repo = AccountAdminRepository(mysql)
    target = await repo.get(user_id)
    if not target:
        raise HTTPException(404, "用户不存在")
    if user_id == admin["user_id"]:
        raise HTTPException(409, "不能删除当前登录的管理员自己，请由另一名管理员操作")
    if (target.get("role") == "admin" and bool(target.get("is_active"))
            and await repo.count_active_admins() <= 1):
        raise HTTPException(409, "不能删除最后一个活跃管理员")
    result = await delete_user_account(
        mysql, oss, qdrant, user_id=user_id, tenant_id=target.get("tenant_id") or "default")
    if not result.get("deleted"):
        raise HTTPException(404, "用户不存在")
    await _audit(mysql, admin["user_id"], "user.delete", target_type="user", target_id=user_id,
                 details={"email": target.get("email"), "counts": result.get("counts"),
                          "documents_purged": result.get("documents_purged")})
    return {"user_id": user_id, "status": "DELETED", "deleted": True,
            "documents_purged": result.get("documents_purged"),
            "counts": result.get("counts")}


@router.get("/users/{user_id}/quota")
async def get_user_quota(user_id: str, admin=Depends(require_admin),
                         mysql: MySQLStore = Depends(get_mysql)):
    if not await AccountAdminRepository(mysql).get(user_id):
        raise HTTPException(404, "用户不存在")
    return {"user_id": user_id, **(await QuotaService(mysql).snapshot(user_id))}


@router.put("/users/{user_id}/quota")
async def put_user_quota(user_id: str, req: QuotaUpdate, admin=Depends(require_admin),
                         mysql: MySQLStore = Depends(get_mysql)):
    if not await AccountAdminRepository(mysql).get(user_id):
        raise HTTPException(404, "用户不存在")
    changes = req.model_dump(exclude_unset=True)
    try:
        stored = await QuotaService(mysql).set_overrides(user_id, changes, admin["user_id"])
    except ValueError as e:
        raise HTTPException(422, str(e)) from None
    await _audit(mysql, admin["user_id"], "quota.update", target_type="user", target_id=user_id,
                 details={"changed": list(changes), "overrides": stored})
    return {"user_id": user_id, "overrides": stored, **(await QuotaService(mysql).snapshot(user_id))}


@router.post("/users/{user_id}/quota/reset")
async def reset_user_quota_counters(user_id: str, admin=Depends(require_admin),
                                    mysql: MySQLStore = Depends(get_mysql)):
    """重置该用户的配额计数（速率/日/月请求、token、费用），不动全局计数与用量账本."""
    if not await AccountAdminRepository(mysql).get(user_id):
        raise HTTPException(404, "用户不存在")
    svc = QuotaService(mysql)
    removed = await svc.reset_user_counters(user_id)
    await _audit(mysql, admin["user_id"], "quota.reset_counters", target_type="user", target_id=user_id,
                 details={"counters_removed": removed})
    return {"user_id": user_id, "counters_reset": removed, **(await svc.snapshot(user_id))}


@router.get("/usage")
async def recent_usage(limit: int = Query(100, ge=1, le=500), user_id: str | None = None,
                       admin=Depends(require_admin), mysql: MySQLStore = Depends(get_mysql)):
    """最近用量账本明细（可按用户过滤）：用途/模型/输入输出 token/估算费用/是否估算."""
    items = await QuotaService(mysql).recent_usage(user_id, limit)
    return {"items": items, "count": len(items)}


@router.get("/audit")
async def list_audit(limit: int = Query(100, ge=1, le=500), admin=Depends(require_admin),
                     mysql: MySQLStore = Depends(get_mysql)):
    rows = await AuditLogRepository(mysql).list_recent(limit)
    return [{**r, "created_at": str(r.get("created_at"))} for r in rows]


@router.get("/observability")
async def observability(admin=Depends(require_admin), mysql: MySQLStore = Depends(get_mysql)):
    """运维快照（队列/失败/磁盘/费用/备份）；不暴露任何密钥. 供人工巡检与外部监控采集."""
    from src.ops.metrics import collect_metrics, evaluate_alerts
    from src.ops.telemetry import snapshot as runtime_telemetry

    metrics = await collect_metrics(mysql)
    return {"metrics": metrics, "alerts": evaluate_alerts(metrics), "runtime": runtime_telemetry()}


class SwitchUpdate(BaseModel):
    enabled: bool
    reason: str | None = Field(default=None, max_length=200)


@router.get("/ops-switches")
async def ops_switches(admin=Depends(require_admin), mysql: MySQLStore = Depends(get_mysql)):
    return {"switches": await list_switches(mysql)}


@router.put("/ops-switches/{name}")
async def update_ops_switch(name: str, req: SwitchUpdate, admin=Depends(require_admin),
                            mysql: MySQLStore = Depends(get_mysql)):
    """即时切换运维开关（当前支持 model_calls：停用全部付费模型调用）。写审计."""
    if name not in KNOWN_SWITCHES:
        raise HTTPException(404, "未知开关")
    before = await get_switch(mysql, name)
    after = await set_switch(mysql, name, req.enabled, admin["user_id"], req.reason)
    await _audit(mysql, admin["user_id"], "ops_switch.update", target_type="ops_switch", target_id=name,
                 details={"enabled": after["enabled"], "previous": before["enabled"],
                          "reason": after.get("reason")})
    return after


@router.get("/whoami")
async def admin_whoami(admin=Depends(require_admin)):
    """管理员页面/运维脚本的轻量权限探针。"""
    return {"user_id": admin["user_id"], "role": "admin", "now": datetime.utcnow().isoformat() + "Z"}
