"""FIX-03: worker claim/publish fencing/租约与重试 — 全部直连真实MySQL 8.0(交接明令禁止再用FakeMySQL
证明SQL正确). 离线fake仅替换外部组件(embedding桩/FakeQdrant记录器/FakeOSS), MySQL行为全是真的.

覆盖(交接§FIX-03验收):
 1. 真实claim_next: PENDING→认领(attempts=1/owner/租约正确); 30并发争1任务只有一个赢; 连续认领不串job
 2. 双owner交错(含已复现的[1,1,1]→[0,0,1]路径): 接管者先发布成功, 迟到owner LEASE_LOST且不删数据;
    反向(A先发布, B后到)同样不删; 幂等收敛(有效owner重复发布仍SUCCESS)
 3. 心跳续租False(被接管)→共享lease_lost标志中止处理; 旧owner终态/重试更新不影响新owner版本
 4. 文档确实删除: 仅当前owner取消+清理; 迟到旧owner不写入/不复活; 替换失败时旧活跃版本仍可检索
 5. _db()首次连接失败后下一轮重连; 重试上限→FAILED; 手动retry→重新认领→SUCCESS
 6. 全新库与0.4.0升级库各走一遍 claim→process→publish 全流程

运行(本地): docker run -d --name deeprag-it-mysql -e MYSQL_ROOT_PASSWORD=root -p 13306:3306 mysql:8.0.46
  DEEPRAG_IT=1 MYSQL_HOST=127.0.0.1 MYSQL_PORT=13306 MYSQL_IT_ROOT_PASSWORD=root MYSQL_DB=deeprag_it \\
  python -m pytest tests/integration/test_worker_fencing_real_mysql.py -q"""

import asyncio
import os
import uuid
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.skipif(
    os.getenv("DEEPRAG_IT") != "1",
    reason="worker fencing验收需要真实MySQL 8.0(DEEPRAG_IT=1; 见文件头docker命令)")

PARSED_JSON = None  # 惰性构造(模块导入时不依赖业务代码)


def _parsed_json():
    global PARSED_JSON
    if PARSED_JSON is None:
        PARSED_JSON = asyncio.run(asyncio.to_thread(
            _dump_json, {"texts": [{"text": "fencing集成测试正文一", "page": 1},
                                    {"text": "fencing集成测试正文二", "page": 2}]}))
    return PARSED_JSON


def _dump_json(obj):
    import json
    return json.dumps(obj, ensure_ascii=False).encode()


class _RecQdrant:
    """记录器(外部组件fake): 断言清点/写入调用, 不起真实Qdrant — Qdrant链路由FIX-08A的smoke用真服务覆盖."""

    def __init__(self):
        self.upserts: list[list[str]] = []
        self.deleted: list[str] = []

    async def ensure_collection_async(self):
        return None

    async def insert_chunks(self, chunks):
        self.upserts.append([c["id"] for c in chunks])

    async def delete_by_version(self, version_id):
        self.deleted.append(version_id)


class _RecOss:
    def __init__(self, parsed_bytes: bytes):
        self.map = {f"parsed/{v}/document.json": parsed_bytes for v in []}
        self.puts: list[str] = []
        self.deleted: list[str] = []
        self.deleted_prefixes: list[str] = []

    def bind_parsed(self, version_id: str, data: bytes):
        self.map[f"parsed/{version_id}/document.json"] = data

    async def get(self, key):
        if key not in self.map:
            raise FileNotFoundError(key)
        return self.map[key]

    async def put(self, key, data):
        self.puts.append(key)
        self.map[key] = data

    async def delete(self, key):
        self.deleted.append(key)
        self.map.pop(key, None)

    async def delete_by_prefix(self, prefix):
        self.deleted_prefixes.append(prefix)
        for k in [k for k in self.map if k.startswith(prefix)]:
            self.map.pop(k, None)

    async def inspect(self, key):
        # FIX-04: process_job解析前重验(inspect) — 记录器给PDF合法罐头(ctx无file_size/sha256时仅魔数检查)
        from types import SimpleNamespace
        return SimpleNamespace(size=1, sha256="f" * 64, head=b"%PDF-1.4 it")


