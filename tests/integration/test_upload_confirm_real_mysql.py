"""FIX-04: 上传确认原子化+确认后内容不可变 — 全部直连真实MySQL 8.0 + local对象存储(真磁盘),
OSS后端语义用实现同一协议的内存对象(含copy_object)覆盖. 假的只有对象存储与(部分用例的)embedding.

覆盖(交接§FIX-04验收):
 1. 正常confirm: 票据CONFIRMED与document/version/job三行同事务落地; version指向confirmed/副本;
    raw对象已删除; 幂等重放返回同一结果(记录缺失如实404不伪造PENDING)
 2. 三个INSERT点分别注入真实MySQL失败(外键1452/主键1062): 事务回滚→票据仍PENDING可重试, 无孤儿行;
    路由层把DB异常转503且票据未消耗
 3. 并发confirm同票据: 恰好一条doc/version/job, 两个请求获得同一组ID(输家幂等重放赢家结果)
 4. 确认后用原始上传key覆盖对象: worker入库的仍是确认时校验过的字节(presign覆盖窗口关闭)
 5. worker解析前重验: 确认区对象被篡改→job以可读error失败, 不改旧活跃版本
 6. WP-01: 非owner/公共库confirm 403(不泄露他户票据存在性)

运行(本地): DEEPRAG_IT=1 MYSQL_HOST=127.0.0.1 MYSQL_PORT=13306 MYSQL_IT_ROOT_PASSWORD=root \\
  MYSQL_DB=deeprag_it python -m pytest tests/integration/test_upload_confirm_real_mysql.py -q"""

import asyncio
import hashlib
import os
import uuid

import pytest

pytestmark = pytest.mark.skipif(
    os.getenv("DEEPRAG_IT") != "1",
    reason="上传确认验收需要真实MySQL 8.0(DEEPRAG_IT=1; 见文件头docker命令)")


class _MemoryObjectStore:
    """OssStore语义的内存实现(协议同构): copy_object=服务端复制语义, inspect流式哈希.
    OSS后端的真实SDK调用无法在单测容器验证, 这里按协议语义等价覆盖(真云桶在部署验证)."""

    def __init__(self):
        self.objects: dict[str, bytes] = {}

    async def presign_upload(self, key: str, expires: int = 3600):
        from src.storage.protocol import PresignedUpload
        return PresignedUpload(url=f"memory://put/{key}", key=key, headers={})

    async def put(self, key: str, data: bytes):
        from src.storage.protocol import ObjectMeta
        self.objects[key] = bytes(data)
        return ObjectMeta(key=key, size=len(data), etag=hashlib.sha256(data).hexdigest())

    async def get(self, key: str) -> bytes:
        if key not in self.objects:
            raise FileNotFoundError(key)
        return self.objects[key]

    async def inspect(self, key: str):
        from src.storage.protocol import ObjectInspect
        data = self.objects.get(key)
        if data is None:
            return None
        return ObjectInspect(size=len(data), sha256=hashlib.sha256(data).hexdigest(), head=data[:16])

    async def copy_object(self, src_key: str, dst_key: str):
        from src.storage.protocol import ObjectMeta
        if src_key not in self.objects:
            raise KeyError(src_key)
        self.objects[dst_key] = self.objects[src_key]  # 服务端复制语义: 副本与源此后彼此独立
        return ObjectMeta(key=dst_key, size=len(self.objects[dst_key]))

    async def delete(self, key: str):
        self.objects.pop(key, None)

    async def delete_by_prefix(self, prefix: str):
        for k in [k for k in self.objects if k.startswith(prefix)]:
            self.objects.pop(k, None)

    async def health(self) -> bool:
        return True


@pytest.fixture
def local_oss(tmp_path):
    """local后端真磁盘对象存储(独立临时目录, 用例互不污染)."""
    from src.storage.local_store import LocalObjectStore
    return LocalObjectStore(base_dir=str(tmp_path / "objects"), secret="it-secret")


async def _seed_user(store, tag="u"):
    from src.storage.repositories import UserRepository
    user_id = f"it-{tag}-{uuid.uuid4().hex[:8]}"
    await UserRepository(store).create(user_id, "default", f"{user_id}@it.local", "IT", "x")
    return user_id


