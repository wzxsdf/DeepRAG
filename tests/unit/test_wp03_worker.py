"""WP-03/FIX-03: 持久化入库worker — fenced发布/取消所有权/租约心跳/幂等重试/写循环中止.

调度语义=at-least-once + 幂等执行: 崩溃后过期租约可被重新认领; 重放靠确定性ID+写前清理收敛.
本文件是**离线局部单测**(假MySQL按SQL片段/出队序列脚本化, 只验证编排逻辑与SQL形状);
并发互斥/双owner发布/真实SQL正确性的验收证据在 tests/integration/test_worker_fencing_real_mysql.py
(真实MySQL 8.0直连, 非fake) — 20261223验收已证明脚本化fake会掩盖真实SQL错误, 勿再以其为唯一依据."""

import asyncio
import json
from types import SimpleNamespace

import pytest

from apps.worker.ingestion_core import deterministic_id, index_chunks_to_qdrant, split_parent_child
from apps.worker.runner import IngestionWorker

# ---------- fakes ----------


class FakeWConn:
    """dedicated_conn()会话返回的连接假对象: 与FakeWMySQL共享脚本队列/执行日志."""

    def __init__(self, store: "FakeWMySQL"):
        self._store = store

    async def fetchrow(self, sql, *args):
        self._store.fetchrow_sqls.append(sql)
        return self._store._fetchrows.pop(0) if self._store._fetchrows else None

    async def fetch(self, sql, *args):
        return self._store._fetch.pop(0) if self._store._fetch else []

    async def execute(self, sql, *args):
        self._store.executes.append(sql)
        self._store.executed_args.append(args)
        for part, rc in self._store._rowcounts.items():
            if part in sql:
                return rc
        return 1

    async def begin(self):
        self._store.begins += 1

    async def commit(self):
        self._store.commits += 1

    async def rollback(self):
        self._store.rollbacks += 1


class FakeWMySQL:
    """按SQL片段脚本化rowcount的假MySQL; fetchrow按出队序列应答(FIX-03: fencing靠SELECT FOR UPDATE
    判定归属, 队列行就是判定结果). dedicated_conn()自任会话连接(编排单测; 真实SQL行为由集成测试证明)."""

    def __init__(self, fetchrows=None, fetch=None, rowcounts=None):
        self._fetchrows = list(fetchrows or [])
        self._fetch = list(fetch or [])
        self._rowcounts = rowcounts or {}      # SQL子串 → rowcount(顺序匹配, 先注册先命中)
        self.executes: list[str] = []
        self.executed_args: list[tuple] = []
        self.fetchrow_sqls: list[str] = []
        self.begins = self.commits = self.rollbacks = 0

    def on(self, sql_part: str, rowcount: int):
        self._rowcounts[sql_part] = rowcount
        return self

    def dedicated_conn(self):
        import contextlib

        @contextlib.asynccontextmanager
        async def _session():
            yield FakeWConn(self)
        return _session()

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
        self.executes.extend(s for s, _ in queries)
        return [1] * len(queries)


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

    async def inspect(self, key):
        # FIX-04: process_job解析前重验(inspect) — 单测给PDF合法罐头(size/sha校验因ctx缺列而跳过)
        from types import SimpleNamespace
        return SimpleNamespace(size=1, sha256="f" * 64, head=b"%PDF-1.4 unit")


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


@pytest.mark.asyncio
async def test_index_write_aborts_midway_when_lease_lost():
    """FIX-03: should_abort(心跳租约丢失标志)在写循环批次间命中 → LeaseLostError, 不得upsert任何点."""
    oss = FakeOss({"parsed/v1/document.json": PARSED.encode()})
    q = FakeQdrant()
    s = _fake_settings()
    calls = {"n": 0}

    def abort_after_clear():  # 清理旧attempt后第一次_fence命中 → 中止
        calls["n"] += 1
        return calls["n"] > 1

    async def fake_embed(texts):
        return [[0.1] for _ in texts]

    from apps.worker.errors import LeaseLostError
    with pytest.raises(LeaseLostError, match="租约被接管"):
        await index_chunks_to_qdrant("v1", "parsed/v1/document.json", kb_id="kb1", document_id="doc1",
                                     tenant_id="default", oss_store=oss, qdrant=q,
                                     mysql=FakeWMySQL(fetch=[[], []]), settings=s,
                                     embedder=fake_embed, should_abort=abort_after_clear)
    assert q.upserts == [], "租约丢失后不得写入任何点"


# ---------- 2. worker编排: fenced发布/取消所有权/重试/租约 ----------


CTX = {"oss_key": "raw/v1/v1.pdf", "document_id": "doc1", "kb_id": "kb1",
       "deleted_at": None, "tenant_id": "default"}


