"""Export usage_ledger aggregates for reconciliation with provider invoices.

Usage (inside the API image / on the host with MySQL env configured):
  python -m src.ops.usage_report --days 30
  python -m src.ops.usage_report --days 7 --format csv --user-id <user_id>

Groups by (day, model, purpose) and reports calls, prompt/completion tokens, cost_micros
and how many rows were estimated.  The report does not modify any data.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import io
import json
from typing import Any

_COLUMNS = ["day", "model", "purpose", "calls", "prompt_tokens", "completion_tokens",
            "cost_micros", "estimated_calls", "estimated_ratio"]


async def aggregate(mysql: Any, *, days: int = 30, user_id: str | None = None) -> list[dict]:
    days = max(1, min(int(days), 3660))
    sql = (
        "SELECT DATE(created_at) AS day, model, purpose, COUNT(*) AS calls, "
        "COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens, "
        "COALESCE(SUM(completion_tokens), 0) AS completion_tokens, "
        "COALESCE(SUM(cost_micros), 0) AS cost_micros, "
        "COALESCE(SUM(estimated), 0) AS estimated_calls "
        "FROM usage_ledger WHERE created_at >= DATE_SUB(NOW(), INTERVAL %s DAY) "
    )
    args: list = [days]
    if user_id:
        sql += "AND user_id=%s "
        args.append(user_id)
    sql += "GROUP BY DATE(created_at), model, purpose ORDER BY day DESC, model, purpose"
    rows = await mysql.fetch(sql, *args)
    out: list[dict] = []
    for r in rows:
        calls = int(r.get("calls") or 0)
        estimated = int(r.get("estimated_calls") or 0)
        out.append({
            "day": str(r.get("day")),
            "model": str(r.get("model") or ""),
            "purpose": str(r.get("purpose") or ""),
            "calls": calls,
            "prompt_tokens": int(r.get("prompt_tokens") or 0),
            "completion_tokens": int(r.get("completion_tokens") or 0),
            "cost_micros": int(r.get("cost_micros") or 0),
            "estimated_calls": estimated,
            "estimated_ratio": round(estimated / calls, 3) if calls else 0.0,
        })
    return out


def to_csv(rows: list[dict]) -> str:
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=_COLUMNS, extrasaction="ignore", lineterminator="\n")
    writer.writeheader()
    for row in rows:
        writer.writerow({k: row.get(k, "") for k in _COLUMNS})
    return buf.getvalue()


def summarize(rows: list[dict]) -> dict:
    """Grand totals for a quick cross-check against a provider bill (unit: micros)."""
    total = {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0,
             "cost_micros": 0, "estimated_calls": 0}
    for r in rows:
        for k in total:
            total[k] += int(r.get(k) or 0)
    return total


async def _load(args: argparse.Namespace) -> list[dict]:
    from src.core.config import get_settings
    from src.storage.mysql import MySQLStore

    store = MySQLStore(cfg=get_settings().mysql_cfg)
    await store.connect()
    try:
        return await aggregate(store, days=args.days, user_id=args.user_id)
    finally:
        await store.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="DeepRAG usage_ledger aggregate export (read-only)")
    parser.add_argument("--days", type=int, default=30, help="lookback window in days (1..3660)")
    parser.add_argument("--user-id", default=None, help="optional user filter")
    parser.add_argument("--format", choices=("json", "csv"), default="json")
    args = parser.parse_args(argv)
    rows = asyncio.run(_load(args))
    if args.format == "csv":
        print(to_csv(rows), end="")
    else:
        print(json.dumps({"days": args.days, "user_id": args.user_id, "rows": rows,
                          "totals": summarize(rows)}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
