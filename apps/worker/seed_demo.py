# ponytail: SEED_DEMO演示语料灌入(20261204) — default库为空时把golden语料(48篇主题+干扰文档)
# 灌进检索层, 让新用户上传自己的文档前就能完整体验CRAG检索问答+引用溯源。
# 复用生产入库路径: split切分结构(embed_chunks/embed) + QdrantWriter.insert_chunks + OSS父块布局,
# 但文档是纯文本段落 → 单chunk=parent, 跳过PDF解析。id全部uuid5确定性生成 → 重复执行不产生重复数据。

import hashlib
import uuid

from src.core.config import Settings
from src.core.logging import log
from src.storage.protocol import RetrievedDocument  # noqa: F401 (类型示意, 实际走dict points)

DEMO_KB_ID = "default"  # 公共库(owner NULL, 全体登录用户可见) — 与DocumentRepository.create的隐式默认库一致


def _demo_uuid(*parts) -> str:
    """确定性UUID(Qdrant point id须UUID格式): 同一语料重复灌入不产生重复点/行."""
    return str(uuid.uuid5(uuid.NAMESPACE_OID, "deeprag-demo/" + "/".join(parts)))


async def seed_demo_if_empty(mysql, qdrant, oss, settings: Settings) -> int:
    """default库为空 → 灌入golden语料, 返回灌入文档数; 非空返回0(幂等跳过)."""
    from src.evaluation.golden import DOCUMENTS
    from src.storage.repositories import (KBRepository, DocumentRepository,
                                          DocumentVersionRepository, ChunkRepository)

    # ① default公共库(owner NULL, 全体登录用户可见) — 先查再建(KBRepository.create是普通INSERT,
    #    存量库可能已有隐式default行, 直接建会主键冲突)
    kb_repo = KBRepository(mysql)
    if await kb_repo.get(DEMO_KB_ID) is None:
        try:
            await kb_repo.create(DEMO_KB_ID, "default", "Default KB", owner_id=None)
        except Exception:
            pass  # 并发启动竞态/隐式建库先行 → 库已存在即放行
    existing = await DocumentRepository(mysql).count_active_by_kb(DEMO_KB_ID)
    if existing:
        log.info("seed_demo_skipped", reason="kb_not_empty", kb=DEMO_KB_ID, docs=existing)
        return 0

    # ② 纯文本切分: 每篇文档单chunk, parent=child整段(与split_parent_child的组内回填结果一致)
    chunks_by_doc: dict[str, list[dict]] = {}
    for doc_id, text in DOCUMENTS:
        cid, pid = _demo_uuid(doc_id, "chunk"), _demo_uuid(doc_id, "parent")
        chunks_by_doc[doc_id] = [{
            "id": cid, "parent_id": pid, "content": text.strip(),
            "parent_content": text.strip(), "locator": {"page": 1},
        }]
    all_chunks = [c for cs in chunks_by_doc.values() for c in cs]

    # ③ 批量向量化(复用生产embed; 无embedding key或失败→整体放弃, 不留半截数据)
    from apps.worker.ingestion_core import embed_chunks
    all_chunks = await embed_chunks(all_chunks)

    # ④ 父块/chunk文本落对象存储(parent expansion路径与生产一致)
    for doc_id, cs in chunks_by_doc.items():
        c = cs[0]
        await oss.put(f"parent_chunks/{c['parent_id']}.txt", c["parent_content"].encode())
        await oss.put(f"chunks/{_demo_uuid(doc_id, 'ver')}/{c['id']}.txt", c["content"].encode())

    # ⑤ Qdrant点(payload布局与index_chunks_to_qdrant一致: tenant/kb/document/version/parent/page/content)
    qdrant.ensure_collection()
    points = []
    for doc_id, cs in chunks_by_doc.items():
        c = cs[0]
        vid = _demo_uuid(doc_id, "ver")
        points.append({
            "id": c["id"], "dense_vector": c["dense_vector"], "sparse_text": c["sparse_text"],
            "payload": {
                "tenant_id": "default", "kb_id": DEMO_KB_ID, "document_id": _demo_uuid(doc_id, "doc"),
                "version_id": vid, "parent_id": c["parent_id"], "page": 1, "heading_path": [],
                "active_version_id": vid, "acl_tags": ["default"], "content": c["content"],
            },
        })
    await qdrant.insert_chunks(points)

    # ⑥ MySQL元数据: document/version/chunk行, 版本直接置INDEXED并激活
    doc_repo, ver_repo, chunk_repo = (DocumentRepository(mysql), DocumentVersionRepository(mysql),
                                      ChunkRepository(mysql))
    for doc_id, cs in chunks_by_doc.items():
        c = cs[0]
        doc_uuid, vid = _demo_uuid(doc_id, "doc"), _demo_uuid(doc_id, "ver")
        oss_key = f"chunks/{vid}/{c['id']}.txt"
        await doc_repo.create(doc_uuid, DEMO_KB_ID, doc_id)  # title=golden文档id(可读且短)
        await ver_repo.create(vid, doc_uuid, oss_key, len(c["content"].encode()),
                              hashlib.sha256(c["content"].encode()).hexdigest())
        await ver_repo.update_status(vid, "INDEXED")
        await chunk_repo.insert(chunk_id=c["id"], version_id=vid, parent_id=c["parent_id"],
                                page=1, heading_path="[]", content_hash=c["content_hash"],
                                oss_key=oss_key)
        await doc_repo.set_active_version(doc_uuid, vid)

    from src.cache import get_hybrid_cache
    await get_hybrid_cache().invalidate_scope("default")
    log.info("seed_demo_done", kb=DEMO_KB_ID, docs=len(chunks_by_doc), chunks=len(all_chunks))
    return len(chunks_by_doc)
