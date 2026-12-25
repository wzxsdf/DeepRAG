# ponytail: 入库核心逻辑(不依赖Celery), 供worker/测试/评测调用.
# WP-03(20261223)重构: ①依赖可注入(oss/qdrant/mysql/settings/embedder) — 离线假对象测试恢复逻辑;
# ②child/parent ID按(version_id, 类型, 稳定序号)确定性生成 — 重试重放不产生重复可见chunks;
# ③写前清理本version上次尝试的残留(Qdrant点/MySQL chunks/OSS chunk与父块) — 中途失败可恢复;
# ④配置全走Settings, 不再散落os.getenv(LongBench评测链路embed_chunks/split_parent_child单参调用保持兼容).

import asyncio
import hashlib
import json
from typing import Any, Callable, Dict, List
from uuid import NAMESPACE_URL, uuid5

from src.core.env import load_project_env

load_project_env()

# 确定性UUID命名空间(固定, 与随机uuid4区分; qdrant point id须UUID格式)
_INGEST_NS = uuid5(NAMESPACE_URL, "deeprag/ingestion")


def deterministic_id(version_id: str, kind: str, index: int) -> str:
    """(version_id, kind, 序号) → 稳定UUID. 同一version重试生成同一批id, upsert天然覆盖."""
    return str(uuid5(_INGEST_NS, f"{version_id}:{kind}:{index}"))


async def get_embeddings_siliconflow(texts: List[str], settings: Any = None) -> List[List[float]]:
    """通过embedding端点批量获取向量(input传数组, 32条/批). 配置走Settings(不再os.getenv)."""
    import httpx

    from src.core.config import get_settings
    s = settings or get_settings()
    api_url = f"{s.embedding_base_url}/embeddings"
    headers = {"Authorization": f"Bearer {s.embedding_api_key}", "Content-Type": "application/json"}
    out: List[List[float]] = [None] * len(texts)  # ponytail: 预分配按 index 回填(批内index 0-based)
    batch_size = 32
    async with httpx.AsyncClient(timeout=60) as client:
        for i in range(0, len(texts), batch_size):
            batch = texts[i:i + batch_size]
            payload = {"model": s.embedding_model, "input": batch, "encoding_format": "float"}
            response = await client.post(api_url, json=payload, headers=headers)
            response.raise_for_status()
            data = response.json().get("data", [])
            if not data:
                raise ValueError(f"Unexpected API response (empty data) at batch {i}")
            for d in data:
                out[i + d.get("index", 0)] = d["embedding"]
            from src.security.usage import record_estimated_usage
            record_estimated_usage("embedding", s.embedding_model, "\n".join(batch))
    if any(e is None for e in out):
        raise ValueError("embedding 部分缺失")
    return out


async def embed_chunks(chunks: List[Dict], settings: Any = None, embedder: Callable | None = None) -> List[Dict]:
    """API向量化. embedder可注入(测试假对象); 默认get_embeddings_siliconflow(配置走Settings)."""
    contents = [c["content"] for c in chunks]
    embeddings = await (embedder(contents) if embedder else get_embeddings_siliconflow(contents, settings))

    for i, chunk in enumerate(chunks):
        chunk["dense_vector"] = embeddings[i]
        # ponytail: sparse走Qdrant原生BM25, 用原文(字符级匹配, W3.1实验证明比jieba分词更精确)
        chunk["sparse_text"] = chunk["content"]
        chunk["content_hash"] = hashlib.sha256(chunk["content"].encode()).hexdigest()

    return chunks


