"""WP-03: 持久化入库worker — 原子claim/租约fencing/幂等重试/原子发布/崩溃恢复/迟到写入不复活数据.

调度语义=at-least-once + 幂等执行: 崩溃后过期租约可被重新认领; 重放靠确定性ID+写前清理收敛,
不声称exactly-once. 全部离线假对象(假MySQL按SQL片段脚本化rowcount/出队行, 假Qdrant/OSS/embedder),
不mock状态字符串糊弄恢复逻辑 — 恢复路径走的是真process_job/index_chunks代码."""

import asyncio
import json
from types import SimpleNamespace

import pytest

from apps.worker.ingestion_core import deterministic_id, index_chunks_to_qdrant, split_parent_child
from apps.worker.runner import IngestionWorker

# ---------- fakes ----------


class FakeWMySQL:
    """按SQL片段脚本化rowcount的假MySQL; fetchrow按出队序列应答; 事务返回脚本化rowcounts."""

    def __init__(self, fetchrows=None, fetch=None, rowcounts=None, tx_rowcounts=None):
        self._fetchrows = list(fetchrows or [])
        self._fetch = list(fetch or [])
        self._rowcounts = rowcounts or {}      # SQL子串 → rowcount(顺序匹配, 先注册先命中)
        self._tx_rowcounts = list(tx_rowcounts or [])
        self.executes: list[str] = []
        self.executed_args: list[tuple] = []
        self.transactions: list[list[str]] = []
        self.fetchrow_sqls: list[str] = []

    def on(self, sql_part: str, rowcount: int):
        self._rowcounts[sql_part] = rowcount
        return self

    async def fetchrow(self, sql, *args):
        self.fetchrow_sqls.append(sql)
        return self._fetchrows.pop(0) if self._fetchrows else None

    async def fetch(self, sql, *args):
        return self._fetch.pop(0) if self._fetch else []

    async def execute(self, sql, *args):
        self.executes.append(sql)
        self.executed_args.append(args)
        for part, rc in self._rowcounts.items():
            if part in sql:
                return rc
        return 1

    async def execute_transaction(self, queries):
        self.transactions.append([s for s, _ in queries])
        self.executes.extend(s for s, _ in queries)
        return self._tx_rowcounts.pop(0) if self._tx_rowcounts else [1] * len(queries)


class FakeQdrant:
    def __init__(self):
        self.upserts: list[list[str]] = []
        self.deleted_versions: list[str] = []

    async def ensure_collection_async(self):
        return None

    async def insert_chunks(self, chunks):
        self.upserts.append([c["id"] for c in chunks])

    async def delete_by_version(self, version_id):
        self.deleted_versions.append(version_id)


class FakeOss:
    def __init__(self, get_map=None):
        self.get_map = get_map or {}
        self.puts: list[str] = []
        self.deleted: list[str] = []
        self.deleted_prefixes: list[str] = []

    async def get(self, key):
        if key not in self.get_map:
            raise FileNotFoundError(key)
        return self.get_map[key]

    async def put(self, key, data):
        self.puts.append(key)

    async def delete(self, key):
        self.deleted.append(key)

    async def delete_by_prefix(self, prefix):
        self.deleted_prefixes.append(prefix)


def _fake_settings(**kw):
    base = {"worker_max_chunks": 500, "job_max_attempts": 3, "job_backoff_base_seconds": 5,
            "worker_lease_seconds": 600, "worker_heartbeat_seconds": 60,
            "worker_poll_interval_seconds": 0, "embedding_base_url": "http://x",
            "embedding_api_key": "k", "embedding_model": "m"}
    base.update(kw)
    return SimpleNamespace(**base)


PARSED = json.dumps({"texts": [{"text": "第一段内容", "page": 1}, {"text": "第二段内容", "page": 1},
                               {"text": "第三段内容", "page": 2}]}, ensure_ascii=False)


# ---------- 1. 确定性ID + 重试无重复可见chunks ----------


