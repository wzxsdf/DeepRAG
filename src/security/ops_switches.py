"""v1.1 runtime ops switches (emergency model-call stop) stored in MySQL.

The switch is read on every query admission and every worker poll so an admin can
stop paid model calls without restarting anything.  Absence of a row means "off"
(service enabled), which also keeps older databases/tests without the table row
working.
"""

from __future__ import annotations

from typing import Any

MODEL_CALLS = "model_calls"
KNOWN_SWITCHES = (MODEL_CALLS,)


class ModelCallsDisabledError(Exception):
    """Raised before any paid model call while the emergency switch is on."""

    def __init__(self, reason: str | None = None):
        self.reason = reason or ""
        super().__init__("模型调用已被运维紧急停用" + (f": {self.reason}" if self.reason else ""))


def _row_to_dict(row: dict | None, name: str) -> dict:
    if not row:
        return {"name": name, "enabled": False, "reason": None, "updated_by": None, "updated_at": None}
    out = dict(row)
    out["enabled"] = bool(out.get("enabled"))
    if out.get("updated_at") is not None:
        out["updated_at"] = str(out["updated_at"])
    return out


async def get_switch(mysql: Any, name: str = MODEL_CALLS) -> dict:
    row = await mysql.fetchrow(
        "SELECT name, enabled, reason, updated_by, updated_at FROM ops_switches WHERE name=%s", name)
    return _row_to_dict(row, name)


async def list_switches(mysql: Any) -> list[dict]:
    rows = await mysql.fetch(
        "SELECT name, enabled, reason, updated_by, updated_at FROM ops_switches ORDER BY name")
    by_name = {r["name"]: _row_to_dict(r, r["name"]) for r in rows}
    for known in KNOWN_SWITCHES:
        by_name.setdefault(known, _row_to_dict(None, known))
    return [by_name[k] for k in sorted(by_name)]


async def set_switch(mysql: Any, name: str, enabled: bool, actor: str,
                     reason: str | None = None) -> dict:
    await mysql.execute(
        "INSERT INTO ops_switches (name, enabled, reason, updated_by) VALUES (%s,%s,%s,%s) "
        "ON DUPLICATE KEY UPDATE enabled=VALUES(enabled), reason=VALUES(reason), "
        "updated_by=VALUES(updated_by)",
        name, 1 if enabled else 0, (reason or "").strip()[:255] or None, actor)
    return await get_switch(mysql, name)


async def ensure_model_calls_enabled(mysql: Any) -> None:
    """Raise ModelCallsDisabledError when the emergency switch is on."""
    row = await mysql.fetchrow(
        "SELECT enabled, reason FROM ops_switches WHERE name=%s", MODEL_CALLS)
    if row and row.get("enabled"):
        raise ModelCallsDisabledError(row.get("reason"))


async def model_calls_disabled(mysql: Any) -> bool:
    try:
        await ensure_model_calls_enabled(mysql)
        return False
    except ModelCallsDisabledError:
        return True
