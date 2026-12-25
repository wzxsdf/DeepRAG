"""Run periodic alert check inside the API image:
  python -m src.ops.alert_check
Exit 0 healthy, 1 alerts, 2 webhook delivery failed.
"""

from __future__ import annotations

import asyncio
import json
import sys


async def main() -> int:
    from src.core.config import get_settings
    from src.ops.metrics import collect_metrics, evaluate_alerts, send_webhook
    from src.storage.mysql import MySQLStore

    s = get_settings()
    mysql = MySQLStore(cfg=s.mysql_cfg)
    await mysql.connect()
    try:
        metrics = await collect_metrics(mysql)
        alerts = evaluate_alerts(metrics)
    finally:
        await mysql.close()
    if alerts:
        text = "[DeepRAG ALERT]\n" + "\n".join(f"- {a}" for a in alerts)
        print(text)
        if s.ops_alert_webhook_url:
            try:
                await send_webhook(s.ops_alert_webhook_url, {
                    "text": text, "source": "deeprag", "alerts": alerts, "metrics": metrics})
            except Exception as e:
                print(f"webhook delivery failed: {type(e).__name__}: {e}", file=sys.stderr)
                return 2
        return 1
    print(json.dumps({"status": "ok", "metrics": metrics}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
