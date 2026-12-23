# WP-09: 关键路径集成smoke的公共夹具 — 真实MySQL/Qdrant + 本地对象存储 + 假LLM/embedding(不花API钱).
# 仅在 DEEPRAG_IT=1 时运行(本地/CI services环境); 独立collection隔离, 结束清理.
# 事件循环: aiomysql池绑定创建它的循环 → 会话级单循环(loop.run_until_complete), 不用asyncio.run多循环.

import os
import uuid

import pytest

pytestmark = pytest.mark.skipif(
    os.getenv("DEEPRAG_IT") != "1",
    reason="集成smoke需要真实MySQL/Qdrant(设 DEEPRAG_IT=1 且配好服务; CI有services, 本地可用docker compose)")


@pytest.fixture(scope="session")
def it_settings():
    """集成环境Settings: 连CI services/本地compose(经标准env), 对象存local临时目录."""
    os.environ.setdefault("STORAGE_BACKEND", "local")
    os.environ.setdefault("JWT_SECRET", "it-secret-not-for-prod")
    os.environ.setdefault("LOCAL_STORAGE_DIR", os.path.abspath("data/objects_it"))
    os.environ.setdefault("LOCAL_STORAGE_BASE_URL", "http://localhost:8000")
    import src.core.config as config
    config._settings = None  # 强制按集成env重建单例
    return config.get_settings()


@pytest.fixture(scope="session")
def it_loop():
    loop = asyncio.new_event_loop()
    yield loop
    loop.close()


import asyncio  # noqa: E402  (夹具依赖asyncio, 放在fixture定义后导入亦可读)


@pytest.fixture(scope="session")
def it_mysql(it_loop, it_settings):
    from src.cli.db import init_db
    from src.storage.mysql import MySQLStore

    mysql = MySQLStore(cfg=it_settings.mysql_cfg)
    it_loop.run_until_complete(mysql.connect())
    it_loop.run_until_complete(init_db(mysql))  # 建表+迁移001~003(幂等) — 真实升级路径
    yield mysql
    it_loop.run_until_complete(mysql.close())


@pytest.fixture
def it_loop_run(it_loop):
    return it_loop.run_until_complete


@pytest.fixture
def it_collection(it_settings, it_loop, it_mysql):
    """每用例独立的Qdrant collection(前缀隔离, 结束删除), 不污染开发库."""
    name = f"it_{uuid.uuid4().hex[:12]}"
    yield name
    from src.core.config import QdrantCfg
    from src.storage.qdrant_store import QdrantWriter
    qcfg = QdrantCfg(**{**it_settings.qdrant_cfg.model_dump(), "collection_name": name})
    q = QdrantWriter(cfg=qcfg)
    it_loop.run_until_complete(asyncio.to_thread(q.client.delete_collection, name))


@pytest.fixture
def fake_embed(monkeypatch):
    """embedding桩: 确定性1024维向量(与QDRANT vector_size默认一致), 词hash位置命中 —
    断言检索命中的是词匹配而非真实语义模型."""
    def _embed(texts):
        out = []
        for t in texts:
            v = [0.0] * 1024
            for ch in t[:64]:
                v[ord(ch) % 1024] += 1.0
            out.append(v)
        return out

    from apps.worker import ingestion_core
    monkeypatch.setattr(ingestion_core, "get_embeddings_siliconflow", _embed)
    # 检索侧同桩(embed_query是async — HybridRetriever await它)
    import src.retrieval.hybrid as hybrid

    async def _embed_query(q):
        return _embed([q])[0]
    monkeypatch.setattr(hybrid, "embed_query", _embed_query)
    return _embed
