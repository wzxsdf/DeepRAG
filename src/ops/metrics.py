"""v1.1 lightweight operational snapshot and alert checks (no extra metrics dependency)."""

from __future__ import annotations

import json
import shutil
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def _disk_metrics(path_str: str) -> dict:
    path = Path(path_str).expanduser()
    while not path.exists() and path.parent != path:
        path = path.parent
    try:
        u = shutil.disk_usage(str(path))
        return {"total_bytes": u.total, "used_bytes": u.used, "free_bytes": u.free,
                "used_percent": round(u.used / u.total * 100, 2) if u.total else 0}
    except OSError:
        return {"total_bytes": 0, "used_bytes": 0, "free_bytes": 0, "used_percent": 0}


async def collect_metrics(mysql: Any) -> dict:
    from src.core.config import get_settings

    s = get_settings()
    if s.storage_backend == "local":
        disk = _disk_metrics(s.local_storage_dir)
    else:
        disk = {"skipped": "storage backend is not local"}
    jobs = await mysql.fetch("SELECT status, COUNT(*) AS c FROM indexing_jobs GROUP BY status")
    jobs_by_status = {r["status"]: int(r["c"]) for r in jobs}
    oldest = await mysql.fetchrow(
        "SELECT COALESCE(MAX(TIMESTAMPDIFF(SECOND, created_at, NOW())),0) AS sec "
        "FROM indexing_jobs WHERE status IN ('PENDING','RUNNING')")
    failed = await mysql.fetchrow(
        "SELECT COUNT(*) AS c FROM indexing_jobs WHERE status='FAILED' "
        "AND updated_at >= DATE_SUB(NOW(), INTERVAL 1 HOUR)")
    expired = await mysql.fetchrow(
        "SELECT COUNT(*) AS c FROM indexing_jobs WHERE status='RUNNING' "
        "AND (lease_expires_at IS NULL OR lease_expires_at < NOW())")
    hb = await mysql.fetchrow(
        "SELECT used_value FROM quota_counters WHERE counter_key='ops:worker:heartbeat'")
    hb_ts = int((hb or {}).get("used_value", 0) or 0)
    hb_age = max(0, int(time.time() - hb_ts)) if hb_ts > 0 else None
    now = datetime.now(timezone.utc)
    month, day = now.strftime("%Y%m"), now.strftime("%Y%m%d")
    costs = await mysql.fetch(
        "SELECT counter_key, used_value FROM quota_counters WHERE counter_key IN (%s,%s,%s)",
        f"mc:global:{month}", f"mq:global:{month}", f"mc:global:day:{day}")
    counters = {r["counter_key"]: int(r["used_value"]) for r in costs}
    global_cost = counters.get(f"mc:global:{month}", 0)
    global_daily_cost = counters.get(f"mc:global:day:{day}", 0)
    summary = {
        "collected_at": datetime.now(timezone.utc).isoformat(),
        "app_env": s.app_env,
        "jobs": jobs_by_status,
        "jobs_oldest_active_age_seconds": int((oldest or {}).get("sec", 0)),
        "failed_jobs_last_hour": int((failed or {}).get("c", 0)),
        "expired_running_leases": int((expired or {}).get("c", 0)),
        "global_monthly_cost_micros": global_cost,
        "global_monthly_cost_limit_micros": s.global_monthly_cost_budget_micros,
        "global_daily_cost_micros": global_daily_cost,
        "global_daily_cost_limit_micros": s.global_daily_cost_budget_micros,
        "disk": disk,
        "pending_age_threshold_seconds": s.ops_alert_pending_age_seconds,
        "failed_jobs_threshold": s.ops_alert_failed_jobs_last_hour,
        "disk_threshold_percent": s.ops_alert_disk_percent,
        "backup": _backup_status(s.ops_backup_dir),
        "worker_heartbeat_age_seconds": hb_age,
        "worker_heartbeat_threshold_seconds": s.ops_alert_worker_max_age_seconds,
    }
    return summary


