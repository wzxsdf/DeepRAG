"""v1.1 持久配额/预算：MySQL 原子预扣，查询结束后按实际 usage 结算.

仅在 APP_ENV=production 的查询路径启用（本地开发继续走 v1.0 的轻量进程内限流，保持
离线测试与本地体验）。所有并发扣减在同一事务内对全局/用户计数行加锁；请求异常时保留
预扣，宁可少放行也不因崩溃而超支。
"""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from src.security.usage import UsageEvent


class QuotaExceededError(Exception):
    def __init__(self, code: str, message: str, retry_after: int = 60):
        super().__init__(message)
        self.code = code
        self.message = message
        self.retry_after = max(1, int(retry_after))


@dataclass
class QueryReservation:
    reservation_id: str
    user_id: str
    request_id: str
    token_key: str | None
    user_cost_key: str | None
    global_cost_key: str | None
    reserved_tokens: int
    reserved_cost: int
    settled: bool = False
    global_day_cost_key: str | None = None
    lease_id: str | None = None


_OVERRIDE_COLS = (
    "updates_per_minute", "daily_queries", "monthly_queries", "monthly_tokens",
    "monthly_cost_micros", "max_storage_bytes", "max_documents", "max_kbs", "max_pending_jobs",
)


def _nz(value: Any) -> int:
    return int(value or 0)