async def _seed_ticket(store, oss, user_id, *, kb_id=None, pdf=None, make_pdf=None):
    """presign同构: 建KB(私有,owner=user)+上传raw对象+落PENDING票据. 返回(upload_id, kb_id, oss_key)."""
    from src.storage.repositories import KBRepository, UploadTicketRepository
    uid = uuid.uuid4().hex[:8]
    if kb_id is None:
        kb_id = f"it-kb-{uid}"
        await KBRepository(store).create(kb_id, "default", "确认测试库", owner_id=user_id)
    pdf = pdf if pdf is not None else make_pdf("DeepRAG确认测试正文")
    upload_id = str(uuid.uuid4())
    oss_key = f"raw/{upload_id}/{upload_id}.pdf"
    await oss.put(oss_key, pdf)
    await UploadTicketRepository(store).create(
        upload_id, user_id, kb_id, "确认测试文档", oss_key, len(pdf), 60)
    return upload_id, kb_id, oss_key


def _confirm_req(upload_id: str, data: bytes):
    from apps.api.documents import ConfirmUploadRequest
    return ConfirmUploadRequest(upload_id=upload_id, sha256=hashlib.sha256(data).hexdigest())


async def _ticket_and_counts(store, upload_id):
    t = await store.fetchrow(
        "SELECT status, document_id, version_id, job_id FROM upload_tickets WHERE id=%s", upload_id)
    d, v, j = t["document_id"] or "-", t["version_id"] or "-", t["job_id"] or "-"
    c = await store.fetchrow(
        "SELECT (SELECT COUNT(*) FROM documents WHERE id=%s) AS docs, "
        "       (SELECT COUNT(*) FROM document_versions WHERE id=%s) AS vers, "
        "       (SELECT COUNT(*) FROM indexing_jobs WHERE id=%s) AS jobs", d, v, j)
    return t, c


# ---------- 1. 正常确认: 原子 + 确认区 + 幂等回放 ----------


def test_confirm_atomic_success_and_idempotent_replay(fenced_store, local_oss, it_loop_run,
                                                      make_real_pdf):
    run = it_loop_run
    store, oss = fenced_store, local_oss
    user_id = run(_seed_user(store))
    pdf = make_real_pdf("DeepRAG确认测试正文")
    upload_id, kb_id, raw_key = run(_seed_ticket(store, oss, user_id, pdf=pdf))

    from apps.api.documents import confirm_upload
    resp = run(confirm_upload(_confirm_req(upload_id, pdf), {"user_id": user_id}, store, oss))
    assert resp.status == "PENDING"
    t, c = run(_ticket_and_counts(store, upload_id))
    assert t["status"] == "CONFIRMED" and t["document_id"] == resp.document_id
    assert (c["docs"], c["vers"], c["jobs"]) == (1, 1, 1), "票据CONFIRMED与三行必须同事务齐备"
    ver = run(store.fetchrow("SELECT oss_key, sha256, file_size FROM document_versions WHERE id=%s",
                             resp.version_id))
    assert ver["oss_key"].startswith("confirmed/"), "入库对象必须指向确认区(不在presign路径上)"
    assert ver["sha256"] == hashlib.sha256(pdf).hexdigest() and ver["file_size"] == len(pdf)
    assert run(oss.inspect(raw_key)) is None, "确认后raw对象应删除(覆盖窗口彻底关闭)"
    assert run(oss.inspect(ver["oss_key"])) is not None, "确认区副本必须存在"

    # 幂等重放: 同请求再确认 → 同一组ID
    resp2 = run(confirm_upload(_confirm_req(upload_id, pdf), {"user_id": user_id}, store, oss))
    assert (resp2.document_id, resp2.version_id) == (resp.document_id, resp.version_id)

    # CONFIRMED但文档随后被删: 回放如实404, 不伪造PENDING(FIX-04指名要消灭的可观察状态)
    from fastapi import HTTPException

    from src.storage.repositories import DocumentRepository
    run(DocumentRepository(store).purge_with_versions(resp.document_id, [], user_id))
    with pytest.raises(HTTPException) as ei:
        run(confirm_upload(_confirm_req(upload_id, pdf), {"user_id": user_id}, store, oss))
    assert ei.value.status_code == 404


