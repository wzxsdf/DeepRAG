"""WP-09/FIX-08A: 关键路径集成smoke(真实API流程) — 20261223验收判此测试'假PDF必然
FileDataError + embedding桩签名不匹配 + 不经过真实API组合', 只证明'手工造行后index函数可用'.

现版本全链真实(假的只有embedding向量, 不调付费LLM):
  注册/登录(真实auth路由+密码哈希) → 建私有库 → presign路由(真实票据/签名URL) →
  本地上传路由(流式落盘真盘) → confirm路由(真实票据校验/原子事务/确认区副本) →
  worker真实claim/process(SKIP LOCKED租约/fenced发布; fitz真实解析合法PDF) →
  文档INDEXED可见 → HybridRetriever真实命中(真Qdrant) → 删除 → 迟到任务不复活.

迁移层与worker并发/恢复的真实MySQL验收分别在
tests/integration/test_migrations_real_mysql.py 与 test_worker_fencing_real_mysql.py(分层).
本地: docker run -d --name deeprag-it-mysql -e MYSQL_ROOT_PASSWORD=root -p 13306:3306 mysql:8.0.46
      docker run -d --name deeprag-it-qdrant -p 16333:6333 qdrant/qdrant:v1.15.5
  DEEPRAG_IT=1 MYSQL_HOST=127.0.0.1 MYSQL_PORT=13306 MYSQL_DATABASE=deeprag_it MYSQL_USER=root
  MYSQL_PASSWORD=root QDRANT_PORT=16333 ... python -m pytest tests/integration/test_smoke_pipeline.py -q
CI: integration-smoke job(mysql/qdrant services)."""

import hashlib
import os
import uuid
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import pytest

pytestmark = pytest.mark.skipif(os.getenv("DEEPRAG_IT") != "1",
                                reason="集成smoke需要真实MySQL/Qdrant(DEEPRAG_IT=1; CI integration-smoke job)")


class _FakeStreamRequest:
    """带流式body/headers的假Request(与wp06同构) — 供直调本地上传路由函数."""

    def __init__(self, chunks, headers=None, query_params=None):
        self._chunks = chunks
        self.headers = headers or {}
        self.query_params = query_params or {}

    async def stream(self):
        for c in self._chunks:
            yield c