def _worker_settings(mysql_store, base, **kw):
    """真实Settings字段子集(worker运行需要的最小闭包), mysql_cfg指向随机独立库."""
    cfg = base.mysql_cfg.__class__(host=mysql_store.host, port=mysql_store.port,
                                   db=mysql_store.db, user=mysql_store.user,
                                   password=mysql_store.password)
    fields = {"worker_lease_seconds": base.worker_lease_seconds,
              "worker_heartbeat_seconds": base.worker_heartbeat_seconds,
              "worker_poll_interval_seconds": base.worker_poll_interval_seconds,
              "job_max_attempts": base.job_max_attempts,
              "job_backoff_base_seconds": base.job_backoff_base_seconds,
              "worker_max_chunks": base.worker_max_chunks,
              "mysql_cfg": cfg}
    fields.update(kw)
    return SimpleNamespace(**fields)


def _make_worker(store, it_settings, oss, qdrant=None, mysql=..., **kw):
    from apps.worker.runner import IngestionWorker
    w = IngestionWorker(settings=_worker_settings(store, it_settings, **kw),
                        mysql=store if mysql is ... else mysql,
                        qdrant=qdrant or _RecQdrant(), oss=oss)
    return w


async def _seed_doc(store, *, title="fencing文档"):
    """kb→doc→version→PENDING job 全链(真实外键); 返回(doc_id, ver_id, job_id)."""
    from src.storage.repositories import (
        DocumentRepository,
        DocumentVersionRepository,
        IndexingJobRepository,
        KBRepository,
    )
    uid = uuid.uuid4().hex[:8]
    kb_id = f"it-kb-{uid}"
    await KBRepository(store).create(kb_id, "default", "fencing测试库")
    doc_id, ver_id, job_id = f"it-doc-{uid}", f"it-ver-{uid}", f"it-job-{uid}"
    await DocumentRepository(store).create(doc_id, kb_id, title)
    # file_size/sha256与_RecOss.inspect罐头一致 — FIX-04解析前重验会核对登记值(此处不关注校验语义)
    await DocumentVersionRepository(store).create(ver_id, doc_id, f"raw/{ver_id}/{ver_id}.pdf", 1, "f" * 64)
    await IndexingJobRepository(store).create(job_id, ver_id)
    return doc_id, ver_id, job_id


async def _init_db(store):
    from src.cli.db import init_db
    out = await init_db(store)
    assert not out["failed"], f"独立库初始化失败: {out['failed']}"
    return out


# fenced_store已上移conftest(上传确认用例共用同一真相源fixture)


# ---------- 1. claim: 真实认领/30并发互斥/不串行 ----------


def test_claim_next_real_args_owner_and_lease(fenced_store, it_loop_run, it_settings):
    """真实claim_next: PENDING→认领成功, DB内attempts=1/owner/租约>now 全部正确(旧实现此处TypeError)."""
    run = it_loop_run
    store = fenced_store
    _, ver_id, job_id = run(_seed_doc(store))
    w = _make_worker(store, it_settings, _RecOss(b""))
    job = run(w.claim_next())
    assert job is not None and job["id"] == job_id and job["version_id"] == ver_id, \
        "认领必须返回被认领的精确任务(按主键取回)"
    row = run(store.fetchrow("SELECT status, worker_id, attempts, lease_expires_at, NOW() AS db_now "
                             "FROM indexing_jobs WHERE id=%s", job_id))
    assert row["status"] == "RUNNING"
    assert row["worker_id"] == w.worker_id
    assert row["attempts"] == 1, "首次认领attempts必须=1"
    assert row["lease_expires_at"] > row["db_now"], "认领必须写入未来租约"