def test_split_ids_deterministic_by_version():
    a = split_parent_child(PARSED, version_id="v1")
    b = split_parent_child(PARSED, version_id="v1")
    assert [c["id"] for c in a] == [c["id"] for c in b], "同version重放必须生成同一批child id"
    assert [c["parent_id"] for c in a] == [c["parent_id"] for c in b]
    assert len({c["id"] for c in a}) == len(a), "child id不得重复"
    other = split_parent_child(PARSED, version_id="v2")
    assert {c["id"] for c in a}.isdisjoint({c["id"] for c in other}), "不同version的id必须隔离"


def test_deterministic_id_format_is_uuid():
    import uuid
    assert uuid.UUID(deterministic_id("v1", "child", 0)).version == 5


@pytest.mark.asyncio
async def test_index_retry_clears_previous_attempt_no_duplicate_chunks():
    """写前清理: 重放先删本version旧点/旧chunks行/旧OSS对象, 再全量重写 — 两次尝试后无重复可见chunks."""
    oss = FakeOss({"parsed/v1/document.json": PARSED.encode()})
    q = FakeQdrant()
    m = FakeWMySQL(fetch=[[], [{"parent_id": "p-old"}]])  # 第1次parent_ids=[], 第2次(重放)=旧父块
    s = _fake_settings()

    async def fake_embed(texts):
        return [[0.1, 0.2] for _ in texts]

    r1 = await index_chunks_to_qdrant("v1", "parsed/v1/document.json", kb_id="kb1", document_id="doc1",
                                      tenant_id="default", oss_store=oss, qdrant=q, mysql=m, settings=s,
                                      embedder=fake_embed)
    r2 = await index_chunks_to_qdrant("v1", "parsed/v1/document.json", kb_id="kb1", document_id="doc1",
                                      tenant_id="default", oss_store=oss, qdrant=q, mysql=m, settings=s,
                                      embedder=fake_embed)
    assert r1["indexed_count"] == r2["indexed_count"] == 3
    # 重放前必须清理(顺序: delete_by_version先于upsert)
    assert q.deleted_versions == ["v1", "v1"], "每次尝试写前都清本version旧点"
    assert any("DELETE FROM chunks WHERE version_id=%s" in sql for sql in m.executes)
    assert "chunks/v1/" in oss.deleted_prefixes and "parent_chunks/p-old.txt" in oss.deleted
    # 无重复: 两次upsert的point id完全一致(deterministic upsert天然覆盖)
    assert q.upserts[0] == q.upserts[1]
    assert len(set(q.upserts[1])) == len(q.upserts[1])


@pytest.mark.asyncio
async def test_index_over_chunk_cap_fails_readable():
    oss = FakeOss({"parsed/v1/document.json": PARSED.encode()})
    s = _fake_settings(worker_max_chunks=2)  # PARSED切3块 > 上限

    async def fake_embed(texts):
        return [[0.1] for _ in texts]

    with pytest.raises(ValueError, match="上限"):
        await index_chunks_to_qdrant("v1", "parsed/v1/document.json", kb_id="kb1", document_id="doc1",
                                     tenant_id="default", oss_store=oss, qdrant=FakeQdrant(),
                                     mysql=FakeWMySQL(), settings=s, embedder=fake_embed)


# ---------- 2. worker编排: 成功发布/重试/终态/租约 ----------


CTX = {"oss_key": "raw/v1/v1.pdf", "document_id": "doc1", "kb_id": "kb1",
       "deleted_at": None, "tenant_id": "default"}


def _worker(mysql, **kw):
    return IngestionWorker(settings=_fake_settings(**kw), mysql=mysql,
                           qdrant=FakeQdrant(), oss=FakeOss({"parsed/v1/document.json": PARSED.encode()}))


@pytest.fixture
def no_cache_invalidate(monkeypatch):
    calls = []

    class FakeHybrid:
        async def invalidate_scope(self, tenant_id):
            calls.append(tenant_id)
            return 0
    monkeypatch.setattr("src.cache.get_hybrid_cache", lambda **kw: FakeHybrid())
    return calls