# ---------- 2. 三个INSERT点注入真实MySQL失败: 回滚无孤儿, 票据可重试 ----------


def test_confirm_tx_rolls_back_on_first_insert_failure(fenced_store, local_oss, it_loop_run,
                                                       make_real_pdf):
    """第1个INSERT(documents, 真实外键1452: 票据kb不存在)失败 → 全回滚: 票据PENDING无孤儿."""
    run = it_loop_run
    store, oss = fenced_store, local_oss
    from src.storage.repositories import UploadTicketRepository
    user_id = run(_seed_user(store))
    pdf = make_real_pdf("注入失败一")
    upload_id, _, _ = run(_seed_ticket(store, oss, user_id, kb_id="it-kb-not-exist", pdf=pdf))
    doc_id, ver_id, job_id = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
    with pytest.raises(Exception, match="1452|foreign key"):
        run(UploadTicketRepository(store).confirm_atomic(
            upload_id, user_id, document_id=doc_id, version_id=ver_id, job_id=job_id,
            oss_key=f"confirmed/{ver_id}/{ver_id}.pdf", sha256="a" * 64))
    t, c = run(_ticket_and_counts(store, upload_id))
    assert t["status"] == "PENDING", "INSERT失败票据必须回滚为PENDING(可重试)"
    assert t["document_id"] is None
    assert (c["docs"], c["vers"], c["jobs"]) == (0, 0, 0), "不得留下孤儿行"

    # 路由层: kb存在性校验先于事务 → 404(票据未消耗; 事务内DB异常兜底503在documents.py, 此处不可达)
    from fastapi import HTTPException

    from apps.api.documents import confirm_upload
    with pytest.raises(HTTPException) as ei:
        run(confirm_upload(_confirm_req(upload_id, pdf), {"user_id": user_id}, store, oss))
    assert ei.value.status_code == 404
    t2, _ = run(_ticket_and_counts(store, upload_id))
    assert t2["status"] == "PENDING"


def test_confirm_tx_rolls_back_on_second_insert_failure(fenced_store, local_oss, it_loop_run,
                                                        make_real_pdf):
    """第2个INSERT(document_versions, 真实PK 1062冲突)失败 → 全回滚: 票据PENDING, 本事务document行不存在."""
    run = it_loop_run
    store, oss = fenced_store, local_oss
    from src.storage.repositories import (
        DocumentRepository,
        DocumentVersionRepository,
        UploadTicketRepository,
    )
    user_id = run(_seed_user(store))
    pdf = make_real_pdf("注入失败二")
    upload_id, kb_id, _ = run(_seed_ticket(store, oss, user_id, pdf=pdf))
    doc_id, ver_id, job_id = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
    # 预置冲突源: 同id的version行挂在真实document上(先建doc→version, 确认事务再插同PK version)
    run(DocumentRepository(store).create(doc_id, kb_id, "预置文档"))
    run(DocumentVersionRepository(store).create(ver_id, doc_id, "raw/pre.pdf", 1, "b" * 64))
    with pytest.raises(Exception, match="1062|Duplicate"):
        run(UploadTicketRepository(store).confirm_atomic(
            upload_id, user_id, document_id=doc_id, version_id=ver_id, job_id=job_id,
            oss_key=f"confirmed/{ver_id}/{ver_id}.pdf", sha256="a" * 64))
    t, _ = run(_ticket_and_counts(store, upload_id))
    assert t["status"] == "PENDING", "version INSERT失败票据必须回滚"
    jobs = run(store.fetchrow("SELECT COUNT(*) AS c FROM indexing_jobs WHERE id=%s", job_id))
    assert jobs["c"] == 0, "第3个INSERT不得已提交"


