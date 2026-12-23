"""WP-09: 关键路径集成smoke(真实MySQL/Qdrant + local对象存储 + 假embedding, 不调LLM不花钱):
建私有库 → 票据建档 → worker入库(原子发布) → 状态可见 → 检索命中 → 删除 → worker迟到不复活.
本地无Docker: 未实跑, 由CI integration-smoke job执行(见.github/workflows/ci.yml; DEEPRAG_IT=1门控)."""

import hashlib
import json
import os
import uuid

import pytest

pytestmark = pytest.mark.skipif(os.getenv("DEEPRAG_IT") != "1",
                                reason="集成smoke需要真实MySQL/Qdrant(DEEPRAG_IT=1; CI integration-smoke job)")


def test_smoke_upload_ingest_retrieve_delete(it_settings, it_mysql, it_loop_run,
                                             it_collection, fake_embed):
    from apps.worker.runner import IngestionWorker
    from src.core.config import QdrantCfg
    from src.storage.factory import build_object_store
    from src.storage.qdrant_store import QdrantWriter
    from src.storage.repositories import (
        ChunkRepository,
        DocumentRepository,
        DocumentVersionRepository,
        IndexingJobRepository,
        KBRepository,
        UserRepository,
    )

    run, mysql, s = it_loop_run, it_mysql, it_settings
    oss = build_object_store(s)
    # 独立collection(每用例隔离; vector_size接settings与embedding桩维度一致)
    qcfg = QdrantCfg(**{**s.qdrant_cfg.model_dump(), "collection_name": it_collection})
    qdrant = QdrantWriter(cfg=qcfg)
    run(asyncio_ensure(qdrant))

    user_id = f"it-user-{uuid.uuid4().hex[:8]}"
    run(UserRepository(mysql).create(user_id, "default", f"{user_id}@it.local", "IT", "not-a-real-hash"))
    kb_id = f"it-kb-{uuid.uuid4().hex[:8]}"
    run(KBRepository(mysql).create(kb_id, "default", "IT私有库", owner_id=user_id))

    # ① 上传对象到local存储(真盘) + 建档(与confirm路由同序: doc/version/job)
    upload_id = str(uuid.uuid4())
    oss_key = f"raw/{upload_id}/{upload_id}.pdf"
    pdf = b"%PDF-1.4 " + json.dumps({"texts": [{"text": "DeepRAG集成测试正文", "page": 1}]}).encode()
    run(oss.put(oss_key, pdf))
    doc_id, ver_id = str(uuid.uuid4()), str(uuid.uuid4())
    run(DocumentRepository(mysql).create(doc_id, kb_id, "it-doc.pdf"))
    run(DocumentVersionRepository(mysql).create(ver_id, doc_id, oss_key, len(pdf),
                                                hashlib.sha256(pdf).hexdigest()))
    run(IndexingJobRepository(mysql).create(str(uuid.uuid4()), ver_id))

    # ② worker认领并入库(真实claim/租约/fencing走MySQL; embedding/解析桩不花钱)
    worker = IngestionWorker(settings=s, mysql=mysql, qdrant=qdrant, oss=oss)
    job = run(worker.claim_next())
    assert job is not None, "任务必须可被认领"
    assert run(worker.process_job(job)) == "SUCCESS", "正常入库必须SUCCESS"

    detail = run(DocumentRepository(mysql).get_detail(doc_id))
    assert detail is not None and detail.status in ("INDEXED", "READY"), "文档必须可见为已入库"
    assert detail.version_id == ver_id

    # ③ 检索命中(HybridRetriever→真Qdrant, embedding桩)
    from src.retrieval.hybrid import HybridRetriever
    from src.storage.protocol import RetrievalFilter
    retriever = HybridRetriever(qdrant=qdrant, oss=oss, mysql=mysql, settings=s)
    docs = run(retriever.retrieve("DeepRAG集成测试正文",
                                  RetrievalFilter(tenant_id="default", kb_ids=[kb_id]), top_k=3))
    assert any("集成测试正文" in d.content for d in docs), "入库内容必须可检索"

    # ④ 删除 → worker迟到不复活: 文档软删后残留任务被处理必须取消且无点
    run(DocumentRepository(mysql).purge_with_versions(doc_id, [ver_id], user_id))
    run(ChunkRepository(mysql).delete_by_version(ver_id))
    run(DocumentVersionRepository(mysql).create(ver_id, doc_id, oss_key, len(pdf), "x" * 64))
    run(IndexingJobRepository(mysql).create(str(uuid.uuid4()), ver_id))
    late = run(IndexingJobRepository(mysql).get_for_version(ver_id))
    assert late is not None
    assert run(worker.process_job(late)) == "CANCELLED", "文档已删→迟到任务必须取消"
    after = run(retriever.retrieve("DeepRAG集成测试正文",
                                   RetrievalFilter(tenant_id="default", kb_ids=[kb_id]), top_k=3))
    assert not any(d.version_id == ver_id for d in after), "迟到写入不得复活已删文档的数据"

    # ⑤ 收尾: KB软删(collection由fixture删除)
    run(KBRepository(mysql).soft_delete(kb_id, user_id))


def asyncio_ensure(qdrant):
    """ensure_collection_async(同步client包to_thread)."""
    return qdrant.ensure_collection_async()
