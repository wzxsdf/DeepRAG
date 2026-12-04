"""20261204 工作块1回归单测 — B(本地存储后端) + C(SEED_DEMO演示语料), 全部离线可跑.

覆盖:
1. LocalObjectStore: put/get/delete循环 + delete_by_prefix + key白名单(路径穿越拒绝)
2. 签名工具: HMAC绑定op/key/exp(错op/过期/篡改全拒) + presign URL形态
3. 工厂: STORAGE_BACKEND=local→LocalObjectStore / oss→OssStore
4. seed_demo: default库为空才灌(幂等跳过) + 确定性uuid + Qdrant payload口径与生产一致
"""

import pytest

from src.storage.local_store import (LocalObjectStore, object_key_allowed,
                                     sign_object_key, verify_object_key_signature)
from src.storage.factory import build_object_store
from src.core.config import Settings

SECRET = "test-secret"


# ---------- 1. LocalObjectStore 基础循环 ----------


@pytest.mark.asyncio
async def test_local_store_put_get_delete_roundtrip(tmp_path):
    store = LocalObjectStore(base_dir=str(tmp_path), base_url="http://x", secret=SECRET)
    await store.put("raw/vid1/a.pdf", b"%PDF-data")
    assert await store.get("raw/vid1/a.pdf") == b"%PDF-data"
    await store.delete("raw/vid1/a.pdf")
    await store.delete("raw/vid1/a.pdf")  # 幂等
    with pytest.raises(FileNotFoundError):
        await store.get("raw/vid1/a.pdf")


@pytest.mark.asyncio
async def test_local_store_delete_by_prefix_and_escape_guard(tmp_path):
    store = LocalObjectStore(base_dir=str(tmp_path), base_url="http://x", secret=SECRET)
    await store.put("parsed/v1/document.json", b"{}")
    await store.put("parsed/v1/extra.txt", b"x")
    await store.delete_by_prefix("parsed/v1/")
    with pytest.raises(FileNotFoundError):
        await store.get("parsed/v1/document.json")
    with pytest.raises(ValueError):
        await store._resolve("../outside.txt")  # 路径穿越拒绝
    with pytest.raises(ValueError):
        await store.delete_by_prefix("../../")  # 前缀越界拒绝


def test_object_key_allowed_whitelist():
    assert object_key_allowed("raw/v/a.pdf")
    assert object_key_allowed("parent_chunks/p.txt")
    assert not object_key_allowed("")
    assert not object_key_allowed("other/v/a.pdf"), "未登记前缀必须拒绝"
    assert not object_key_allowed("raw/../etc/passwd")
    assert not object_key_allowed("raw\\v\\a.pdf")
    assert not object_key_allowed("raw/中文.pdf"), "key须ASCII(OSS口径一致)"


# ---------- 2. 签名工具 ----------


def test_signature_binds_op_key_exp():
    import time as _time
    exp = int(_time.time()) + 600
    sig = sign_object_key(SECRET, "PUT", "raw/v/a.pdf", exp)
    assert verify_object_key_signature(SECRET, "PUT", "raw/v/a.pdf", exp, sig)
    assert not verify_object_key_signature(SECRET, "GET", "raw/v/a.pdf", exp, sig), "op必须参与签名"
    assert not verify_object_key_signature(SECRET, "PUT", "raw/v/b.pdf", exp, sig), "key必须参与签名"
    assert not verify_object_key_signature(SECRET, "PUT", "raw/v/a.pdf", exp + 1, sig), "exp必须参与签名"
    assert not verify_object_key_signature("other", "PUT", "raw/v/a.pdf", exp, sig), "secret必须参与签名"


def test_signature_rejects_expired():
    import time as _time
    exp = int(_time.time()) - 10
    sig = sign_object_key(SECRET, "PUT", "raw/v/a.pdf", exp)
    assert not verify_object_key_signature(SECRET, "PUT", "raw/v/a.pdf", exp, sig), "过期签名必须拒绝"
    assert not verify_object_key_signature(SECRET, "PUT", "raw/v/a.pdf", 0, sig), "exp<=0必须拒绝"
    assert not verify_object_key_signature(SECRET, "PUT", "raw/v/a.pdf", exp + 99999, sig)