@pytest.mark.asyncio
async def test_worker_success_publishes_atomically(monkeypatch, no_cache_invalidate):
    """正常入队→处理→INDEXED/SUCCESS: 发布必须是单事务(version INDEXED+active指针+job SUCCESS fenced)."""
    m = FakeWMySQL(fetchrows=[dict(CTX), dict(CTX), dict(CTX)])  # 初载/中检/发布前终检
    m.on("WHERE id=%s AND worker_id=%s AND status='RUNNING'", 1)  # heartbeat续租成功
    m._tx_rowcounts = [[1, 1, 1]]

    async def fake_parse(version_id, oss_key, oss_store=None):
        return {"version_id": version_id, "parsed_key": "parsed/v1/document.json"}
    monkeypatch.setattr("apps.worker.ingestion_core.parse_document_from_oss", fake_parse)
    monkeypatch.setattr("apps.worker.ingestion_core.index_chunks_to_qdrant", _noop_index)  # 索引内部另有专项测试

    w = _worker(m)
    outcome = await w.process_job({"id": "j1", "version_id": "v1", "attempts": 1})
    assert outcome == "SUCCESS"
    tx = m.transactions[-1]
    assert "SET status='INDEXED' WHERE id=%s" in tx[0]
    assert "SET d.active_version_id=%s" in tx[1] and "v.status IN ('INDEXED','READY')" in tx[1]
    assert "d.deleted_at IS NULL" in tx[1], "已删文档不得切换指针"
    assert "status='SUCCESS'" in tx[2] and "worker_id=%s" in tx[2], "job SUCCESS必须fenced到认领worker"
    assert no_cache_invalidate == ["default"], "成功发布后失效租户查询缓存"


@pytest.mark.asyncio
async def test_worker_transient_failure_schedules_backoff(monkeypatch):
    """暂时失败→退避回PENDING(attempts未超限), 不置终态."""
    m = FakeWMySQL(fetchrows=[dict(CTX)])
    m.on("WHERE id=%s AND worker_id=%s AND status='RUNNING'", 1)

    async def fake_parse(version_id, oss_key, oss_store=None):
        raise RuntimeError("embedding endpoint 503")
    monkeypatch.setattr("apps.worker.ingestion_core.parse_document_from_oss", fake_parse)

    w = _worker(m)
    outcome = await w.process_job({"id": "j1", "version_id": "v1", "attempts": 1})
    assert outcome == "RETRY_SCHEDULED"
    retry_sql = next(s for s in m.executes if "status='PENDING'" in s and "next_run_at" in s)
    assert "WHERE id=%s AND worker_id=%s AND status='RUNNING'" in retry_sql, "退避必须fenced"
    assert not any("status='FAILED'" in s for s in m.executes), "未超限不得置终态"


@pytest.mark.asyncio
async def test_worker_final_failure_after_max_attempts(monkeypatch):
    """超过最大尝试→version/job终态FAILED(单事务), 不会无限重试; 失败不得切换active指针."""
    m = FakeWMySQL(fetchrows=[dict(CTX)])

    async def fake_parse(version_id, oss_key, oss_store=None):
        raise RuntimeError("永久性错误: 文档损坏")
    monkeypatch.setattr("apps.worker.ingestion_core.parse_document_from_oss", fake_parse)

    w = _worker(m)  # job_max_attempts=3
    outcome = await w.process_job({"id": "j1", "version_id": "v1", "attempts": 3})
    assert outcome == "FAILED"
    tx = m.transactions[-1]
    assert "status='FAILED'" in tx[0] and "indexing_jobs" in tx[0]
    assert "SET status='FAILED'" in tx[1] and "document_versions" in tx[1]
    assert not any("SET d.active_version_id" in s for s in m.executes), "旧活跃版本保持可检索(失败不切指针)"


