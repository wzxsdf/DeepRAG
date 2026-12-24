# WP-09: 关键路径集成smoke的公共夹具 — 真实MySQL/Qdrant + 本地对象存储 + 假LLM/embedding(不花API钱).
# 仅在 DEEPRAG_IT=1 时运行(本地/CI services环境); 独立collection隔离, 结束清理.
# 事件循环: aiomysql池绑定创建它的循环 → 会话级单循环(loop.run_until_complete), 不用asyncio.run多循环.

import os
import uuid
from dataclasses import asdict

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
    qcfg = QdrantCfg(**{**asdict(it_settings.qdrant_cfg), "collection_name": name})
    q = QdrantWriter(cfg=qcfg)
    it_loop.run_until_complete(asyncio.to_thread(q.client.delete_collection, name))


@pytest.fixture
def fake_embed(monkeypatch):
    """embedding桩: 确定性1024维向量(与QDRANT vector_size默认一致), 词hash位置命中 —
    断言检索命中的是词匹配而非真实语义模型.
    FIX-08A: 签名对齐embed_chunks真实调用(await get_embeddings_siliconflow(texts, settings) —
    async双参; 旧桩sync单参在真实流程上必TypeError)."""
    def _make_vectors(texts):
        out = []
        for t in texts:
            v = [0.0] * 1024
            for ch in t[:64]:
                v[ord(ch) % 1024] += 1.0
            out.append(v)
        return out

    async def _embed(texts, settings=None):
        return _make_vectors(texts)

    from apps.worker import ingestion_core
    monkeypatch.setattr(ingestion_core, "get_embeddings_siliconflow", _embed)
    # 检索侧同桩(embed_query是async — HybridRetriever await它)
    import src.retrieval.hybrid as hybrid

    async def _embed_query(q):
        return _make_vectors([q])[0]
    monkeypatch.setattr(hybrid, "embed_query", _embed_query)
    return _make_vectors


# ---------- FIX-02/03: 真实MySQL隔离库fixtures(迁移/worker fencing验收用, 全部直连不用fake) ----------

MYSQL_IT_HOST = os.getenv("MYSQL_HOST", "127.0.0.1")
MYSQL_IT_PORT = int(os.getenv("MYSQL_PORT", "13306"))
MYSQL_IT_ROOT_USER = os.getenv("MYSQL_IT_ROOT_USER", "root")
MYSQL_IT_ROOT_PASSWORD = os.getenv("MYSQL_IT_ROOT_PASSWORD", "root")


async def _it_root_connect(db: str | None = None):
    import aiomysql
    return await aiomysql.connect(host=MYSQL_IT_HOST, port=MYSQL_IT_PORT, user=MYSQL_IT_ROOT_USER,
                                  password=MYSQL_IT_ROOT_PASSWORD, db=db, autocommit=True)


async def downgrade_to_040(store):
    """构造0.4.0存量结构: 按当前schema建全量后剥离三个迁移产物并清空迁移记录 —
    与真实升级路径同构(基础表已在, 缺upload_tickets/租约列/metadata, schema_migrations为空)."""
    from src.cli.db import init_db
    out = await init_db(store)
    assert not out["failed"], f"基础schema初始化失败: {out['failed']}"
    await store.execute("DROP TABLE IF EXISTS upload_tickets")
    await store.execute(
        "ALTER TABLE indexing_jobs "
        "DROP COLUMN attempts, DROP COLUMN worker_id, "
        "DROP COLUMN lease_expires_at, DROP COLUMN next_run_at")
    await store.execute("ALTER TABLE conversation_messages DROP COLUMN metadata")
    await store.execute("DROP TABLE IF EXISTS cache_epochs")  # FIX-05的004产物也一并剥离(忠实0.4.0结构)
    await store.execute("DELETE FROM schema_migrations")


@pytest.fixture
def it_root_connect():
    """root直连工厂(供测试自建持锁/探针连接): async (db=None) -> aiomysql.Connection."""
    return _it_root_connect


def real_pdf_bytes(*lines: str) -> bytes:
    """FIX-08A: 用PyMuPDF生成合法单页PDF(含真实CJK文本) — 假字节`%PDF-{json}`会让fitz.open抛
    FileDataError; 默认helv字体写中文提取出来全是'·', 必须用内置中文字体china-s."""
    import fitz

    doc = fitz.open()
    try:
        page = doc.new_page()
        y = 72
        for line in lines or ("DeepRAG集成测试正文",):
            page.insert_text((72, y), line, fontname="china-s")
            y += 16
        return doc.tobytes()
    finally:
        doc.close()


@pytest.fixture
def make_real_pdf():
    """真实PDF工厂(以fixture注入, 规避测试包对conftest的直接import限制)."""
    return real_pdf_bytes


@pytest.fixture
def it_downgrade_040():
    """0.4.0旧结构降级helper: async (store) -> None(剥离迁移产物+清迁移记录)."""
    return downgrade_to_040


@pytest.fixture
def it_mysql_env():
    """(host, port, root_user, root_password) — 供测试对同一随机库自建第二条池连接."""
    return MYSQL_IT_HOST, MYSQL_IT_PORT, MYSQL_IT_ROOT_USER, MYSQL_IT_ROOT_PASSWORD


@pytest.fixture
def it_fresh_db(it_loop):
    """随机独立库工厂(建库→返回未初始化MySQLStore→结束全部DROP):
    迁移测试自己控制结构(空库/旧schema), worker fencing测试init_db后用 — 用例互不污染共享库."""
    stores: list = []
    dbs: list[str] = []

    async def _create():
        from src.storage.mysql import MySQLStore
        name = f"deeprag_it_{uuid.uuid4().hex[:10]}"
        conn = await _it_root_connect()
        try:
            async with conn.cursor() as cur:
                await cur.execute(f"CREATE DATABASE {name} CHARACTER SET utf8mb4")
        finally:
            conn.close()
        dbs.append(name)
        store = MySQLStore(host=MYSQL_IT_HOST, port=MYSQL_IT_PORT, db=name,
                           user=MYSQL_IT_ROOT_USER, password=MYSQL_IT_ROOT_PASSWORD)
        await store.connect()
        stores.append(store)
        return store

    yield _create

    async def _cleanup():
        for s in stores:
            try:
                await s.close()
            except Exception:
                pass
        conn = await _it_root_connect()
        try:
            async with conn.cursor() as cur:
                for name in dbs:
                    await cur.execute(f"DROP DATABASE IF EXISTS {name}")
        finally:
            conn.close()
    it_loop.run_until_complete(_cleanup())


@pytest.fixture
def fenced_store(it_loop_run, it_fresh_db):
    """已init_db的随机独立库(worker fencing/上传确认用例的真相源)."""
    store = it_loop_run(it_fresh_db())
    from src.cli.db import init_db
    out = it_loop_run(init_db(store))
    assert not out["failed"], f"独立库初始化失败: {out['failed']}"
    return store