def _owned_row(job_id="j1", worker_id="w1"):
    import datetime
    return {"status": "RUNNING", "worker_id": worker_id,
            "lease_expires_at": datetime.datetime(2026, 1, 2, 0, 0, 0),
            "db_now": datetime.datetime(2026, 1, 1, 0, 0, 0)}


def _worker(mysql, worker_id="w1", **kw):
    w = IngestionWorker(settings=_fake_settings(**kw), mysql=mysql,
                        qdrant=FakeQdrant(), oss=FakeOss({"parsed/v1/document.json": PARSED.encode()}))
    w.worker_id = worker_id
    return w


def _happy_hb_row():
    return {"id": "j1"}  # heartbeat的FOR UPDATE命中行


async def fake_parse_ok(version_id, oss_key, oss_store=None):
    return {"version_id": version_id, "parsed_key": "parsed/v1/document.json"}


async def _noop_index(*a, **k):
    return {"indexed_count": 0}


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
    """正常入队→处理→SUCCESS: 发布必须先证明发布权(SELECT FOR UPDATE归属判定)再单事务写三张表."""
    m = FakeWMySQL(fetchrows=[
        dict(CTX),        # 初载context
        _happy_hb_row(),  # _ensure_lease #1
        dict(CTX),        # 中检context
        _happy_hb_row(),  # _ensure_lease #2
        _happy_hb_row(),  # _ensure_lease #3
        dict(CTX),        # 发布前终检context
        _owned_row(),     # 发布: job行归属判定(FOR UPDATE) → 本worker所有
        {"deleted_at": None},  # 发布: doc行未删
    ])
    monkeypatch.setattr("apps.worker.ingestion_core.parse_document_from_oss", fake_parse_ok)
    monkeypatch.setattr("apps.worker.ingestion_core.index_chunks_to_qdrant", _noop_index)

    w = _worker(m)
    outcome = await w.process_job({"id": "j1", "version_id": "v1", "attempts": 1})
    assert outcome == "SUCCESS"
    assert any("FOR UPDATE" in s for s in m.fetchrow_sqls), "发布权必须显式SELECT FOR UPDATE证明"
    assert any("SET status='INDEXED' WHERE id=%s" in s for s in m.executes)
    assert any("SET active_version_id=%s" in s for s in m.executes)
    success_sql = next(s for s in m.executes if "status='SUCCESS'" in s)
    assert "WHERE id=%s" in success_sql and "worker_id=%s" not in success_sql, \
        "FIX-03: SUCCESS写在显式归属判定之后, UPDATE本身不再依赖rowcount守卫"
    assert m.commits >= 1, "发布事务必须提交"
    assert no_cache_invalidate == ["default"], "成功发布后失效租户查询缓存"


@pytest.mark.asyncio
async def test_worker_transient_failure_schedules_backoff(monkeypatch):
    """暂时失败→退避回PENDING(attempts未超限), 不置终态; 退避UPDATE必须fenced到本worker."""
    m = FakeWMySQL(fetchrows=[dict(CTX), _happy_hb_row()])
    m.on("WHERE id=%s AND worker_id=%s AND status='RUNNING'", 1)  # schedule_retry guard命中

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
async def test_worker_final_failure_after_max_attempts_fenced(monkeypatch):
    """超过最大尝试→fenced终态: 显式归属判定后 job FAILED+version FAILED; 失败不得切换active指针."""
    m = FakeWMySQL(fetchrows=[dict(CTX), _happy_hb_row(), _owned_row()])  # ctx/hb/终态归属判定

    async def fake_parse(version_id, oss_key, oss_store=None):
        raise RuntimeError("永久性错误: 文档损坏")
    monkeypatch.setattr("apps.worker.ingestion_core.parse_document_from_oss", fake_parse)

    w = _worker(m)  # job_max_attempts=3
    outcome = await w.process_job({"id": "j1", "version_id": "v1", "attempts": 3})
    assert outcome == "FAILED"
    failed_job_sql = next(s for s in m.executes if "indexing_jobs" in s and "status='FAILED'" in s)
    assert "WHERE id=%s" in failed_job_sql
    assert any("UPDATE document_versions SET status='FAILED' WHERE id=%s" in s for s in m.executes)
    assert not any("active_version_id" in s for s in m.executes), "旧活跃版本保持可检索(失败不切指针)"


