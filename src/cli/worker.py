# ponytail: deeprag worker(WP-03) — 独立入库worker入口薄壳, 实现在apps/worker/runner.py.
# 生产/compose用python -m apps.worker.runner; 本子命令给宿主机CLI同一入口. Ctrl+C优雅退出.

import asyncio


def run(_args) -> int:
    from apps.worker.runner import IngestionWorker

    try:
        asyncio.run(IngestionWorker().run_forever())
    except KeyboardInterrupt:
        print("\nworker已停止")
    return 0