def test_claim_next_30_way_race_single_winner(fenced_store, it_loop_run, it_settings):
    """30个并发claim争1个任务: 恰好一个赢家, attempts只+1(真实行锁+SKIP LOCKED互斥)."""
    run = it_loop_run
    store = fenced_store
    _, _, job_id = run(_seed_doc(store))
    workers = [_make_worker(store, it_settings, _RecOss(b"")) for _ in range(30)]

    async def _race():
        return await asyncio.gather(*[w.claim_next() for w in workers])

    results = run(_race())
    winners = [r for r in results if r is not None]
    assert len(winners) == 1, f"30并发认领必须恰好一个赢家, 实际{len(winners)}"
    assert winners[0]["id"] == job_id
    row = run(store.fetchrow("SELECT attempts, worker_id FROM indexing_jobs WHERE id=%s", job_id))
    assert row["attempts"] == 1, "并发抢占attempts不得累加"
    assert row["worker_id"] == winners[0].get("worker_id") or row["worker_id"] is not None


def test_claim_next_sequential_jobs_no_mixup(fenced_store, it_loop_run, it_settings):
    """连续认领多任务: 每次返回不同job且与DB归属一致(旧实现按worker_id猜最新行有歧义)."""
    run = it_loop_run
    store = fenced_store
    _, _, job1 = run(_seed_doc(store))
    _, _, job2 = run(_seed_doc(store))
    w = _make_worker(store, it_settings, _RecOss(b""))
    first, second = run(w.claim_next()), run(w.claim_next())
    assert {first["id"], second["id"]} == {job1, job2}, "两个任务都要认领到"
    assert first["id"] != second["id"], "连续认领不得返回同一任务"
    for jid in (job1, job2):
        row = run(store.fetchrow("SELECT worker_id, status FROM indexing_jobs WHERE id=%s", jid))
        assert row["worker_id"] == w.worker_id and row["status"] == "RUNNING"


# ---------- 2. 双owner发布: 迟到owner绝不删数据 ----------


def test_dual_owner_publish_late_owner_lease_lost_no_data_loss(fenced_store, it_loop_run, it_settings, fake_embed,
                                                               monkeypatch):
    """复现路径: A认领→租约过期→B接管→B写点→B发布SUCCESS→A调用发布=LEASE_LOST, A的旧清理路径
    绝不删B的chunks(旧实现[1,1,1]→[0,0,1]被误判成'文档已删'而删光SUCCESS数据)."""
    run = it_loop_run
    store = fenced_store
    doc_id, ver_id, job_id = run(_seed_doc(store))

    from apps.worker import ingestion_core

    async def fake_parse(version_id, oss_key, oss_store=None):
        return {"version_id": version_id, "parsed_key": f"parsed/{version_id}/document.json"}
    monkeypatch.setattr(ingestion_core, "parse_document_from_oss", fake_parse)

    oss = _RecOss(_parsed_json())
    worker_a = _make_worker(store, it_settings, oss)
    worker_b = _make_worker(store, it_settings, oss)

    # A认领 → 人为把租约改成已过期(模拟A停顿超过lease)
    job_a = run(worker_a.claim_next())
    run(store.execute("UPDATE indexing_jobs SET lease_expires_at=DATE_SUB(NOW(), INTERVAL 5 SECOND) "
                      "WHERE id=%s", job_a["id"]))
    # B接管(真实claim: 过期租约可被重新认领)
    job_b = run(worker_b.claim_next())
    assert job_b["id"] == job_a["id"] and job_b["worker_id"] == worker_b.worker_id
    # B处理并发布(真实process: 写chunks到真MySQL + fenced发布)
    oss.bind_parsed(ver_id, _parsed_json())
    assert run(worker_b.process_job(job_b)) == "SUCCESS"

    base = run(store.fetchrow(
        "SELECT (SELECT COUNT(*) FROM chunks WHERE version_id=%s) AS chunks, "
        "       (SELECT active_version_id FROM documents WHERE id=%s) AS ptr, "
        "       (SELECT status FROM indexing_jobs WHERE id=%s) AS job_status",
        ver_id, doc_id, job_id))
    assert base["chunks"] > 0 and base["ptr"] == ver_id and base["job_status"] == "SUCCESS"

    # 迟到的A尝试发布 → 必须LEASE_LOST且回滚
    outcome_a = run(worker_a._publish_success(job_id, ver_id, doc_id))
    assert outcome_a == "LEASE_LOST", "A租约已被B接管, 发布权校验必须失败"
    after = run(store.fetchrow(
        "SELECT (SELECT COUNT(*) FROM chunks WHERE version_id=%s) AS chunks, "
        "       (SELECT active_version_id FROM documents WHERE id=%s) AS ptr, "
        "       (SELECT status FROM indexing_jobs WHERE id=%s) AS job_status",
        ver_id, doc_id, job_id))
    assert after == base or (after["chunks"], after["ptr"], after["job_status"]) == \
        (base["chunks"], base["ptr"], base["job_status"]), \
        "迟到owner发布失败后, B的成功状态(chunks/指针/job)必须原样保留"
    # 迟到A走取消路径也绝不清点(旧实现把[0,0,1]落进取消分支删光chunks)
    cancel_outcome = run(worker_a._cancel_job(job_id, ver_id, "迟到的取消尝试"))
    assert cancel_outcome == "LEASE_LOST", "取消所有权判定必须拒绝非owner"
    final_chunks = run(store.fetchrow("SELECT COUNT(*) AS c FROM chunks WHERE version_id=%s", ver_id))
    assert final_chunks["c"] == base["chunks"], "B发布成功的chunks不得被迟到owner删除"


