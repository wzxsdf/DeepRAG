# ponytail: seed(20261207) — 演示语料灌入的装配层(SEED_DEMO=true时lifespan后台做的就是这一件事):
# 建连接 → 运行时DDL(与lifespan同口径, 表不齐时seed_demo直接查表会报错) → seed_demo_if_empty(库非空返回0)。
# 用途: 宿主机开发模式/不想等API重启时手动灌一次演示语料。

import asyncio


async def _run() -> int:
    from apps.worker.seed_demo import seed_demo_if_empty
    from src.cli.db import init_db
    from src.core.config import get_settings
    from src.storage.factory import build_object_store
    from src.storage.mysql import MySQLStore
    from src.storage.qdrant_store import QdrantWriter

    s = get_settings()
    mysql = MySQLStore(cfg=s.mysql_cfg)
    await mysql.connect()
    try:
        await init_db(mysql)
        n = await seed_demo_if_empty(mysql, QdrantWriter(cfg=s.qdrant_cfg), build_object_store(s), s)
    finally:
        await mysql.close()
    if n:
        print(f"✓ 已向 default 知识库灌入 {n} 篇演示文档")
    else:
        print("· default 知识库非空, 未改动(演示语料仅在库为空时灌入)")
    return 0


def run(_args) -> int:
    return asyncio.run(_run())