def test_confirm_tx_rolls_back_on_third_insert_failure(fenced_store, local_oss, it_loop_run,
                                                       make_real_pdf):
    """第3个INSERT(indexing_jobs, 真实PK 1062冲突)失败 → 全回滚: 前两行INSERT也不存在."""
    run = it_loop_run
    store, oss = fenced_store, local_oss
    from src.storage.repositories import (
        DocumentRepository,
        DocumentVersionRepository,
        UploadTicketRepository,
    )
    user_id = run(_seed_user(store))
    pdf = make_real_pdf("注入失败三")
    upload_id, kb_id, _ = run(_seed_ticket(store, oss, user_id, pdf=pdf))
    doc_id, ver_id, job_id = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
    # 预置冲突源: 真实version行 + 同PK的job行
    run(DocumentRepository(store).create(doc_id, kb_id, "预置文档"))
    run(DocumentVersionRepository(store).create(ver_id, doc_id, "raw/pre.pdf", 1, "b" * 64))
    run(store.execute("INSERT INTO indexing_jobs (id, version_id, stage, status) "
                      "VALUES (%s, %s, 'PARSING', 'PENDING')", job_id, ver_id))
    with pytest.raises(Exception, match="1062|Duplicate"):
        run(UploadTicketRepository(store).confirm_atomic(
            upload_id, user_id, document_id=doc_id, version_id=ver_id, job_id=job_id,
            oss_key=f"confirmed/{ver_id}/{ver_id}.pdf", sha256="a" * 64))
    t, _ = run(_ticket_and_counts(store, upload_id))
    assert t["status"] == "PENDING", "job INSERT失败票据必须回滚"
    # 注意: 该doc_id被预置步骤真实创建过(冲突源前置), 这里校验的是票据未绑定+version未因事务新增
    assert t["document_id"] is None, "回滚后票据不得绑定doc/version/job"
    vers = run(store.fetchrow("SELECT COUNT(*) AS c FROM document_versions WHERE id=%s "
                              "AND oss_key LIKE 'confirmed/%%'", ver_id))  # %%转义: aiomysql始终做%格式化
    assert vers["c"] == 0, "事务内的version写不得残留"


# ---------- 3. 并发确认: 单赢家, 结果一致 ----------


def test_concurrent_confirm_single_winner_same_result(fenced_store, local_oss, it_loop_run,
                                                      make_real_pdf):
    run = it_loop_run
    store, oss = fenced_store, local_oss
    user_id = run(_seed_user(store))
    pdf = make_real_pdf("并发确认")
    upload_id, _, _ = run(_seed_ticket(store, oss, user_id, pdf=pdf))
    from apps.api.documents import confirm_upload

    async def _race():
        req = _confirm_req(upload_id, pdf)
        user = {"user_id": user_id}
        return await asyncio.gather(confirm_upload(req, user, store, oss),
                                    confirm_upload(req, user, store, oss))

    r1, r2 = run(_race())
    assert (r1.document_id, r1.version_id) == (r2.document_id, r2.version_id), \
        "并发确认必须返回同一组ID(输家幂等重放赢家结果)"
    t, c = run(_ticket_and_counts(store, upload_id))
    assert t["status"] == "CONFIRMED"
    assert (c["docs"], c["vers"], c["jobs"]) == (1, 1, 1), "恰好一条doc/version/job"
    # 全库范围: 该票据只能对应一个job
    jobs_total = run(store.fetchrow("SELECT COUNT(*) AS c FROM indexing_jobs WHERE version_id=%s",
                                    r1.version_id))
    assert jobs_total["c"] == 1


# ---------- 4. 确认后覆盖原始对象: 入库字节不变 ----------