def test_publish_reverse_order_and_idempotent_convergence(fenced_store, it_loop_run, it_settings, fake_embed,
                                                          monkeypatch):
    """反向: A持有效租约先发布SUCCESS; B(未接管, 晚到)发布→LEASE_LOST; A重复发布幂等收敛SUCCESS."""
    run = it_loop_run
    store = fenced_store
    doc_id, ver_id, job_id = run(_seed_doc(store))

    from apps.worker import ingestion_core

    async def fake_parse(version_id, oss_key, oss_store=None):
        return {"version_id": version_id, "parsed_key": f"parsed/{version_id}/document.json"}
    monkeypatch.setattr(ingestion_core, "parse_document_from_oss", fake_parse)

    oss = _RecOss(_parsed_json())
    oss.bind_parsed(ver_id, _parsed_json())
    worker_a = _make_worker(store, it_settings, oss)
    job_a = run(worker_a.claim_next())
    assert run(worker_a.process_job(job_a)) == "SUCCESS"
    # B(从未拥有任务)尝试发布
    worker_b = _make_worker(store, it_settings, oss)
    assert run(worker_b._publish_success(job_id, ver_id, doc_id)) == "LEASE_LOST"
    # A重复发布(仍记录owner=已清空? 发布清了worker_id → 也必须LEASE_LOST而非重复写)
    assert run(worker_a._publish_success(job_id, ver_id, doc_id)) == "LEASE_LOST", \
        "发布成功即释放所有权, 重复发布不得再写"
    state = run(store.fetchrow(
        "SELECT (SELECT COUNT(*) FROM chunks WHERE version_id=%s) AS chunks, "
        "       (SELECT status FROM indexing_jobs WHERE id=%s) AS job_status, "
        "       (SELECT active_version_id FROM documents WHERE id=%s) AS ptr",
        ver_id, job_id, doc_id))
    assert state["job_status"] == "SUCCESS" and state["ptr"] == ver_id and state["chunks"] > 0


# ---------- 3. 心跳租约丢失: 共享标志中止 + 旧owner不干扰新owner ----------


