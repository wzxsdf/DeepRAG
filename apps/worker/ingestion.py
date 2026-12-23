# ponytail: 入库兼容入口(WP-03后API不再调用 — 独立worker见runner.py; 本模块保留给脚本/评测直跑,
# 行为=一次性完整入库, 无任务claim/重试语义). 配置走Settings(原os.getenv散读已收口), 连接try/finally释放.


from src.core.env import load_project_env

load_project_env()


async def ingest_document(version_id: str, oss_key: str, kb_id: str = "default", document_id: str = "",
                          tenant_id: str = "default", mysql=None, qdrant=None, oss_store=None,
                          settings=None):
    """完整入库并在成功后原子激活版本、失效租户查询缓存(脚本/评测用一次性执行路径).
    WP-03: 依赖可注入(单测假对象); 生产任务调度请用 apps.worker.runner.IngestionWorker."""
    from src.core.config import get_settings
    from src.storage.mysql import MySQLStore
    from src.storage.repositories import DocumentVersionRepository, IndexingJobRepository

    s = settings or get_settings()
    own_mysql = mysql is None
    if own_mysql:
        mysql = MySQLStore(cfg=s.mysql_cfg)
        await mysql.connect()
    try:
        versions = DocumentVersionRepository(mysql)
        jobs = IndexingJobRepository(mysql)
        try:
            await versions.update_status(version_id, "PARSING")
            await jobs.update_by_version(version_id, "RUNNING", stage="PARSING")
            from apps.worker.ingestion_core import index_chunks_to_qdrant, parse_document_from_oss
            from src.storage.factory import build_object_store
            store = oss_store or build_object_store(s)
            parsed = await parse_document_from_oss(version_id, oss_key, oss_store=store)
            await versions.update_status(version_id, "INDEXING")
            await jobs.update_by_version(version_id, "RUNNING", stage="INDEXING")
            await index_chunks_to_qdrant(version_id, parsed["parsed_key"], kb_id=kb_id, document_id=document_id,
                                         tenant_id=tenant_id, oss_store=store, qdrant=qdrant, mysql=mysql,
                                         settings=s)
            await versions.update_status(version_id, "INDEXED")
            await jobs.update_by_version(version_id, "RUNNING", stage="INDEXED")
            from src.storage.repositories import DocumentRepository
            updated = await DocumentRepository(mysql).set_active_version(document_id, version_id)
            if not updated:
                raise RuntimeError(f"active version switch failed: document={document_id}, version={version_id}")
            from src.cache import get_hybrid_cache
            await get_hybrid_cache().invalidate_scope(tenant_id)
            await versions.update_status(version_id, "INDEXED")
            await jobs.update_by_version(version_id, "SUCCESS", stage="READY")
        except Exception as e:
            await versions.update_status(version_id, "FAILED")
            await jobs.update_by_version(version_id, "FAILED", str(e)[:500], stage="FAILED")
            raise
    finally:
        if own_mysql:
            await mysql.close()  # WP-03: 自建连接必须try/finally释放