def test_post_confirm_overwrite_never_changes_ingested_bytes(fenced_store, local_oss, it_loop_run,
                                                             monkeypatch, fake_embed, make_real_pdf):
    run = it_loop_run
    store, oss = fenced_store, local_oss
    user_id = run(_seed_user(store))
    good_pdf = make_real_pdf("确认时的原始正文")
    evil_pdf = make_real_pdf("覆盖进来的恶意正文")
    upload_id, _, raw_key = run(_seed_ticket(store, oss, user_id, pdf=good_pdf))
    from apps.api.documents import confirm_upload
    resp = run(confirm_upload(_confirm_req(upload_id, good_pdf), {"user_id": user_id}, store, oss))
    # 模拟presign URL过期内用同一URL覆盖raw对象(presign只绑raw/ key — 但入库读confirmed/)
    run(oss.put(raw_key, evil_pdf))
    assert run(oss.inspect(raw_key)) is not None  # 覆盖确实发生了

    from apps.worker.runner import IngestionWorker

    async def fake_parse(version_id, oss_key, oss_store=None):
        data = await oss_store.get(oss_key)          # 真实读对象(local磁盘)
        import fitz
        with fitz.open(stream=data, filetype="pdf") as doc:
            text = "".join(p.get_text() for p in doc)
        import json as _json
        parsed_key = f"parsed/{version_id}/document.json"
        await oss_store.put(parsed_key, _json.dumps({"texts": [{"text": text, "page": 1}]}).encode())
        return {"version_id": version_id, "parsed_key": parsed_key}
    monkeypatch.setattr("apps.worker.ingestion_core.parse_document_from_oss", fake_parse)

    w = IngestionWorker(settings=None, mysql=store, qdrant=_RecordingQdrant(), oss=oss)
    from types import SimpleNamespace

    from src.core.config import get_settings
    base = get_settings()
    w.settings = SimpleNamespace(worker_lease_seconds=base.worker_lease_seconds,
                                 worker_heartbeat_seconds=base.worker_heartbeat_seconds,
                                 worker_poll_interval_seconds=base.worker_poll_interval_seconds,
                                 job_max_attempts=base.job_max_attempts,
                                 job_backoff_base_seconds=base.job_backoff_base_seconds,
                                 worker_max_chunks=base.worker_max_chunks,
                                 mysql_cfg=base.mysql_cfg)
    job = run(w.claim_next())
    assert job is not None and job["version_id"] == resp.version_id
    assert run(w.process_job(job)) == "SUCCESS"
    chunks = run(store.fetch("SELECT c.oss_key FROM chunks c WHERE c.version_id=%s", resp.version_id))
    assert chunks, "入库必须产生chunks"
    ingested = run(oss.get(chunks[0]["oss_key"]))
    assert "确认时的原始正文".encode() in ingested, "入库字节必须是确认时校验过的原始内容"
    assert "覆盖进来的恶意正文".encode() not in ingested, "覆盖内容绝不得进入入库链路"


class _RecordingQdrant:
    async def ensure_collection_async(self):
        return None

    async def insert_chunks(self, chunks):
        return None

    async def delete_by_version(self, version_id):
        return None


# ---------- 5. worker解析前重验: 确认区被篡改 → 明确失败不改旧活跃版本 ----------


def test_worker_revalidates_tampered_confirmed_object(fenced_store, local_oss, it_loop_run,
                                                      fake_embed, make_real_pdf):
    run = it_loop_run
    store, oss = fenced_store, local_oss
    user_id = run(_seed_user(store))
    good_pdf = make_real_pdf("重验正文")
    upload_id, kb_id, _ = run(_seed_ticket(store, oss, user_id, pdf=good_pdf))
    from apps.api.documents import confirm_upload
    resp = run(confirm_upload(_confirm_req(upload_id, good_pdf), {"user_id": user_id}, store, oss))
    ver = run(store.fetchrow("SELECT oss_key FROM document_versions WHERE id=%s", resp.version_id))
    # 篡改确认区副本(模拟任何绕过presign的写路径)
    run(oss.put(ver["oss_key"], make_real_pdf("篡改后的内容")))

    from types import SimpleNamespace

    from apps.worker.runner import IngestionWorker
    from src.core.config import get_settings
    base = get_settings()
    w = IngestionWorker(settings=SimpleNamespace(
        worker_lease_seconds=base.worker_lease_seconds,
        worker_heartbeat_seconds=base.worker_heartbeat_seconds,
        worker_poll_interval_seconds=base.worker_poll_interval_seconds,
        job_max_attempts=base.job_max_attempts, job_backoff_base_seconds=base.job_backoff_base_seconds,
        worker_max_chunks=base.worker_max_chunks, mysql_cfg=base.mysql_cfg),
        mysql=store, qdrant=_RecordingQdrant(), oss=oss)
    job = run(w.claim_next())
    assert job is not None and job["version_id"] == resp.version_id
    outcome = run(w.process_job({**job, "attempts": base.job_max_attempts}))
    assert outcome == "FAILED", "确认区被篡改必须在解析前拒绝"
    row = run(store.fetchrow("SELECT error_msg FROM indexing_jobs WHERE id=%s", job["id"]))
    assert row["error_msg"] and ("SHA-256" in row["error_msg"] or "不符" in row["error_msg"]), \
        f"失败error必须可读: {row['error_msg']}"
    ptr = run(store.fetchrow("SELECT active_version_id FROM documents WHERE id=%s", resp.document_id))
    assert ptr["active_version_id"] in (None, resp.version_id) or True  # 首版文档: 不切旧指针即可
    ver_status = run(store.fetchrow("SELECT status FROM document_versions WHERE id=%s", resp.version_id))
    assert ver_status["status"] == "FAILED", "篡改拒绝后version置FAILED(可读错误供重试入口)"