def split_parent_child(parsed_content: str, version_id: str | None = None) -> List[Dict]:
    """Parent-Child切分. ponytail: parent_content为整组完整文本(评审修复20261126 —
    旧实现各child存累加过程快照, 组内第2+个child命中所见"父块"只有第1段, 父块展开名存实亡).
    WP-03: 传version_id则child/parent ID确定性生成(重试幂等); 不传维持随机UUID(LongBench等旧链路兼容)."""
    doc_data = json.loads(parsed_content)
    chunks = []
    current_parent = ""
    parent_seq = -1
    parent_id = str(uuid5(_INGEST_NS, f"{version_id}:parent:0")) if version_id else _random_uuid()
    child_seq = -1
    child_offset = 0

    for text in doc_data.get("texts", []):
        content = text.get("text", "")
        if not content.strip():
            continue

        current_parent += content + "\n\n"
        child_seq += 1
        child_offset += 1
        child_id = (deterministic_id(version_id, "child", child_seq) if version_id
                    else _random_uuid())  # ponytail: Qdrant point id须UUID(非uuid-offset)

        chunks.append({
            "id": child_id,
            "parent_id": parent_id,
            "content": content.strip(),
            "parent_content": current_parent.strip(),
            "locator": {
                "page": text.get("page", 0),
            },
        })

        if len(current_parent) > 4000:
            current_parent = ""
            parent_seq += 1
            parent_id = (deterministic_id(version_id, "parent", parent_seq + 1) if version_id
                         else _random_uuid())

    # 修正: 每组最后一个child的parent_content即完整组文本(累加到最后), 回填给组内全部child
    full_by_parent: Dict[str, str] = {}
    for c in chunks:
        pid = c.get("parent_id")
        if pid and c.get("parent_content"):
            full_by_parent[pid] = c["parent_content"]
    for c in chunks:
        pid = c["parent_id"]
        if pid in full_by_parent:
            c["parent_content"] = full_by_parent[pid]

    return chunks


def _random_uuid() -> str:
    import uuid
    return str(uuid.uuid4())


def _extract_pdf_texts(pdf_data: bytes) -> List[Dict]:
    """PyMuPDF按页提取文本块(同步CPU密集, 单独抽出便于to_thread包裹)."""
    import fitz
    doc = fitz.open(stream=pdf_data, filetype="pdf")
    texts = []
    for i, page in enumerate(doc):
        for b in page.get_text("blocks"):
            text = b[4].strip() if len(b) > 4 else ""
            if text:
                texts.append({"text": text, "page": i + 1})
    doc.close()
    return texts


async def ensure_object_matches(store: Any, oss_key: str, *, file_size: int | None,
                                sha256: str | None) -> None:
    """FIX-04: worker解析前重验(与confirm同一口径: 存在/大小/SHA-256/PDF魔数, 全部流式不整包).
    入库字节来自确认区confirmed/{vid}/副本; 即使该对象被有写权限的路径篡改, 也在解析前拒绝,
    job以可读error失败(走正常重试/终态路径), 不改旧活跃版本. 校验缺失列(老数据)时跳过对应项."""
    info = await store.inspect(oss_key)
    if info is None:
        raise ValueError(f"待入库对象不存在: {oss_key}(可能已被清理)")
    if file_size is not None and info.size != int(file_size):
        raise ValueError(f"对象大小与登记不符(实际{info.size}, 登记{file_size}) — 内容疑似被替换, 拒绝入库")
    if sha256 and info.sha256 and info.sha256.lower() != str(sha256).lower():
        raise ValueError("对象SHA-256与登记不符 — 内容疑似被替换, 拒绝入库")
    if info.head[:5] != b"%PDF-":
        raise ValueError("对象内容非PDF(魔数校验失败) — 拒绝入库")