@pytest.mark.asyncio
async def test_worker_retry_skips_version_update_when_taken_over(monkeypatch):
    """FIX-03: 退避guard 0行(已被接管)→LEASE_LOST且绝不再无条件改version(会干扰新owner)."""
    m = FakeWMySQL(fetchrows=[dict(CTX), _happy_hb_row()])
    m.on("WHERE id=%s AND worker_id=%s AND status='RUNNING'", 0)  # schedule_retry guard未命中

    async def fake_parse(version_id, oss_key, oss_store=None):
        raise RuntimeError("embedding endpoint 503")
    monkeypatch.setattr("apps.worker.ingestion_core.parse_document_from_oss", fake_parse)

    w = _worker(m)
    outcome = await w.process_job({"id": "j1", "version_id": "v1", "attempts": 1})
    assert outcome == "LEASE_LOST"
    assert not any("UPDATE document_versions" in s and "'PENDING'" in s for s in m.executes), \
        "接管后不得把version改成PENDING(新owner正在处理)"


@pytest.mark.asyncio
async def test_worker_lease_lost_aborts_without_status_change(monkeypatch):
    """租约被接管(心跳归属判定False)→立即中止, 不写SUCCESS/FAILED/CANCELLED(新owner拥有该任务)."""
    m = FakeWMySQL(fetchrows=[dict(CTX), None])  # 初载ctx; 心跳FOR UPDATE无行=已归他人
    w = _worker(m)
    outcome = await w.process_job({"id": "j1", "version_id": "v1", "attempts": 1})
    assert outcome == "LEASE_LOST"
    assert not any("status='SUCCESS'" in s or "status='FAILED'" in s or "status='CANCELLED'" in s
                   for s in m.executes)


@pytest.mark.asyncio
async def test_worker_cancels_when_document_deleted_before_work(monkeypatch):
    """文档已删→取消: 先原子取得取消所有权(仍归属本worker)→置CANCELLED→才清本version点."""
    m = FakeWMySQL(fetchrows=[dict(CTX, deleted_at="2026-01-02 00:00:00"),  # 初载: 已删
                              _owned_row()])  # 取消所有权判定: 本worker所有
    w = _worker(m)
    q = w._qdrant
    outcome = await w.process_job({"id": "j1", "version_id": "v1", "attempts": 1})
    assert outcome == "CANCELLED"
    cancel_sql = next(s for s in m.executes if "status='CANCELLED'" in s)
    assert "WHERE id=%s" in cancel_sql
    assert q.deleted_versions == ["v1"], "取消必须清掉可能已写的点"
    assert not any("active_version_id" in s for s in m.executes)


@pytest.mark.asyncio
async def test_cancel_skips_cleanup_when_job_taken_over(monkeypatch):
    """FIX-03: 取消所有权判定False(已SUCCESS/被接管)→绝不清点(旧实现曾删光SUCCESS版本chunks)."""
    m = FakeWMySQL(fetchrows=[dict(CTX, deleted_at="2026-01-02 00:00:00"),  # 初载: 已删
                              {"status": "SUCCESS", "worker_id": None,
                               "lease_expires_at": None, "db_now": None}])  # 已被别人发布成功
    w = _worker(m)
    outcome = await w.process_job({"id": "j1", "version_id": "v1", "attempts": 1})
    assert outcome == "LEASE_LOST"
    assert w._qdrant.deleted_versions == [], "SUCCESS任务不得被迟到owner清点"


@pytest.mark.asyncio
async def test_publish_lease_lost_rolls_back_never_touches_data(monkeypatch, no_cache_invalidate):
    """发布权判定False(租约被接管)→LEASE_LOST回滚: 不写INDEXED/指针/SUCCESS, 不清点, 不失效缓存."""
    m = FakeWMySQL(fetchrows=[
        dict(CTX), _happy_hb_row(), dict(CTX), _happy_hb_row(), _happy_hb_row(), dict(CTX),
        {"status": "RUNNING", "worker_id": "worker-B",  # 已被B接管
         "lease_expires_at": __import__("datetime").datetime(2026, 1, 2),
         "db_now": __import__("datetime").datetime(2026, 1, 1)},
    ])
    monkeypatch.setattr("apps.worker.ingestion_core.parse_document_from_oss", fake_parse_ok)
    monkeypatch.setattr("apps.worker.ingestion_core.index_chunks_to_qdrant", _noop_index)

    w = _worker(m)
    outcome = await w.process_job({"id": "j1", "version_id": "v1", "attempts": 1})
    assert outcome == "LEASE_LOST"
    assert not any("SET status='INDEXED'" in s or "active_version_id" in s or "status='SUCCESS'" in s
                   for s in m.executes), "发布权失败后不得写任何数据"
    assert w._qdrant.deleted_versions == [], "不得清点(新owner刚写的数据会被清掉)"
    assert no_cache_invalidate == [], "未完整发布不得失效缓存"