@pytest.mark.asyncio
async def test_worker_lease_lost_aborts_without_status_change(monkeypatch):
    """租约被接管(心跳0行)→立即中止, 不写SUCCESS/FAILED(新owner拥有该任务)."""
    m = FakeWMySQL(fetchrows=[dict(CTX)])
    m.on("WHERE id=%s AND worker_id=%s AND status='RUNNING'", 0)  # _ensure_lease续租失败
    w = _worker(m)
    outcome = await w.process_job({"id": "j1", "version_id": "v1", "attempts": 1})
    assert outcome == "LEASE_LOST"
    assert not any("status='SUCCESS'" in s or "status='FAILED'" in s for s in m.executes)


@pytest.mark.asyncio
async def test_worker_cancels_when_document_deleted_before_work(monkeypatch):
    """文档已删→取消: job终态FAILED(cancel文案)+清本version点(迟到的worker不复活数据)."""
    m = FakeWMySQL(fetchrows=[dict(CTX, deleted_at="2026-01-02 00:00:00")])
    w = _worker(m)
    q = w._qdrant
    outcome = await w.process_job({"id": "j1", "version_id": "v1", "attempts": 1})
    assert outcome == "CANCELLED"
    assert any("status='FAILED'" in s for s in m.executes)
    assert q.deleted_versions == ["v1"], "取消必须清掉可能已写的点"
    assert not any("SET d.active_version_id" in s for s in m.executes)


@pytest.mark.asyncio
async def test_publish_race_doc_deleted_cleans_orphan_points(monkeypatch):
    m = FakeWMySQL(fetchrows=[dict(CTX)])
    m.on("WHERE id=%s AND worker_id=%s AND status='RUNNING'", 1)
    m._tx_rowcounts = [[1, 0, 0]]

    async def fake_parse(version_id, oss_key, oss_store=None):
        return {"version_id": version_id, "parsed_key": "parsed/v1/document.json"}
    monkeypatch.setattr("apps.worker.ingestion_core.parse_document_from_oss", fake_parse)
    monkeypatch.setattr("apps.worker.ingestion_core.index_chunks_to_qdrant",
                        _noop_index)

    w = _worker(m)
    outcome = await w.process_job({"id": "j1", "version_id": "v1", "attempts": 1})
    assert outcome == "CANCELLED"
    assert w._qdrant.deleted_versions == ["v1"]


@pytest.mark.asyncio
async def test_publish_race_lease_taken_over_never_touches_data(monkeypatch, no_cache_invalidate):
    """事务竞态: 指针切成功但job守卫0行(租约被接管)→绝不删数据(会清掉新owner刚写的)."""
    m = FakeWMySQL(fetchrows=[dict(CTX), dict(CTX), dict(CTX)])  # 初载/中检/发布前终检
    m.on("WHERE id=%s AND worker_id=%s AND status='RUNNING'", 1)
    m._tx_rowcounts = [[1, 1, 0]]

    async def fake_parse(version_id, oss_key, oss_store=None):
        return {"version_id": version_id, "parsed_key": "parsed/v1/document.json"}
    monkeypatch.setattr("apps.worker.ingestion_core.parse_document_from_oss", fake_parse)
    monkeypatch.setattr("apps.worker.ingestion_core.index_chunks_to_qdrant", _noop_index)

    w = _worker(m)
    outcome = await w.process_job({"id": "j1", "version_id": "v1", "attempts": 1})
    assert outcome == "LEASE_LOST"
    assert w._qdrant.deleted_versions == [], "接管竞态下不得清点"
    assert no_cache_invalidate == [], "未完整发布不得失效缓存"


async def _noop_index(*a, **k):
    return {"indexed_count": 0}


# ---------- 3. claim候选: PENDING到期 + 过期租约可接管 ----------