async def parse_document_from_oss(version_id: str, oss_key: str, oss_store: Any = None) -> Dict:
    """从OSS解析文档(PyMuPDF, 保留页码+段落块). Docling因Win中文路径编码bug弃用.
    v1.1: 在受限子进程中解析（墙钟超时 + 页数/文本上限；POSIX 另设 CPU/内存 rlimit），
    防止坏 PDF 耗尽 worker 或解析器异常拖垮整个进程.
    WP-03: oss_store可注入(默认按Settings装配)."""
    from src.core.config import get_settings
    from src.storage.factory import build_object_store

    s = get_settings()
    store = oss_store or build_object_store(s)
    pdf_data = await store.get(oss_key)
    texts = await _extract_pdf_isolated(pdf_data, s)

    parsed_content = json.dumps({"texts": texts}, ensure_ascii=False)
    parsed_key = f"parsed/{version_id}/document.json"
    await store.put(parsed_key, parsed_content.encode())
    return {"version_id": version_id, "status": "parsed", "parsed_key": parsed_key}


async def _extract_pdf_isolated(pdf_data: bytes, settings: Any) -> List[Dict]:
    """Run PyMuPDF in a killable child process; never parse untrusted PDF in API/worker process."""
    import os
    import sys
    import tempfile

    fd, path = tempfile.mkstemp(prefix="deeprag_pdf_", suffix=".pdf")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(pdf_data)
        env = os.environ.copy()
        env.update({
            "DEEPRAG_PDF_CPU_SECONDS": str(settings.pdf_parse_cpu_seconds),
            "DEEPRAG_PDF_MEMORY_MB": str(settings.pdf_parse_memory_mb),
            "DEEPRAG_PDF_MAX_PAGES": str(settings.pdf_max_pages),
            "DEEPRAG_PDF_MAX_CHARS": str(settings.pdf_max_text_chars),
        })
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "apps.worker.pdf_extract", path,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, env=env)
        try:
            out, err = await asyncio.wait_for(
                proc.communicate(), timeout=max(1, int(settings.pdf_parse_timeout_seconds)))
        except asyncio.TimeoutError:
            proc.kill()
            await proc.communicate()
            raise ValueError(
                f"PDF解析超时(>{settings.pdf_parse_timeout_seconds}s)，已终止隔离进程") from None
        if proc.returncode != 0:
            tail = err.decode("utf-8", "replace").strip()[-400:]
            raise ValueError(f"PDF解析失败(隔离进程, exit={proc.returncode}): {tail}")
        texts = json.loads(out.decode("utf-8"))
        if not isinstance(texts, list):
            raise ValueError("PDF解析输出格式异常")
        return texts
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


async def _clear_previous_attempt(version_id: str, oss_store: Any, qdrant: Any, chunk_repo) -> None:
    """WP-03幂等: 清掉本version上次尝试可能留下的半截数据(Qdrant点/MySQL chunks/OSS chunk与父块).
    只按version_id清理 — 不触碰其他版本/文档的数据. 失败的旧父块对象由残留parent_id推导."""
    parent_ids = await chunk_repo.get_parent_ids([version_id])
    await qdrant.delete_by_version(version_id)
    await chunk_repo.delete_by_version(version_id)
    await oss_store.delete_by_prefix(f"chunks/{version_id}/")
    for pid in parent_ids:
        await oss_store.delete(f"parent_chunks/{pid}.txt")