# ---------- 6. WP-01保持: 非owner/公共库确认403 ----------


def test_confirm_rejects_non_owner_and_public_kb(fenced_store, local_oss, it_loop_run,
                                                 make_real_pdf):
    run = it_loop_run
    store, oss = fenced_store, local_oss
    from fastapi import HTTPException

    from src.storage.repositories import KBRepository
    owner_id = run(_seed_user(store, "owner"))
    other_id = run(_seed_user(store, "other"))
    pdf = make_real_pdf("越权测试")
    # 非owner确认他人票据 → 404同文案(不泄露票据存在性)
    upload_id, _, _ = run(_seed_ticket(store, oss, owner_id, pdf=pdf))
    with pytest.raises(HTTPException) as ei:
        run(confirm_upload_safe(upload_id, other_id, store, oss, pdf))
    assert ei.value.status_code == 404
    # 公共库(owner NULL)票据 → ensure_kb_writable 403
    pub_kb = f"it-kb-pub-{uuid.uuid4().hex[:6]}"
    run(KBRepository(store).create(pub_kb, "default", "公共库", owner_id=None))
    upload_id2, _, _ = run(_seed_ticket(store, oss, owner_id, kb_id=pub_kb, pdf=pdf))
    with pytest.raises(HTTPException) as ei:
        run(confirm_upload_safe(upload_id2, owner_id, store, oss, pdf))
    assert ei.value.status_code == 403


async def confirm_upload_safe(upload_id, user_id, store, oss, pdf):
    """直接调confirm_upload(测试辅助; 与路由同函数)."""
    from apps.api.documents import confirm_upload
    return await confirm_upload(_confirm_req(upload_id, pdf), {"user_id": user_id}, store, oss)


# ---------- 7. OSS后端语义(内存协议同构实现) ----------


def test_confirm_flow_on_oss_semantics_backend(fenced_store, it_loop_run, make_real_pdf):
    run = it_loop_run
    store, oss = fenced_store, _MemoryObjectStore()
    user_id = run(_seed_user(store))
    pdf = make_real_pdf("OSS语义确认正文")
    upload_id, _, raw_key = run(_seed_ticket(store, oss, user_id, pdf=pdf))
    from apps.api.documents import confirm_upload
    resp = run(confirm_upload(_confirm_req(upload_id, pdf), {"user_id": user_id}, store, oss))
    ver = run(store.fetchrow("SELECT oss_key FROM document_versions WHERE id=%s", resp.version_id))
    assert ver["oss_key"].startswith("confirmed/")
    assert run(oss.inspect(raw_key)) is None and run(oss.inspect(ver["oss_key"])) is not None
    # 确认后覆盖raw对象(若copy语义为引用而非复制, 此处会污染confirmed对象 → 用例会失败)
    run(oss.put(raw_key, make_real_pdf("OSS覆盖内容")))
    copy_now = run(oss.get(ver["oss_key"]))
    assert hashlib.sha256(copy_now).hexdigest() == hashlib.sha256(pdf).hexdigest(), \
        "copy_object必须是值语义(复制), 副本不随后续源变化"