@pytest.mark.asyncio
async def test_publish_doc_deleted_race_cleans_orphans_with_ownership(monkeypatch):
    """发布竞态窗口文档被删(仍持有效租约)→DOC_DELETED→走所有权保护的取消+清点."""
    m = FakeWMySQL(fetchrows=[
        dict(CTX), _happy_hb_row(), dict(CTX), _happy_hb_row(), _happy_hb_row(), dict(CTX),
        _owned_row(),                    # 发布: job归属判定通过
        {"deleted_at": "2026-01-02"},    # 发布: doc已删(竞态窗口)
        _owned_row(),                    # 取消: 所有权判定通过
    ])
    monkeypatch.setattr("apps.worker.ingestion_core.parse_document_from_oss", fake_parse_ok)
    monkeypatch.setattr("apps.worker.ingestion_core.index_chunks_to_qdrant", _noop_index)

    w = _worker(m)
    outcome = await w.process_job({"id": "j1", "version_id": "v1", "attempts": 1})
    assert outcome == "CANCELLED"
    assert w._qdrant.deleted_versions == ["v1"], "孤儿点必须清掉"


# ---------- 3. claim: SKIP LOCKED事务 + 按主键取回精确行 ----------


def test_claim_query_skip_locked_and_returns_claimed_row():
    """FIX-03: 认领=事务内FOR UPDATE SKIP LOCKED取id→按id更新→按主键取回; NULL租约视为过期."""
    from src.storage.repositories import IndexingJobRepository

    m = FakeWMySQL(fetchrows=[{"id": "j1"},                       # 候选行(FOR UPDATE SKIP LOCKED)
                              {"id": "j1", "version_id": "v1", "attempts": 1}])  # 按PK取回
    job = asyncio.run(IndexingJobRepository(m).claim_next("worker-x", 600))
    assert job is not None and job["id"] == "j1" and job["version_id"] == "v1"
    candidate_sql = next(s for s in m.fetchrow_sqls if "SKIP LOCKED" in s)
    assert "FOR UPDATE SKIP LOCKED" in candidate_sql, "认领必须行锁跳锁等待(真互斥)"
    assert "lease_expires_at IS NULL OR lease_expires_at < NOW()" in candidate_sql, \
        "NULL租约必须视为过期(迁移002回收之外的第二道保险)"
    claim_sql = next(s for s in m.executes if "UPDATE indexing_jobs" in s)
    assert "attempts=attempts+1" in claim_sql and "WHERE id=%s" in claim_sql, "按精确id更新"
    assert any("SELECT * FROM indexing_jobs WHERE id=%s" in s for s in m.fetchrow_sqls), \
        "按主键取回被认领的精确任务(不再按worker_id猜行)"
    assert m.commits == 1 and m.rollbacks == 0
    # 无可认领任务: 候选SELECT空 → rollback空事务 → None
    m2 = FakeWMySQL(fetchrows=[None])
    assert asyncio.run(IndexingJobRepository(m2).claim_next("worker-x", 600)) is None
    assert m2.rollbacks == 1


def test_try_mark_cancelled_ownership_gate():
    """取消所有权: 归属判定通过→置CANCELLED返回True; 已终态→False且无UPDATE."""
    from src.storage.repositories import IndexingJobRepository

    m = FakeWMySQL(fetchrows=[_owned_row()])
    assert asyncio.run(IndexingJobRepository(m).try_mark_cancelled("j1", "w1")) is True
    assert any("status='CANCELLED'" in s for s in m.executes)
    m2 = FakeWMySQL(fetchrows=[{"status": "SUCCESS", "worker_id": None,
                                "lease_expires_at": None, "db_now": None}])
    assert asyncio.run(IndexingJobRepository(m2).try_mark_cancelled("j1", "w1")) is False
    assert not any("status='CANCELLED'" in s for s in m2.executes), "已终态不得再改/清理"


def test_heartbeat_ownership_via_select_for_update():
    """FIX-03: 续租=事务内显式归属判定(同秒重租rowcount不再误判); False=已归他人."""
    from src.storage.repositories import IndexingJobRepository

    m = FakeWMySQL(fetchrows=[{"id": "j1"}])
    assert asyncio.run(IndexingJobRepository(m).heartbeat("j1", "w1", 600)) is True
    hb_sql = next(s for s in m.fetchrow_sqls if "FOR UPDATE" in s)
    assert "worker_id=%s" in hb_sql and "lease_expires_at > NOW()" in hb_sql
    m2 = FakeWMySQL(fetchrows=[None])
    assert asyncio.run(IndexingJobRepository(m2).heartbeat("j1", "w1", 600)) is False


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
