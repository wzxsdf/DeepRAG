"""v1.1 identity/audit/quota repositories.

Kept separate from the v1.0 repositories module so upgrades remain easy to review.
All account lookups used for authentication are explicit about active state/role.
"""

from __future__ import annotations

import json
from typing import Any


class AccountAdminRepository:
    """Admin-only user operations. Authentication remains in UserRepository."""

    def __init__(self, mysql: Any):
        self._m = mysql

    async def get(self, user_id: str) -> dict | None:
        row = await self._m.fetchrow(
            "SELECT id, tenant_id, email, name, role, is_active, token_version, created_at "
            "FROM users WHERE id=%s", user_id)
        return dict(row) if row else None

    async def list(self, limit: int = 100, offset: int = 0, query: str = "") -> list[dict]:
        limit, offset = max(1, min(int(limit), 200)), max(0, int(offset))
        base = ("SELECT id, tenant_id, email, name, role, is_active, token_version, created_at "
                "FROM users")
        if query:
            pat = f"%{query}%"
            rows = await self._m.fetch(
                base + " WHERE email LIKE %s OR name LIKE %s ORDER BY created_at DESC LIMIT %s OFFSET %s",
                pat, pat, limit, offset)
        else:
            rows = await self._m.fetch(base + " ORDER BY created_at DESC LIMIT %s OFFSET %s", limit, offset)
        return [dict(r) for r in rows]

    async def set_active(self, user_id: str, active: bool) -> bool:
        """Always bump token_version so old JWTs never revive after re-enable."""
        changed = await self._m.execute(
            "UPDATE users SET is_active=%s, token_version=token_version+1, "
            "mcp_token_hash=NULL, mcp_token_expires_at=NULL WHERE id=%s",
            1 if active else 0, user_id)
        return bool(changed)

    async def set_password_hash(self, user_id: str, password_hash: str) -> bool:
        changed = await self._m.execute(
            "UPDATE users SET password_hash=%s, token_version=token_version+1, "
            "mcp_token_hash=NULL, mcp_token_expires_at=NULL WHERE id=%s",
            password_hash, user_id)
        return bool(changed)

    async def set_role(self, user_id: str, role: str) -> bool:
        changed = await self._m.execute(
            "UPDATE users SET role=%s, token_version=token_version+1 WHERE id=%s", role, user_id)
        return bool(changed)

    async def count_active_admins(self) -> int:
        row = await self._m.fetchrow(
            "SELECT COUNT(*) AS c FROM users WHERE role='admin' AND is_active=1")
        return int((row or {}).get("c", 0))


class InviteRepository:
    def __init__(self, mysql: Any):
        self._m = mysql

    async def create(self, invite_id: str, code_hash: str, created_by: str,
                     expires_in_hours: int = 24, max_uses: int = 1,
                     email: str | None = None) -> None:
        await self._m.execute(
            "INSERT INTO invite_codes (id, code_hash, email, role, expires_at, max_uses, created_by) "
            "VALUES (%s,%s,%s,'user',DATE_ADD(NOW(), INTERVAL %s HOUR),%s,%s)",
            invite_id, code_hash, email, max(1, int(expires_in_hours)), max(1, int(max_uses)), created_by)

    async def list(self, limit: int = 100) -> list[dict]:
        rows = await self._m.fetch(
            "SELECT id, email, role, expires_at, max_uses, used_count, revoked_at, created_by, created_at "
            "FROM invite_codes ORDER BY created_at DESC LIMIT %s", max(1, min(int(limit), 200)))
        return [dict(r) for r in rows]

    async def revoke(self, invite_id: str) -> bool:
        changed = await self._m.execute(
            "UPDATE invite_codes SET revoked_at=NOW() WHERE id=%s AND revoked_at IS NULL", invite_id)
        return bool(changed)

    async def redeem_and_create(self, code_hash: str, *, user_id: str, tenant_id: str, email: str,
                                name: str, password_hash: str) -> str:
        """Bind invite use + account creation in one transaction.

        Returns: ok | email_exists | invalid_invite. The code row is locked FOR UPDATE so
        concurrent redemptions cannot exceed max_uses.
        """
        async with self._m.dedicated_conn() as conn:
            await conn.begin()
            try:
                if await conn.fetchrow("SELECT id FROM users WHERE email=%s", email):
                    await conn.rollback()
                    return "email_exists"
                row = await conn.fetchrow(
                    "SELECT id, email, role, expires_at, max_uses, used_count, revoked_at, NOW() AS db_now "
                    "FROM invite_codes WHERE code_hash=%s FOR UPDATE", code_hash)
                valid = bool(
                    row and row.get("revoked_at") is None
                    and row["expires_at"] > row["db_now"]
                    and int(row["used_count"]) < int(row["max_uses"])
                    and (not row.get("email") or str(row["email"]).lower() == email.lower())
                )
                if not valid:
                    await conn.rollback()
                    return "invalid_invite"
                await conn.execute(
                    "INSERT INTO users (id, tenant_id, email, name, password_hash, role) "
                    "VALUES (%s,%s,%s,%s,%s,'user')",
                    user_id, tenant_id, email, name, password_hash)
                await conn.execute(
                    "UPDATE invite_codes SET used_count=used_count+1 WHERE id=%s", row["id"])
                await conn.commit()
                return "ok"
            except Exception:
                await conn.rollback()
                raise


class AuditLogRepository:
    def __init__(self, mysql: Any):
        self._m = mysql

    async def record(self, actor_user_id: str, action: str, *, target_type: str | None = None,
                     target_id: str | None = None, details: dict | None = None,
                     request_id: str | None = None) -> None:
        await self._m.execute(
            "INSERT INTO audit_logs (actor_user_id, action, target_type, target_id, details, request_id) "
            "VALUES (%s,%s,%s,%s,%s,%s)",
            actor_user_id, action, target_type, target_id,
            json.dumps(details or {}, ensure_ascii=False), request_id)

    async def list_recent(self, limit: int = 100) -> list[dict]:
        rows = await self._m.fetch(
            "SELECT id, actor_user_id, action, target_type, target_id, details, request_id, created_at "
            "FROM audit_logs ORDER BY id DESC LIMIT %s", max(1, min(int(limit), 500)))
        out = []
        for r in rows:
            item = dict(r)
            if isinstance(item.get("details"), str):
                try:
                    item["details"] = json.loads(item["details"])
                except ValueError:
                    pass
            out.append(item)
        return out
