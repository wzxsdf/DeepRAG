# ponytail: hybrid检索 - dense(BGE-M3) + Qdrant原生BM25 + 加权RRF, 命中后从OSS拉文本+父块

import asyncio
from typing import List

from src.storage.protocol import RetrievalFilter, RetrievedDocument
from src.storage.qdrant_store import QdrantWriter
from src.storage.mysql import MySQLStore
from src.retrieval.embedder import embed_query
from src.core.config import get_settings
from src.core.env import load_project_env

load_project_env()


class HybridRetriever:
    """实现 Retriever Protocol. dense + BM25 服务端加权 RRF 融合."""

    def __init__(self, qdrant=None, oss=None, mysql=None, settings=None, resolve_active_versions: bool = True):
        # ponytail: 阶段5 — 存储实例注入(依赖倒置, lifespan建共享实例); None则settings兜底(兼容scripts)
        self._settings = settings or get_settings()
        self.qdrant = qdrant or QdrantWriter(cfg=self._settings.qdrant_cfg)
        # ponytail: oss兜底走工厂(20261204, 按STORAGE_BACKEND装配); 原硬绑OssStore在local后端下错误
        from src.storage.factory import build_object_store
        self.oss = oss or build_object_store(self._settings)
        self._mysql_store = mysql or MySQLStore(cfg=self._settings.mysql_cfg)
        self._resolve_active_versions = resolve_active_versions

    async def _resolve_active_version_ids(
        self,
        tenant_id: str,
        kb_ids: list[str] | None,
    ) -> list[str] | None:
        """从元数据解析活动版本，旧评估数据无元数据时保持兼容."""
        try:
            from src.storage.repositories import DocumentRepository

            if self._mysql_store.pool is None:
                await self._mysql_store.connect()
            version_ids = await DocumentRepository(self._mysql_store).get_active_version_ids(
                tenant_id, kb_ids)
            return version_ids
        except Exception as e:
            from src.core.logging import log
            log.warning("active_version_resolution_skipped", error=type(e).__name__, msg=str(e))
            return None

    async def retrieve(self, query: str, filters: RetrievalFilter, top_k: int) -> List[RetrievedDocument]:
        dense = await embed_query(query)
        active_version_ids = filters.active_version_ids
        if (self._resolve_active_versions and not filters.active_version_id
                and active_version_ids is None):
            active_version_ids = await self._resolve_active_version_ids(
                filters.tenant_id, filters.kb_ids)
        if filters.active_version_id:
            active_version_ids = None
        res = await self.qdrant.query_hybrid_async(
            dense_vec=dense, query_text=query, tenant_id=filters.tenant_id, kb_ids=filters.kb_ids,
            limit=top_k, acl_tags=filters.acl_tags,
            active_version_id=filters.active_version_id,
            active_version_ids=active_version_ids,
            weights=[1.0 - self._settings.retrieval_sparse_weight,
                     self._settings.retrieval_sparse_weight],  # ponytail: 扫参定0.15(≈dense最优), 见config注释
        )

        # ponytail: content优先取Qdrant payload(零IO); 仅老数据(无content payload)才查MySQL回拉OSS。
        # parent内容仍从OSS取(parent_id在payload, 大文本不入payload)。新数据路径零MySQL、零content-IO。
        async def _get(key: str) -> str:
            try:
                return (await self.oss.get(key)).decode(errors="replace")
            except Exception as e:
                # ponytail: 20261206 由静默改告警 — 对象存储不可达时(如宿主机进程连Docker全栈: 对象在容器卷里)
                # 原样吞掉=父块上下文整批丢失却照常出答案(e2e实测5/5命中无父块, 无任何报错)
                from src.core.logging import log
                log.warning("object_fetch_failed", key=key, error=type(e).__name__, msg=str(e)[:200])
                return ""

        parent_ids = {(p.payload or {}).get("parent_id") for p in res}
        parent_ids.discard(None)
        parent_tasks = {pid: asyncio.ensure_future(_get(f"parent_chunks/{pid}.txt")) for pid in parent_ids}

        # 老数据fallback: payload无content的chunk才查MySQL取oss_key再拉OSS(新数据此块跳过)
        need_mysql = [str(p.id) for p in res if not (p.payload or {}).get("content")]
        content_tasks: dict[str, asyncio.Task] = {}
        if need_mysql:
            # ponytail: 共享mysql已connect(lifespan)或lazy connect(scripts); 不每次connect/close
            if self._mysql_store.pool is None:
                await self._mysql_store.connect()
            ph = ",".join(["%s"] * len(need_mysql))
            rows = await self._mysql_store.fetch(f"SELECT id, oss_key FROM chunks WHERE id IN ({ph})", *need_mysql)
            for r in rows:
                if r.get("oss_key"):
                    content_tasks[r["id"]] = asyncio.ensure_future(_get(r["oss_key"]))

        pmap = dict(zip(parent_tasks.keys(), await asyncio.gather(*parent_tasks.values()))) if parent_tasks else {}
        cmap = dict(zip(content_tasks.keys(), await asyncio.gather(*content_tasks.values()))) if content_tasks else {}

        docs: List[RetrievedDocument] = []
        for p in res:
            pl = p.payload or {}
            cid = str(p.id)
            content = pl.get("content") or cmap.get(cid, "")
            docs.append(RetrievedDocument(
                chunk_id=cid,
                document_id=pl.get("document_id", ""),
                version_id=pl.get("version_id", ""),
                parent_id=pl.get("parent_id"),
                content=content,
                locator={"page": pl.get("page", 0), "heading_path": pl.get("heading_path", [])},
                score=p.score,
                retrieval_source="hybrid_rrf",
                parent_content=pmap.get(pl.get("parent_id"), ""),
                kb_id=pl.get("kb_id") or "",
            ))
        return docs