@pytest.mark.asyncio
async def test_presign_urls_shape(tmp_path):
    store = LocalObjectStore(base_dir=str(tmp_path), base_url="http://api:8000", secret=SECRET)
    up = await store.presign_upload("raw/v/a.pdf", expires=60)
    assert up.url.startswith("http://api:8000/api/v1/uploads/local/raw/v/a.pdf?")
    assert "exp=" in up.url and "sig=" in up.url
    down = await store.presign_get("raw/v/a.pdf", expires=60)
    assert "/api/v1/uploads/local/raw/v/a.pdf?" in down


# ---------- 3. 工厂选择 ----------


def test_factory_selects_local_backend(tmp_path):
    s = Settings(storage_backend="local", local_storage_dir=str(tmp_path), jwt_secret=SECRET)
    assert isinstance(build_object_store(s), LocalObjectStore)


def test_factory_selects_oss_backend():
    s = Settings(storage_backend="oss", oss_endpoint="https://oss-cn-hangzhou.aliyuncs.com")
    from src.storage.oss import OssStore
    assert isinstance(build_object_store(s), OssStore)


# ---------- 4. seed_demo ----------


class RouteMySQL:
    """按SQL路由的fake: KB get→None(库不存在), COUNT→可配计数, 其余execute记录."""

    def __init__(self, doc_count=0):
        self.doc_count = doc_count
        self.executes: list[tuple] = []

    async def execute(self, sql, *args):
        self.executes.append((sql, args))
        return 1

    async def fetch(self, sql, *args):
        return []

    async def fetchrow(self, sql, *args):
        if "COUNT(*)" in sql:
            return {"c": self.doc_count}
        return None  # KBRepository.get→None(走建库分支)

    async def execute_transaction(self, statements):
        self.executes.append(("tx", statements))
        return []


class FakeQdrant:
    def __init__(self):
        self.points = []
        self.collection_ensured = False

    def ensure_collection(self):
        self.collection_ensured = True

    async def insert_chunks(self, points):
        self.points.extend(points)


class FakeOss:
    def __init__(self):
        self.keys = []

    async def put(self, key, data):
        self.keys.append(key)


@pytest.mark.asyncio
async def test_seed_demo_ingests_golden_corpus(monkeypatch):
    from apps.worker.seed_demo import seed_demo_if_empty, _demo_uuid
    from src.evaluation.golden import DOCUMENTS

    async def fake_embed(chunks):
        for c in chunks:
            c["dense_vector"] = [0.0] * 1024
            c["sparse_text"] = c["content"]
            c["content_hash"] = "h" * 64
        return chunks

    monkeypatch.setattr("apps.worker.ingestion_core.embed_chunks", fake_embed)

    def fake_cache():
        # 与生产一致: get_hybrid_cache是同步工厂, 返回对象的invalidate_scope才是async
        class C:
            async def invalidate_scope(self, t):
                return None
        return C()

    monkeypatch.setattr("src.cache.get_hybrid_cache", fake_cache)

    m, q, o = RouteMySQL(doc_count=0), FakeQdrant(), FakeOss()
    n = await seed_demo_if_empty(m, q, o, Settings(seed_demo=True))

    assert n == len(DOCUMENTS), "空库必须灌入全部golden文档"
    assert q.collection_ensured
    assert len(q.points) == len(DOCUMENTS)
    p0 = q.points[0]["payload"]
    assert p0["kb_id"] == "default" and p0["tenant_id"] == "default"
    assert p0["active_version_id"] == p0["version_id"], "灌入即激活"
    assert p0["content"], "content必须入payload(检索零IO直取)"
    # 确定性id: 同参数再算一致, 且point id与MySQL行共用同一组uuid
    assert _demo_uuid(DOCUMENTS[0][0], "chunk") == q.points[0]["id"]
    inserts = [args for sql, args in m.executes if "INSERT INTO documents" in sql]
    assert len(inserts) == len(DOCUMENTS)
    assert inserts[0][0] == _demo_uuid(DOCUMENTS[0][0], "doc")
    assert any("parent_chunks/" in k for k in o.keys), "父块必须落对象存储(parent expansion)"


@pytest.mark.asyncio
async def test_seed_demo_skips_non_empty_kb(monkeypatch):
    from apps.worker.seed_demo import seed_demo_if_empty

    async def must_not_embed(chunks):
        raise AssertionError("非空库不得触发向量化")

    monkeypatch.setattr("apps.worker.ingestion_core.embed_chunks", must_not_embed)

    m = RouteMySQL(doc_count=7)  # 已有7篇文档
    n = await seed_demo_if_empty(m, FakeQdrant(), FakeOss(), Settings(seed_demo=True))
    assert n == 0, "库非空必须幂等跳过"