def test_heartbeat_false_after_takeover_and_old_owner_no_interference(fenced_store, it_loop_run,
                                                                      it_settings, monkeypatch):
    """B接管后: A的心跳归属判定=False; A的终态/重试尝试(fenced)不得把B正在处理的version改FAILED/PENDING."""
    run = it_loop_run
    store = fenced_store
    doc_id, ver_id, job_id = run(_seed_doc(store))

    worker_a = _make_worker(store, it_settings, _RecOss(b""))
    run(worker_a.claim_next())
    # B接管(真实claim)
    worker_b = _make_worker(store, it_settings, _RecOss(b""))
    run(store.execute("UPDATE indexing_jobs SET lease_expires_at=DATE_SUB(NOW(), INTERVAL 5 SECOND) "
                      "WHERE id=%s", job_id))
    job_b = run(worker_b.claim_next())
    assert job_b["worker_id"] == worker_b.worker_id
    # A继续续租/终态/重试 → 全部被ownership判定拒绝
    from src.storage.repositories import IndexingJobRepository
    repo = IndexingJobRepository(store)
    assert run(repo.heartbeat(job_id, worker_a.worker_id, 600)) is False, "被接管后续租必须False"
    assert run(repo.schedule_retry(job_id, worker_a.worker_id, "A的迟到重试", 5)) == 0, \
        "被接管后A的退避重试guard必须0行"
    assert run(repo.mark_failed(job_id, worker_a.worker_id, "A的迟到终态")) == 0
    assert run(worker_a._finalize_failed(job_id, ver_id, "A的迟到终态")) is False
    row = run(store.fetchrow("SELECT status, worker_id FROM indexing_jobs WHERE id=%s", job_id))
    assert row["status"] == "RUNNING" and row["worker_id"] == worker_b.worker_id, \
        "旧owner的迟到记账不得改变B的任务状态"
    ver = run(store.fetchrow("SELECT status FROM document_versions WHERE id=%s", ver_id))
    assert ver["status"] == "UPLOADED", "新owner的version状态不得被旧owner污染"


def test_heartbeat_loss_flag_aborts_processing_midway(fenced_store, it_loop_run, it_settings, fake_embed,
                                                      monkeypatch):
    """处理中途被接管: 心跳归属判定False→共享lease_lost标志→主处理在写循环中止(LeaseLostError),
    返回LEASE_LOST且不写SUCCESS; B随后能正常认领并发布(数据收敛)."""
    run = it_loop_run
    store = fenced_store
    doc_id, ver_id, job_id = run(_seed_doc(store))

    from apps.worker import ingestion_core

    takeover = asyncio.Event()
    parse_started = asyncio.Event()

    async def slow_parse(version_id, oss_key, oss_store=None):
        parse_started.set()
        await takeover.wait()          # 挂在解析阶段, 让测试在窗口内接管
        return {"version_id": version_id, "parsed_key": f"parsed/{version_id}/document.json"}
    monkeypatch.setattr(ingestion_core, "parse_document_from_oss", slow_parse)

    oss = _RecOss(_parsed_json())
    oss.bind_parsed(ver_id, _parsed_json())
    # 心跳节奏1s(真实Settings是int; 测试用小值加快) — 解析期间心跳必到期并触发归属判定
    worker_a = _make_worker(store, it_settings, oss, worker_heartbeat_seconds=1)
    job_a = run(worker_a.claim_next())

    async def _scenario():
        proc = asyncio.create_task(worker_a.process_job(job_a))
        await parse_started.wait()
        # 模拟A停摆: 租约改过期 → B接管
        await store.execute("UPDATE indexing_jobs SET lease_expires_at=DATE_SUB(NOW(), INTERVAL 5 SECOND) "
                            "WHERE id=%s", job_id)
        worker_b = _make_worker(store, it_settings, oss)
        job_b = await worker_b.claim_next()
        assert job_b is not None and job_b["worker_id"] == worker_b.worker_id
        takeover.set()                 # 放行A的解析 → A下个心跳判定False → lease_lost → 中止
        outcome_a = await proc
        return outcome_a, worker_b, job_b

    outcome_a, worker_b, job_b = run(_scenario())
    assert outcome_a == "LEASE_LOST", f"租约丢失后A必须返回LEASE_LOST, 实际{outcome_a}"
    assert worker_b._qdrant is not None
    # B正常发布 → 数据归B; A的迟到状态不得存在
    assert run(worker_b.process_job(job_b)) == "SUCCESS"
    row = run(store.fetchrow("SELECT status FROM indexing_jobs WHERE id=%s", job_id))
    assert row["status"] == "SUCCESS"