def test_smoke_upload_ingest_retrieve_delete(it_settings, it_fresh_db, it_loop_run,
                                             it_collection, fake_embed, make_real_pdf):
    from apps.api import uploads_local
    from apps.api.auth import LoginRequest, RegisterRequest, login, register
    from apps.api.documents import (
        ConfirmUploadRequest,
        PresignRequest,
        confirm_upload,
        delete_document,
        presign_upload,
    )
    from apps.worker.runner import IngestionWorker
    from src.core.config import QdrantCfg
    from src.storage.factory import build_object_store
    from src.storage.qdrant_store import QdrantWriter
    from src.storage.repositories import (
        ChunkRepository,
        DocumentRepository,
        IndexingJobRepository,
        KBRepository,
    )

    run, s = it_loop_run, it_settings
    from src.cli.db import init_db
    mysql = run(it_fresh_db())
    out = run(init_db(mysql))
    assert not out["failed"], f"独立库初始化失败: {out['failed']}"
    oss = build_object_store(s)
    from dataclasses import asdict
    qcfg = QdrantCfg(**{**asdict(s.qdrant_cfg), "collection_name": it_collection})
    qdrant = QdrantWriter(cfg=qcfg)
    run(asyncio_ensure(qdrant))

    # ① 注册+登录(真实路由: 密码哈希/邮箱唯一/限流key路径全走)
    email = f"it-smoke-{uuid.uuid4().hex[:8]}@it.local"
    fake_req = SimpleNamespace(client=SimpleNamespace(host="127.0.0.1"))
    reg = run(register(RegisterRequest(email=email, password="it-password-6", name="IT"),
                       fake_req, mysql))
    user_id = reg.user["id"] if isinstance(reg.user, dict) else reg.user.id
    assert user_id, f"注册必须返回user: {reg}"
    token = run(login(LoginRequest(email=email, password="it-password-6"), fake_req, mysql))
    assert token and token.token, "登录必须成功(真实密码校验)"

    # ② 建私有库(与路由同口径: owner_id=注册用户)
    kb_id = f"it-kb-{uuid.uuid4().hex[:8]}"
    run(KBRepository(mysql).create(kb_id, "default", "IT私有库", owner_id=user_id))

    # ③ presign路由(真实票据: 绑定user/kb/key/大小) + 本地上传路由(流式落盘真盘)
    pdf = make_real_pdf("DeepRAG集成测试正文")
    presign = run(presign_upload(PresignRequest(filename="it-doc.pdf", file_size=len(pdf), kb_id=kb_id),
                                 {"user_id": user_id, "tenant_id": "default"}, oss, mysql))
    parts = urlparse(presign.upload_url)
    object_key = parts.path.split("/api/v1/uploads/local/", 1)[1]
    qs = parse_qs(parts.query)
    run(uploads_local.put_local_object(
        object_key, _FakeStreamRequest([pdf], headers={},
                                       query_params={"exp": qs["exp"][0], "sig": qs["sig"][0]}), oss))
    run(asyncio_ensure_extra(oss, object_key, pdf))

    # ④ confirm路由(真实票据校验/原子事务/确认区副本/建档入队)
    resp = run(confirm_upload(ConfirmUploadRequest(upload_id=presign.upload_id,
                                                   sha256=hashlib.sha256(pdf).hexdigest()),
                              {"user_id": user_id, "tenant_id": "default"}, mysql, oss))
    assert resp.status == "PENDING" and resp.document_id and resp.version_id, "confirm必须建档入队"
    ver_row = run(mysql.fetchrow("SELECT oss_key FROM document_versions WHERE id=%s", resp.version_id))
    assert ver_row["oss_key"].startswith("confirmed/"), "worker必须从确认区读对象(FIX-04)"

    # ⑤ worker真实认领+处理(真实SKIP LOCKED租约/fenced发布/fitz真实解析; 仅embedding为桩)
    worker = IngestionWorker(settings=s, mysql=mysql, qdrant=qdrant, oss=oss)
    job = run(worker.claim_next())
    assert job is not None and job["version_id"] == resp.version_id, "任务必须可被认领且认领到本任务"
    assert run(worker.process_job(job)) == "SUCCESS", "正常入库必须SUCCESS(真实fitz解析合法PDF)"

    detail = run(DocumentRepository(mysql).get_detail(resp.document_id))
    assert detail is not None and detail.status in ("INDEXED", "READY"), "文档必须可见为已入库"
    assert detail.version_id == resp.version_id

    # ⑥ 检索命中(HybridRetriever→真Qdrant, embedding桩: 命中靠词匹配)
    from src.retrieval.hybrid import HybridRetriever
    from src.storage.protocol import RetrievalFilter
    retriever = HybridRetriever(qdrant=qdrant, oss=oss, mysql=mysql, settings=s)
    docs = run(retriever.retrieve("DeepRAG集成测试正文",
                                  RetrievalFilter(tenant_id="default", kb_ids=[kb_id]), top_k=3))
    assert any("集成测试正文" in d.content for d in docs), "入库内容必须可检索"

    # ⑦ 删除(真实路由) → 迟到任务不复活
    run(delete_document(resp.document_id, {"user_id": user_id, "tenant_id": "default"}, mysql,
                        oss, qdrant))
    # 手工造一条迟到任务(模拟删除前入队、删除后才被认领)
    late_ver = f"it-late-ver-{uuid.uuid4().hex[:6]}"
    run(mysql.execute(
        "INSERT INTO document_versions (id, document_id, oss_key, file_size, sha256, status) "
        "VALUES (%s, %s, %s, %s, %s, 'UPLOADED')",
        late_ver, resp.document_id, f"confirmed/{late_ver}/{late_ver}.pdf", len(pdf), "a" * 64))
    run(IndexingJobRepository(mysql).create(f"it-late-job-{uuid.uuid4().hex[:6]}", late_ver))
    late = run(worker.claim_next())  # 真实认领(未认领任务直调process会被fencing正确拒绝=LEASE_LOST)
    assert late is not None and late["version_id"] == late_ver, "迟到任务必须可被认领"
    assert run(worker.process_job(late)) == "CANCELLED", "文档已删→迟到任务必须取消"
    run(ChunkRepository(mysql).delete_by_version(late_ver))
    after = run(retriever.retrieve("DeepRAG集成测试正文",
                                   RetrievalFilter(tenant_id="default", kb_ids=[kb_id]), top_k=3))
    assert not any(d.version_id == late_ver for d in after), "迟到写入不得复活已删文档的数据"

    # ⑧ 收尾: KB软删(collection由fixture删除)
    run(KBRepository(mysql).soft_delete(kb_id, user_id))


async def asyncio_ensure(qdrant):
    return await qdrant.ensure_collection_async()


async def asyncio_ensure_extra(oss, key, data):
    """直传路由落盘后的内容核对(真盘读回)."""
    got = await oss.get(key)
    assert got == data, "上传路由落盘内容必须与请求体逐字节一致"
