# ponytail: 异步入库(BackgroundTasks, 非Celery) - 复用ingestion_core(PyMuPDF+SiliconFlow+Qdrant BM25)
# 注: 原Celery方案因redis-py 8.0 RESP3 + 远程Redis(云代理)HELLO不兼容放弃, 改API进程内异步

import os

from src.core.env import load_project_env

load_project_env()


async def _update_status(version_id, version_status, job_status=None, error=None, job_stage=None):
    """更新 document_versions + indexing_jobs 状态(经Repository). job_stage随版本阶段推进(修复stage永停PARSING)."""
    from src.storage.mysql import MySQLStore
    from src.storage.repositories import DocumentVersionRepository, IndexingJobRepository
    mysql = MySQLStore(host=os.getenv("MYSQL_HOST"), port=int(os.getenv("MYSQL_PORT")),
                       db=os.getenv("MYSQL_DATABASE", os.getenv("MYSQL_DB", "deeprag")),
                       user=os.getenv("MYSQL_USER"), password=os.getenv("MYSQL_PASSWORD"))
    await mysql.connect()
    try:
        await DocumentVersionRepository(mysql).update_status(version_id, version_status)
        if job_status:
            await IndexingJobRepository(mysql).update_by_version(version_id, job_status, error, stage=job_stage)
    finally:
        await mysql.close()


async def ingest_document(version_id: str, oss_key: str, kb_id: str = "default", document_id: str = "", tenant_id: str = "default"):
    """完整入库并在成功后原子激活版本、失效租户查询缓存."""
    from apps.worker.ingestion_core import index_chunks_to_qdrant, parse_document_from_oss
    try:
        await _update_status(version_id, "PARSING", "RUNNING", job_stage="PARSING")
        parsed = await parse_document_from_oss(version_id, oss_key)
        await _update_status(version_id, "INDEXING", "RUNNING", job_stage="INDEXING")
        await index_chunks_to_qdrant(version_id, parsed["parsed_key"], kb_id=kb_id, document_id=document_id,
                                     tenant_id=tenant_id)
        await _update_status(version_id, "INDEXED", "RUNNING", job_stage="INDEXED")
        from src.cache import get_hybrid_cache
        from src.storage.mysql import MySQLStore
        from src.storage.repositories import DocumentRepository
        mysql = MySQLStore(host=os.getenv("MYSQL_HOST"), port=int(os.getenv("MYSQL_PORT")),
                           db=os.getenv("MYSQL_DATABASE", os.getenv("MYSQL_DB", "deeprag")),
                           user=os.getenv("MYSQL_USER"), password=os.getenv("MYSQL_PASSWORD"))
        await mysql.connect()
        try:
            updated = await DocumentRepository(mysql).set_active_version(document_id, version_id)
            if not updated:
                raise RuntimeError(f"active version switch failed: document={document_id}, version={version_id}")
        finally:
            await mysql.close()
        await get_hybrid_cache().invalidate_scope(tenant_id)
        await _update_status(version_id, "INDEXED", "SUCCESS", job_stage="READY")
    except Exception as e:
        await _update_status(version_id, "FAILED", "FAILED", str(e)[:500], job_stage="FAILED")