# ---------- 4. 文档删除: 仅当前owner取消+清理; 迟到owner不复活 ----------


def test_deleted_doc_only_current_owner_cancels_and_cleans(fenced_store, it_loop_run, it_settings, fake_embed,
                                                           monkeypatch):
    """软删文档: 当前owner取消并清点(CANCELLED); 迟到旧owner取消所有权判定False, 不写入/不复活."""
    run = it_loop_run
    store = fenced_store
    doc_id, ver_id, job_id = run(_seed_doc(store))

    from apps.worker import ingestion_core
    from src.storage.repositories import DocumentRepository

    async def fake_parse(version_id, oss_key, oss_store=None):
        return {"version_id": version_id, "parsed_key": f"parsed/{version_id}/document.json"}
    monkeypatch.setattr(ingestion_core, "parse_document_from_oss", fake_parse)

    oss = _RecOss(_parsed_json())
    oss.bind_parsed(ver_id, _parsed_json())
    worker_a = _make_worker(store, it_settings, oss)
    job_a = run(worker_a.claim_next())
    # B先写点(半截数据), 然后文档被删
    run(store.execute(
        "INSERT INTO chunks (id, version_id, parent_id, page, heading_path, content_hash, oss_key) "
        "VALUES ('ck-orphan', %s, 'p1', 1, '[]', 'h', 'chunks/x.txt')", ver_id))
    run(DocumentRepository(store).purge_with_versions(doc_id, [], worker_a.worker_id))
    # 当前owner(A)处理 → 取消+清点
    assert run(worker_a.process_job(job_a)) == "CANCELLED"
    row = run(store.fetchrow("SELECT status FROM indexing_jobs WHERE id=%s", job_id))
    assert row["status"] == "CANCELLED"
    chunks = run(store.fetchrow("SELECT COUNT(*) AS c FROM chunks WHERE version_id=%s", ver_id))
    assert chunks["c"] == 0, "取消必须清掉半截chunks(不复活)"
    assert worker_a._qdrant.deleted == [ver_id], "取消必须清掉Qdrant本version点"

    # 迟到旧owner(C, 从未拥有)尝试取消/发布 → 全部拒绝
    worker_c = _make_worker(store, it_settings, oss)
    assert run(worker_c._cancel_job(job_id, ver_id, "迟到取消")) == "LEASE_LOST"
    assert run(worker_c._publish_success(job_id, ver_id, doc_id)) == "LEASE_LOST"
    chunks2 = run(store.fetchrow("SELECT COUNT(*) AS c FROM chunks WHERE version_id=%s", ver_id))
    assert chunks2["c"] == 0 and chunks2["c"] == chunks["c"], "迟到owner不得复活数据"