async def index_chunks_to_qdrant(version_id: str, parsed_key: str, kb_id: str = "default", document_id: str = "",
                                 tenant_id: str = "default", oss_store: Any = None, qdrant: Any = None,
                                 mysql: Any = None, settings: Any = None,
                                 embedder: Callable | None = None,
                                 should_abort: Callable[[], bool] | None = None) -> Dict:
    """切分+向量化+写Qdrant+写MySQL. kb_id/tenant_id/document_id写入chunk payload供检索过滤+按文档删除.
    WP-03: 依赖可注入; 写前清理本version旧数据(重试幂等); chunk总量有上限(防坏任务永远占租约).
    ponytail: tenant_id原写死"default"(20261204修复) — 现由调用方从users表贯通传入.
    FIX-03: should_abort轮询回调(心跳租约丢失标志) — 写chunk的清点/批次/循环间都要检查,
    租约过期后旧worker不得继续写入/覆盖(命中即抛LeaseLostError, 调用方按租约丢失收尾)."""
    from src.core.config import get_settings
    from src.storage.factory import build_object_store
    from src.storage.repositories import ChunkRepository

    def _fence() -> None:
        if should_abort is not None and should_abort():
            from apps.worker.errors import LeaseLostError
            raise LeaseLostError(f"version={version_id} 写入中途租约被接管, 中止剩余写入")

    s = settings or get_settings()
    store = oss_store or build_object_store(s)

    parsed_data = await store.get(parsed_key)
    parsed_content = parsed_data.decode()

    chunks_data = split_parent_child(parsed_content, version_id=version_id)
    if len(chunks_data) > s.worker_max_chunks:
        raise ValueError(f"切块数{len(chunks_data)}超过上限{s.worker_max_chunks}(疑似坏文档), 中止入库")

    chunks_with_vectors = await embed_chunks(chunks_data, settings=s, embedder=embedder)

    from src.storage.qdrant_store import QdrantWriter
    q = qdrant or QdrantWriter(cfg=s.qdrant_cfg)
    await q.ensure_collection_async()

    points = []
    for chunk in chunks_with_vectors:
        points.append({
            "id": chunk["id"],
            "dense_vector": chunk["dense_vector"],
            "sparse_text": chunk["sparse_text"],
            "payload": {
                "tenant_id": tenant_id,
                "kb_id": kb_id,
                "document_id": document_id or version_id,  # ponytail: 真document_id(修原误写version_id的bug); 兜底version_id兼容旧调用
                "version_id": version_id,
                "parent_id": chunk["parent_id"],
                "page": chunk["locator"]["page"],
                "heading_path": [],
                "active_version_id": version_id,
                "acl_tags": ["default"],
                "content": chunk["content"],  # ponytail: child原文入payload, 检索零IO直取(省OSS回拉; parent过大仍留OSS)
            },
        })

    # WP-03幂等: 先清上次尝试残留, 再全量写(重放不产生重复可见chunks)
    from src.storage.mysql import MySQLStore
    mysql_store = mysql or MySQLStore(cfg=s.mysql_cfg)
    if mysql is None and not mysql_store.pool:
        await mysql_store.connect()
    try:
        chunk_repo = ChunkRepository(mysql_store)
        _fence()  # FIX-03: 清理旧attempt前
        await _clear_previous_attempt(version_id, store, q, chunk_repo)
        _fence()  # FIX-03: upsert前(清完旧数据到写入新点之间是双owner竞态最危险的窗口)
        await q.insert_chunks(points)

        # ponytail: W3.2 父块单独落OSS(per parent_id), 供检索parent expansion
        seen_parents = set()
        for chunk in chunks_with_vectors:
            _fence()  # FIX-03: 父块写循环批次间
            pid = chunk.get("parent_id")
            if pid and pid not in seen_parents and chunk.get("parent_content"):
                await store.put(f"parent_chunks/{pid}.txt", chunk["parent_content"].encode())
                seen_parents.add(pid)

        for chunk in chunks_with_vectors:
            _fence()  # FIX-03: child chunk写循环逐条
            chunk_oss_key = f"chunks/{version_id}/{chunk['id']}.txt"
            await store.put(chunk_oss_key, chunk["content"].encode())
            # MySQL没有数组,heading_path转为JSON字符串
            await chunk_repo.insert(
                chunk_id=chunk["id"],
                version_id=version_id,
                parent_id=chunk["parent_id"],
                page=chunk["locator"]["page"],
                heading_path="[]",
                content_hash=chunk["content_hash"],
                oss_key=chunk_oss_key,
            )
    finally:
        if mysql is None and mysql_store.pool:
            await mysql_store.close()  # WP-03: 自建连接必须try/finally释放

    return {
        "version_id": version_id,
        "indexed_count": len(chunks_with_vectors),
        "status": "indexed",
    }