def _backup_status(backup_dir: str) -> dict:
    from src.core.env import resolve_path

    base = Path(resolve_path(backup_dir))
    marker = base / "last_success.json"
    failure_info = None
    failure_ts = None
    failure_marker = base / "last_failure.json"
    if failure_marker.is_file():
        try:
            failure_info = json.loads(failure_marker.read_text(encoding="utf-8"))
            failure_ts = datetime.fromisoformat(str(failure_info["failed_at"]).replace("Z", "+00:00"))
        except Exception as e:
            failure_info = {"parse_error": type(e).__name__}
            failure_ts = None

    def _failure_fields() -> dict:
        return {
            "last_failure_at": (failure_info or {}).get("failed_at"),
            "last_failure_newer": failure_info is not None,
        }

    if not marker.is_file():
        return {"ok": False, "reason": "last_success.json not found", "age_hours": None,
                **_failure_fields()}
    try:
        data = json.loads(marker.read_text(encoding="utf-8"))
        completed = datetime.fromisoformat(str(data["completed_at"]).replace("Z", "+00:00"))
        age = (datetime.now(timezone.utc) - completed).total_seconds() / 3600
        newer = failure_info is not None and (failure_ts is None or failure_ts >= completed)
        return {"ok": True, "age_hours": round(age, 2), "archive": data.get("archive", ""),
                "last_failure_at": (failure_info or {}).get("failed_at"),
                "last_failure_newer": newer}
    except Exception as e:
        return {"ok": False, "reason": f"invalid backup marker: {type(e).__name__}", "age_hours": None,
                **_failure_fields()}


def evaluate_alerts(metrics: dict) -> list[str]:
    alerts = []
    if metrics["jobs_oldest_active_age_seconds"] > metrics["pending_age_threshold_seconds"]:
        alerts.append(f"入库队列最老任务年龄 {metrics['jobs_oldest_active_age_seconds']}s 超过阈值")
    if metrics["failed_jobs_last_hour"] >= metrics["failed_jobs_threshold"]:
        alerts.append(f"最近一小时失败入库任务 {metrics['failed_jobs_last_hour']} 个")
    if metrics["expired_running_leases"] > 0:
        alerts.append(f"存在 {metrics['expired_running_leases']} 个过期 RUNNING 租约")
    disk = metrics.get("disk", {})
    if disk.get("used_percent", 0) >= metrics["disk_threshold_percent"]:
        alerts.append(f"磁盘使用率 {disk.get('used_percent')}% 超过阈值")
    limit = metrics.get("global_monthly_cost_limit_micros", 0)
    used = metrics.get("global_monthly_cost_micros", 0)
    if limit > 0 and used >= int(limit * 0.8):
        alerts.append(f"全站月费用已达预算的 {int(used / limit * 100)}%")
    daily_limit = metrics.get("global_daily_cost_limit_micros", 0)
    daily_used = metrics.get("global_daily_cost_micros", 0)
    if daily_limit > 0 and daily_used >= int(daily_limit * 0.8):
        alerts.append(f"全站日费用已达预算的 {int(daily_used / daily_limit * 100)}%")
    backup = metrics.get("backup", {})
    if not backup.get("ok"):
        alerts.append(f"备份状态异常: {backup.get('reason')}")
    else:
        from src.core.config import get_settings
        max_age = get_settings().ops_alert_backup_max_age_hours
        if backup.get("age_hours") is not None and backup["age_hours"] > max_age:
            alerts.append(f"最近成功备份已过去 {backup['age_hours']} 小时（阈值 {max_age}）")
    if backup.get("last_failure_newer"):
        alerts.append(f"最近一次备份失败（{backup.get('last_failure_at')}），尚无更新的成功备份")
    hb_age = metrics.get("worker_heartbeat_age_seconds")
    hb_limit = metrics.get("worker_heartbeat_threshold_seconds", 120)
    if hb_age is None:
        alerts.append("worker 心跳缺失: 未观测到存活的 worker")
    elif hb_age > hb_limit:
        alerts.append(f"worker 心跳已过期 {hb_age}s（阈值 {hb_limit}s）")
    return alerts


async def send_webhook(url: str, payload: dict) -> None:
    if not url:
        return
    import httpx

    async with httpx.AsyncClient(timeout=10) as client:
        r = await client.post(url, json=payload)
        r.raise_for_status()