class QuotaService:
    def __init__(self, mysql: Any):
        self._m = mysql

    async def get_overrides(self, user_id: str) -> dict:
        row = await self._m.fetchrow(
            "SELECT " + ", ".join(_OVERRIDE_COLS) + " FROM user_quota_overrides WHERE user_id=%s", user_id)
        return dict(row) if row else {}

    async def set_overrides(self, user_id: str, values: dict, updated_by: str) -> dict:
        """Merge provided keys (None resets to system default); returns all stored overrides."""
        existing = {k: None for k in _OVERRIDE_COLS}
        existing.update(await self.get_overrides(user_id))
        for k in _OVERRIDE_COLS:
            if k in values:
                v = values[k]
                if v is not None:
                    v = int(v)
                    if v < 0 or v > 10**15:
                        raise ValueError(f"{k} 必须是非负整数或 null")
                existing[k] = v
        cols = ["user_id", *_OVERRIDE_COLS, "updated_by"]
        placeholders = ",".join(["%s"] * len(cols))
        updates = ",".join(f"{k}=VALUES({k})" for k in (*_OVERRIDE_COLS, "updated_by"))
        await self._m.execute(
            f"INSERT INTO user_quota_overrides ({','.join(cols)}) VALUES ({placeholders}) "
            f"ON DUPLICATE KEY UPDATE {updates}",
            user_id, *(existing[k] for k in _OVERRIDE_COLS), updated_by)
        return existing

    async def _limits(self, conn: Any, user_id: str, s: Any) -> dict:
        row = await conn.fetchrow(
            "SELECT " + ", ".join(_OVERRIDE_COLS) + " FROM user_quota_overrides WHERE user_id=%s",
            user_id) or {}
        def pick(name: str, default: int) -> int:
            v = row.get(name)
            return _nz(default) if v is None else _nz(v)
        return {
            "updates_per_minute": pick("updates_per_minute", s.query_rate_per_minute),
            "daily_queries": pick("daily_queries", s.query_daily_budget),
            "monthly_queries": pick("monthly_queries", s.query_monthly_budget),
            "monthly_tokens": pick("monthly_tokens", s.query_monthly_tokens_budget),
            "monthly_cost": pick("monthly_cost_micros", s.query_monthly_cost_budget_micros),
        }

    @staticmethod
    async def _lock_counter(conn: Any, key: str) -> int:
        # UPSERT takes an exclusive row lock directly. The earlier INSERT IGNORE + SELECT FOR
        # UPDATE pattern could deadlock under 6-way first admission: every duplicate insert
        # took a shared lock on the same existing row and then all tried to upgrade to X.
        await conn.execute(
            "INSERT INTO quota_counters (counter_key, used_value) VALUES (%s, 0) "
            "ON DUPLICATE KEY UPDATE used_value=used_value", key)
        row = await conn.fetchrow(
            "SELECT used_value FROM quota_counters WHERE counter_key=%s FOR UPDATE", key)
        return int((row or {}).get("used_value", 0))

    @staticmethod
    async def _add_counter(conn: Any, key: str, delta: int) -> None:
        await conn.execute(
            "UPDATE quota_counters SET used_value=GREATEST(0, used_value+%s) WHERE counter_key=%s",
            int(delta), key)

    async def begin_query(self, user_id: str, request_id: str) -> QueryReservation:
        """Retry InnoDB deadlocks from concurrent first-time counter creation.

        Lock order is fixed, but INSERT IGNORE of a brand-new secondary index entry can still
        deadlock with another inserter; retry re-reads committed counters so limits stay exact.
        """
        for attempt in range(4):
            try:
                return await self._begin_once(user_id, request_id)
            except QuotaExceededError:
                raise
            except Exception as e:
                code = e.args[0] if getattr(e, "args", None) else None
                if code in (1205, 1213) and attempt < 3:
                    await asyncio.sleep(0.02 * (attempt + 1))
                    continue
                raise
        raise RuntimeError("unreachable")

    async def _begin_once(self, user_id: str, request_id: str) -> QueryReservation:
        from src.core.config import get_settings

        s = get_settings()
        now = datetime.now(timezone.utc)
        day, month, minute = now.strftime("%Y%m%d"), now.strftime("%Y%m"), now.strftime("%Y%m%d%H%M")
        keys = {
            "rate": f"rate:u:{user_id}:{minute}",
            "day": f"dq:u:{user_id}:{day}",
            "month": f"mq:u:{user_id}:{month}",
            "tokens": f"mt:u:{user_id}:{month}",
            "cost": f"mc:u:{user_id}:{month}",
            "global": f"mc:global:{month}",
            "global_day": f"mc:global:day:{day}",
        }
        request_id = request_id or uuid.uuid4().hex
        concurrency_limit = max(0, int(getattr(s, "model_max_concurrent_queries", 0) or 0))
        lease_id = uuid.uuid4().hex
        async with self._m.dedicated_conn() as conn:
            await conn.begin()
            try:
                lim = await self._limits(conn, user_id, s)
                if concurrency_limit:
                    # Serialize slot counting across API processes (first lock in fixed order).
                    await self._lock_counter(conn, "sem:query")
                # Fixed lock order (global → per-user) avoids cross-user deadlocks.
                used = {}
                for name in ("global_day", "global", "cost", "tokens", "month", "day", "rate"):
                    used[name] = await self._lock_counter(conn, keys[name])
                if lim["updates_per_minute"] > 0 and used["rate"] >= lim["updates_per_minute"]:
                    raise QuotaExceededError("rate_limited", "查询过于频繁，请稍后再试", 60)
                if lim["daily_queries"] > 0 and used["day"] >= lim["daily_queries"]:
                    raise QuotaExceededError("daily_quota", "今日查询额度已用完，请明天再来", 3600)
                if lim["monthly_queries"] > 0 and used["month"] >= lim["monthly_queries"]:
                    raise QuotaExceededError("monthly_quota", "本月查询额度已用完", 3600)
                reserve_tokens = max(0, int(s.query_reserve_tokens))
                reserve_cost = max(0, int(s.query_reserve_cost_micros)) if (
                    lim["monthly_cost"] > 0 or s.global_monthly_cost_budget_micros > 0
                    or s.global_daily_cost_budget_micros > 0) else 0
                if lim["monthly_tokens"] > 0 and used["tokens"] + reserve_tokens > lim["monthly_tokens"]:
                    raise QuotaExceededError("monthly_tokens", "本月模型 token 额度不足，请稍后再试", 3600)
                if lim["monthly_cost"] > 0 and used["cost"] + reserve_cost > lim["monthly_cost"]:
                    raise QuotaExceededError("monthly_cost", "本月费用额度不足，请联系管理员", 3600)
                if (int(s.global_monthly_cost_budget_micros) > 0
                        and used["global"] + reserve_cost > int(s.global_monthly_cost_budget_micros)):
                    raise QuotaExceededError("global_budget", "服务本月费用额度已用尽，请稍后再试", 3600)
                if (int(s.global_daily_cost_budget_micros) > 0
                        and used["global_day"] + reserve_cost > int(s.global_daily_cost_budget_micros)):
                    raise QuotaExceededError("global_daily_budget", "服务今日费用额度已用尽，请明天再来", 3600)
                if concurrency_limit:
                    # Expired leases (crashed request) are reclaimed lazily on admission.
                    await conn.execute("DELETE FROM model_call_leases WHERE expires_at <= NOW()")
                    # Locking read (not a snapshot COUNT): after waiting on sem:query we must see
                    # leases committed by the previous holder under REPEATABLE READ.
                    lease_rows = await conn.fetch("SELECT lease_id FROM model_call_leases FOR UPDATE")
                    if len(lease_rows) >= concurrency_limit:
                        raise QuotaExceededError(
                            "model_concurrency", "当前并发查询已满，请稍后重试", 5)
                if lim["updates_per_minute"] > 0:
                    await self._add_counter(conn, keys["rate"], 1)
                await self._add_counter(conn, keys["day"], 1)
                await self._add_counter(conn, keys["month"], 1)
                await self._add_counter(conn, keys["tokens"], reserve_tokens)
                if reserve_cost:
                    await self._add_counter(conn, keys["cost"], reserve_cost)
                    await self._add_counter(conn, keys["global"], reserve_cost)
                    await self._add_counter(conn, keys["global_day"], reserve_cost)
                if concurrency_limit:
                    ttl = max(60, int(getattr(s, "query_deadline_seconds", 0) or 0) + 60)
                    await conn.execute(
                        "INSERT INTO model_call_leases (lease_id, user_id, kind, acquired_at, expires_at) "
                        "VALUES (%s,%s,'query',NOW(),DATE_ADD(NOW(), INTERVAL %s SECOND))",
                        lease_id, user_id, ttl)
                await conn.commit()
                return QueryReservation(
                    reservation_id=uuid.uuid4().hex, user_id=user_id, request_id=request_id,
                    token_key=keys["tokens"], user_cost_key=keys["cost"], global_cost_key=keys["global"],
                    reserved_tokens=reserve_tokens, reserved_cost=reserve_cost,
                    global_day_cost_key=keys["global_day"],
                    lease_id=lease_id if concurrency_limit else None)
            except Exception:
                await conn.rollback()
                raise

    async def settle_query(self, reservation: QueryReservation, events: list[UsageEvent] | None = None, *,
                           failed: bool = False) -> dict:
        """Release unused reservation and write ledger. On failed requests keep the reservation."""
        if reservation.settled:
            return {"settled": False, "reason": "already_settled"}
        events = events or []
        total_tokens = sum(e.prompt_tokens + e.completion_tokens for e in events)
        total_cost = sum(e.cost_micros for e in events)
        async with self._m.dedicated_conn() as conn:
            await conn.begin()
            try:
                if reservation.lease_id:
                    # Use the same lock order as begin_query (sem → global_day → global → user cost
                    # → user tokens). Settling without the semaphore used to deadlock with a waiting
                    # admission when counter updates touched the rows in the opposite order.
                    await self._lock_counter(conn, "sem:query")
                if not failed:
                    delta_tokens = total_tokens - reservation.reserved_tokens
                    delta_cost = total_cost - reservation.reserved_cost
                    if reservation.global_day_cost_key:
                        await self._add_counter(conn, reservation.global_day_cost_key, delta_cost)
                    await self._add_counter(conn, reservation.global_cost_key, delta_cost)
                    await self._add_counter(conn, reservation.user_cost_key, delta_cost)
                    await self._add_counter(conn, reservation.token_key, delta_tokens)
                    for e in events:
                        await conn.execute(
                            "INSERT INTO usage_ledger (request_id, user_id, purpose, model, prompt_tokens, "
                            "completion_tokens, cost_micros, estimated) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                            reservation.request_id, reservation.user_id, e.purpose, e.model,
                            e.prompt_tokens, e.completion_tokens, e.cost_micros, 1 if e.estimated else 0)
                if reservation.lease_id:
                    # Release the model-concurrency slot on both success and failure paths.
                    await conn.execute(
                        "DELETE FROM model_call_leases WHERE lease_id=%s", reservation.lease_id)
                await conn.commit()
            except Exception:
                await conn.rollback()
                raise
        reservation.settled = True
        return {"settled": True, "tokens": total_tokens, "cost_micros": total_cost, "failed": failed}

    async def snapshot(self, user_id: str) -> dict:
        now = datetime.now(timezone.utc)
        month = now.strftime("%Y%m")
        day = now.strftime("%Y%m%d")
        keys = {
            "monthly_tokens": f"mt:u:{user_id}:{month}",
            "monthly_cost_micros": f"mc:u:{user_id}:{month}",
            "monthly_queries": f"mq:u:{user_id}:{month}",
        }
        out = {}
        for name, key in keys.items():
            row = await self._m.fetchrow(
                "SELECT used_value FROM quota_counters WHERE counter_key=%s", key)
            out[name] = int((row or {}).get("used_value", 0))
        g = await self._m.fetchrow(
            "SELECT used_value FROM quota_counters WHERE counter_key=%s", f"mc:global:{month}")
        out["global_monthly_cost_micros"] = int((g or {}).get("used_value", 0))
        gd = await self._m.fetchrow(
            "SELECT used_value FROM quota_counters WHERE counter_key=%s", f"mc:global:day:{day}")
        out["global_daily_cost_micros"] = int((gd or {}).get("used_value", 0))
        out["overrides"] = await self.get_overrides(user_id)
        return out

    async def record_usage(self, user_id: str, request_id: str, events: list[UsageEvent]) -> None:
        """Charge usage that has no pre-reserved budget (e.g. embedding calls made by ingestion worker)."""
        if not events:
            return
        now = datetime.now(timezone.utc)
        month = now.strftime("%Y%m")
        day = now.strftime("%Y%m%d")
        tokens = sum(e.prompt_tokens + e.completion_tokens for e in events)
        cost = sum(e.cost_micros for e in events)
        # Lock order matches begin_query (global day → global month → user cost → user tokens).
        keys = (f"mc:global:day:{day}", f"mc:global:{month}",
                f"mc:u:{user_id}:{month}", f"mt:u:{user_id}:{month}")
        async with self._m.dedicated_conn() as conn:
            await conn.begin()
            try:
                await self._lock_counter(conn, keys[0])
                await self._lock_counter(conn, keys[1])
                await self._lock_counter(conn, keys[2])
                await self._lock_counter(conn, keys[3])
                await self._add_counter(conn, keys[3], tokens)
                await self._add_counter(conn, keys[2], cost)
                await self._add_counter(conn, keys[1], cost)
                await self._add_counter(conn, keys[0], cost)
                for e in events:
                    await conn.execute(
                        "INSERT INTO usage_ledger (request_id, user_id, purpose, model, prompt_tokens, "
                        "completion_tokens, cost_micros, estimated) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                        request_id, user_id, e.purpose, e.model, e.prompt_tokens, e.completion_tokens,
                        e.cost_micros, 1 if e.estimated else 0)
                await conn.commit()
            except Exception:
                await conn.rollback()
                raise

    async def recent_usage(self, user_id: str | None = None, limit: int = 100) -> list[dict]:
        """Most recent usage-ledger rows (optionally for one user) for admin inspection."""
        lim = max(1, min(int(limit), 500))
        cols = ("id, request_id, user_id, purpose, model, prompt_tokens, completion_tokens, "
                "cost_micros, estimated, created_at")
        if user_id:
            rows = await self._m.fetch(
                f"SELECT {cols} FROM usage_ledger WHERE user_id=%s ORDER BY id DESC LIMIT %s",
                user_id, lim)
        else:
            rows = await self._m.fetch(
                f"SELECT {cols} FROM usage_ledger ORDER BY id DESC LIMIT %s", lim)
        out = []
        for r in rows:
            item = dict(r)
            item["estimated"] = bool(item.get("estimated"))
            item["created_at"] = str(item.get("created_at"))
            out.append(item)
        return out

    async def reset_user_counters(self, user_id: str) -> int:
        """Zero a user's quota counters by deleting their per-user counter rows.

        Global counters and the usage ledger are untouched: resets grant fresh quota,
        they do not rewrite cost history.
        """
        removed = await self._m.execute(
            "DELETE FROM quota_counters WHERE counter_key LIKE %s", f"%:u:{user_id}:%")
        return int(removed or 0)