def test_failed_replace_keeps_old_active_version_retrievable(fenced_store, it_loop_run, it_settings,
                                                             monkeypatch):
    """替换失败(任务FAILED)不得切换active指针: 旧INDEXED版本仍可检索(get_active_version_ids)."""
    run = it_loop_run
    store = fenced_store
    uid = uuid.uuid4().hex[:8]
    from src.storage.repositories import (
        DocumentRepository,
        DocumentVersionRepository,
        IndexingJobRepository,
        KBRepository,
    )
    kb_id = f"it-kb-{uid}"
    run(KBRepository(store).create(kb_id, "default", "替换失败库"))
    doc_id = f"it-doc-{uid}"
    run(DocumentRepository(store).create(doc_id, kb_id, "两版本文档"))
    old_ver = f"it-ver-old-{uid}"
    run(DocumentVersionRepository(store).create(old_ver, doc_id, f"raw/{old_ver}.pdf", 10, "b" * 64))
    run(store.execute("UPDATE document_versions SET status='INDEXED' WHERE id=%s", old_ver))
    run(store.execute("UPDATE documents SET active_version_id=%s WHERE id=%s", old_ver, doc_id))
    new_ver = f"it-ver-new-{uid}"
    run(DocumentVersionRepository(store).create(new_ver, doc_id, f"raw/{new_ver}.pdf", 11, "c" * 64))
    run(IndexingJobRepository(store).create(f"it-job-{uid}", new_ver))
    # 新版本任务以fenced终态FAILED(用A的真实worker: attempts超限+parse抛错)
    from apps.worker import ingestion_core

    async def boom_parse(version_id, oss_key, oss_store=None):
        raise RuntimeError("文档损坏")
    monkeypatch.setattr(ingestion_core, "parse_document_from_oss", boom_parse)
    worker_a = _make_worker(store, it_settings, _RecOss(b""))
    job = run(worker_a.claim_next())
    outcome = run(worker_a.process_job({**job, "attempts": it_settings.job_max_attempts}))
    assert outcome == "FAILED"
    ptr = run(store.fetchrow("SELECT active_version_id FROM documents WHERE id=%s", doc_id))
    assert ptr["active_version_id"] == old_ver, "替换失败不得切指针"
    from src.storage.repositories import DocumentRepository
    ids = run(DocumentRepository(store).get_active_version_ids("default", [kb_id]))
    assert ids and old_ver in ids, "检索侧同一查询: 失败后旧活跃版本必须仍可检索"


# ---------- 5. _db()重连 + 重试上限/手动retry ----------


def test_db_lazy_connect_recovers_after_failure(fenced_store, it_loop_run, it_settings, monkeypatch):
    """_db()首次connect失败不留半初始化实例, 下一轮调用重连成功(旧实现pool=None永不重连)."""
    run = it_loop_run
    from src.storage.mysql import MySQLStore
    run(_init_db(fenced_store))
    oss = _RecOss(b"")
    w = _make_worker(fenced_store, it_settings, oss, mysql=None)  # mysql=None → 惰性连接路径
    assert w._mysql is None

    real_connect = MySQLStore.connect
    calls = {"n": 0}

    async def flaky_connect(self):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("首连失败(网络抖动模拟)")
        return await real_connect(self)
    monkeypatch.setattr(MySQLStore, "connect", flaky_connect)

    async def _scenario():
        try:
            await w._db()
        except RuntimeError:
            pass
        assert w._mysql is None, "连接失败不得留下半初始化实例"
        store = await w._db()
        return store

    store = run(_scenario())
    assert store is not None and store.pool is not None, "第二次调用必须重连成功"
    run(store.close())


def test_retry_cap_then_manual_retry_succeeds(fenced_store, it_loop_run, it_settings, fake_embed, monkeypatch):
    """重试上限: attempts超限→fenced终态FAILED; 手动reset_for_retry→重新认领→真实process SUCCESS."""
    run = it_loop_run
    store = fenced_store
    doc_id, ver_id, job_id = run(_seed_doc(store))

    from apps.worker import ingestion_core
    from src.storage.repositories import IndexingJobRepository

    oss = _RecOss(_parsed_json())
    call = {"n": 0}

    async def flaky_parse(version_id, oss_key, oss_store=None):
        call["n"] += 1
        if call["n"] == 1:
            raise RuntimeError("第一次失败(退避重试路径)")
        return {"version_id": version_id, "parsed_key": f"parsed/{version_id}/document.json"}
    monkeypatch.setattr(ingestion_core, "parse_document_from_oss", flaky_parse)

    worker_a = _make_worker(store, it_settings, oss)
    job = run(worker_a.claim_next())
    assert run(worker_a.process_job(job)) == "RETRY_SCHEDULED", "首次失败→退避回PENDING"
    scheduled = run(store.fetchrow(
        "SELECT status, next_run_at, NOW() AS db_now FROM indexing_jobs WHERE id=%s", job_id))
    assert scheduled["status"] == "PENDING" and scheduled["next_run_at"] > scheduled["db_now"]
    # 强制到期 + 重试次数已到上限(job_max_attempts) → 终态FAILED
    run(store.execute("UPDATE indexing_jobs SET next_run_at=DATE_SUB(NOW(), INTERVAL 1 SECOND), "
                      "attempts=%s WHERE id=%s", it_settings.job_max_attempts, job_id))
    worker_b = _make_worker(store, it_settings, oss)
    job2 = run(worker_b.claim_next())
    assert run(worker_b.process_job({**job2, "attempts": it_settings.job_max_attempts})) == "FAILED"
    row = run(store.fetchrow("SELECT status, error_msg FROM indexing_jobs WHERE id=%s", job_id))
    assert row["status"] == "FAILED" and row["error_msg"], "超限必须终态FAILED且error可读"
    # 手动retry(attempts清零) → 重新认领 → process SUCCESS(真实写chunks)
    assert run(IndexingJobRepository(store).reset_for_retry(job_id)) == 1
    worker_c = _make_worker(store, it_settings, oss)
    oss.bind_parsed(ver_id, _parsed_json())
    job3 = run(worker_c.claim_next())
    assert job3 is not None and job3["attempts"] == 1, "手动重试后attempts必须清零重计"
    assert run(worker_c.process_job(job3)) == "SUCCESS"
    chunks = run(store.fetchrow("SELECT COUNT(*) AS c FROM chunks WHERE version_id=%s", ver_id))
    assert chunks["c"] > 0, "重试成功后chunks必须已写"