def test_claim_query_includes_expired_leases():
    """崩溃恢复: claim候选必须含RUNNING但租约过期的任务(新worker接管)."""
    from src.storage.repositories import IndexingJobRepository

    m = FakeWMySQL(fetchrows=[{"id": "j1", "version_id": "v1", "attempts": 1}])
    job = asyncio.run(IndexingJobRepository(m).claim_next("worker-x", 600))
    assert job is not None and job["version_id"] == "v1"
    claim_sql = next(s for s in m.executes if "UPDATE indexing_jobs" in s)
    assert "status='PENDING'" in claim_sql
    assert "status='RUNNING'" in claim_sql and "lease_expires_at < NOW()" in claim_sql, \
        "过期租约必须可被重新认领(崩溃恢复)"
    assert "attempts=attempts+1" in claim_sql
    assert any("WHERE worker_id=%s AND status='RUNNING'" in s for s in m.fetchrow_sqls), \
        "认领后按worker_id取回任务行"
    # 无可认领任务: claim UPDATE 0行 → 不再取行
    m2 = FakeWMySQL()
    m2.on("WHERE id = (SELECT id FROM", 0)
    assert asyncio.run(IndexingJobRepository(m2).claim_next("worker-x", 600)) is None


# ---------- 4. 手动重试入口 ----------


@pytest.mark.asyncio
async def test_retry_endpoint_resets_failed_job():
    from apps.api.documents import retry_document

    m = FakeWMySQL(fetchrows=[{"kb_id": "kb1", "deleted_at": None},          # find_for_delete
                              {"id": "kb1", "tenant_id": "default", "name": "x", "status": "ACTIVE",  # kb get
                               "owner_id": "user_a", "deleted_at": None, "deleted_by": None,
                               "created_at": "2026-01-01"}],
                   fetch=[[{"id": "v1"}]])  # get_ids
    m._fetchrows.append({"id": "j1", "version_id": "v1", "status": "FAILED"})  # get_for_version
    r = await retry_document("doc1", {"user_id": "user_a", "tenant_id": "default"}, m)
    assert r["status"] == "PENDING" and r["retried_jobs"] == 1
    assert any("status='PENDING', attempts=0" in s for s in m.executes), "重试必须attempts清零"


@pytest.mark.asyncio
async def test_retry_endpoint_rejects_public_kb():
    from apps.api.documents import retry_document

    m = FakeWMySQL(fetchrows=[{"kb_id": "public_kb", "deleted_at": None},
                              {"id": "public_kb", "tenant_id": "default", "name": "x", "status": "ACTIVE",
                               "owner_id": None, "deleted_at": None, "deleted_by": None,
                               "created_at": "2026-01-01"}])
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as ei:
        await retry_document("doc1", {"user_id": "user_b", "tenant_id": "default"}, m)
    assert ei.value.status_code == 403


@pytest.mark.asyncio
async def test_retry_endpoint_409_when_no_failed_job():
    from apps.api.documents import retry_document

    m = FakeWMySQL(fetchrows=[{"kb_id": "kb1", "deleted_at": None},
                              {"id": "kb1", "tenant_id": "default", "name": "x", "status": "ACTIVE",
                               "owner_id": "user_a", "deleted_at": None, "deleted_by": None,
                               "created_at": "2026-01-01"}],
                   fetch=[[{"id": "v1"}]])
    m._fetchrows.append({"id": "j1", "version_id": "v1", "status": "SUCCESS"})  # 无FAILED任务
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as ei:
        await retry_document("doc1", {"user_id": "user_a", "tenant_id": "default"}, m)
    assert ei.value.status_code == 409


# ---------- 5. API不再进程内执行入库 ----------


def test_confirm_route_does_not_run_ingestion_inline():
    """WP-03边界: API confirm只落PENDING任务, 不得进程内执行入库(独立worker是唯一执行者)."""
    from pathlib import Path

    src = (Path(__file__).resolve().parents[2] / "apps" / "api" / "documents.py").read_text(encoding="utf-8")
    assert "add_task" not in src, "confirm路由不得用进程内后台任务执行入库(交给独立worker)"
    assert "from apps.worker.ingestion import" not in src