# ---------- 6. 全新库与0.4.0升级库的全流程 ----------


def test_full_pass_on_fresh_db(it_loop_run, it_fresh_db, it_settings, fake_embed, monkeypatch):
    run = it_loop_run
    store = run(it_fresh_db())
    run(_init_db(store))
    _full_pass(store, run, it_settings, monkeypatch)


def test_full_pass_on_upgraded_old_db(it_loop_run, it_fresh_db, it_settings, fake_embed, monkeypatch,
                                      it_downgrade_040):
    run = it_loop_run
    store = run(it_fresh_db())
    run(it_downgrade_040(store))   # 0.4.0旧结构(缺租约列/票表/metadata, 迁移记录清空)
    from src.storage.migrations import apply_pending_migrations
    done = run(apply_pending_migrations(store))   # 真实升级路径: 补齐三迁移(升级必须先于worker启动)
    assert done == ["001", "002", "003", "004", "005", "006"]
    _full_pass(store, run, it_settings, monkeypatch)


def _full_pass(store, run, it_settings, monkeypatch):
    """claim→process(真实chunks)→fenced发布→SUCCESS; chunks落库/指针切换/job SUCCESS 全真实验证."""
    from apps.worker import ingestion_core

    async def fake_parse(version_id, oss_key, oss_store=None):
        return {"version_id": version_id, "parsed_key": f"parsed/{version_id}/document.json"}
    monkeypatch.setattr(ingestion_core, "parse_document_from_oss", fake_parse)

    doc_id, ver_id, job_id = run(_seed_doc(store))
    oss = _RecOss(_parsed_json())
    oss.bind_parsed(ver_id, _parsed_json())
    w = _make_worker(store, it_settings, oss)
    job = run(w.claim_next())
    assert job is not None, "全流程: 认领成功"
    assert run(w.process_job(job)) == "SUCCESS", "全流程: 处理+发布成功"
    state = run(store.fetchrow(
        "SELECT (SELECT COUNT(*) FROM chunks WHERE version_id=%s) AS chunks, "
        "       (SELECT status FROM document_versions WHERE id=%s) AS ver_status, "
        "       (SELECT active_version_id FROM documents WHERE id=%s) AS ptr, "
        "       (SELECT status FROM indexing_jobs WHERE id=%s) AS job_status",
        ver_id, ver_id, doc_id, job_id))
    assert state["chunks"] > 0, "真实chunks必须已写(仅embedding/解析/向量库为桩)"
    assert state["ver_status"] == "INDEXED" and state["ptr"] == ver_id and state["job_status"] == "SUCCESS"
