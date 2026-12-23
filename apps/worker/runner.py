# ponytail: 独立入库worker(WP-03, 20261223) — indexing_jobs为任务真相源, 本进程轮询认领执行.
# 与API进程解耦: API confirm只落PENDING任务, 不再依赖进程内BackgroundTasks作为唯一执行者.
# 调度语义: at-least-once + 幂等执行(不声称exactly-once):
#   - 原子认领(等价单条UPDATE): PENDING到期 或 RUNNING租约过期的任务, 多worker并发只有一个赢
#   - 租约+heartbeat: 认领即记worker_id/lease_expires_at, 处理期间定时续租; 进程被杀后租约过期
#     → 任务重新可认领(崩溃恢复); 关键阶段前 fencing 校验租约仍在, 丢了立即中止(防双写)
#   - 幂等: deterministic_id(version,kind,seq) + 写前清理本version旧数据 — 重放不产生重复chunks
#   - 原子发布: version INDEXED + active指针切换 + job SUCCESS 单事务; 文档被删则取消且清点(不复活数据)
#   - 重试: 暂时失败→指数退避回PENDING; 超过job_max_attempts→version/job终态FAILED(可读error),
#     owner可经 POST /documents/{id}/retry 或 deeprag重置后重新入队

import asyncio
import os
import socket
import uuid
from typing import Any


class LeaseLostError(Exception):
    """租约已被其他worker接管(心跳续租0行) — 当前处理必须立即中止."""


class IngestionWorker:
    def __init__(self, settings: Any = None, mysql: Any = None, qdrant: Any = None, oss: Any = None):
        from src.core.config import get_settings
        self.settings = settings or get_settings()
        self._mysql = mysql          # 可注入(单测假对象); None→惰性连接
        self._qdrant = qdrant
        self._oss = oss
        # worker标识: 主机+pid+随机段 — 重启即新id, 旧进程的租约按过期时间自然回收
        self.worker_id = f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"

    async def _db(self):
        if self._mysql is None:
            from src.storage.mysql import MySQLStore
            self._mysql = MySQLStore(cfg=self.settings.mysql_cfg)
            await self._mysql.connect()
        return self._mysql

    async def claim_next(self) -> dict | None:
        """原子认领下一条可执行任务(见IndexingJobRepository.claim_next)."""
        from src.storage.repositories import IndexingJobRepository
        mysql = await self._db()
        return await IndexingJobRepository(mysql).claim_next(
            self.worker_id, self.settings.worker_lease_seconds)

    async def _ensure_lease(self, job_id: str) -> None:
        """fencing: 续租失败(0行)=已被接管 → 中止. 每个重阶段开始前调用."""
        from src.storage.repositories import IndexingJobRepository
        mysql = await self._db()
        if not await IndexingJobRepository(mysql).heartbeat(
                job_id, self.worker_id, self.settings.worker_lease_seconds):
            raise LeaseLostError(f"job={job_id} 租约已被接管, 中止本次处理")

    async def _load_context(self, version_id: str) -> dict | None:
        """version→document→kb上下文(oss_key/document_id/kb_id/tenant_id/软删标记)."""
        mysql = await self._db()
        r = await mysql.fetchrow(
            "SELECT v.oss_key, v.document_id, d.kb_id, d.deleted_at, k.tenant_id "
            "FROM document_versions v "
            "JOIN documents d ON d.id=v.document_id "
            "LEFT JOIN knowledge_bases k ON k.id=d.kb_id "
            "WHERE v.id=%s", version_id)
        return dict(r) if r else None

    async def _cancel_job(self, job_id: str, version_id: str, reason: str) -> str:
        """文档被删/丢失: 任务终态取消 + 清掉本version可能已写的半截数据(迟到的worker不复活数据)."""
        from src.storage.repositories import ChunkRepository, IndexingJobRepository
        mysql = await self._db()
        await IndexingJobRepository(mysql).mark_failed(job_id, self.worker_id, reason)
        qdrant = await self._qdrant_client()
        await qdrant.delete_by_version(version_id)
        await ChunkRepository(mysql).delete_by_version(version_id)
        return "CANCELLED"

    async def _qdrant_client(self):
        from src.storage.qdrant_store import QdrantWriter
        if self._qdrant is None:
            self._qdrant = QdrantWriter(cfg=self.settings.qdrant_cfg)
        return self._qdrant

    async def _oss_client(self):
        from src.storage.factory import build_object_store
        if self._oss is None:
            self._oss = build_object_store(self.settings)
        return self._oss

    async def _heartbeat_loop(self, job_id: str, stop: asyncio.Event):
        """处理期间定时续租; 续租0行只置标志(精确中止由阶段间_ensure_lease执行)."""
        from src.storage.repositories import IndexingJobRepository
        mysql = await self._db()
        repo = IndexingJobRepository(mysql)
        while not stop.is_set():
            try:
                await asyncio.wait_for(stop.wait(), timeout=self.settings.worker_heartbeat_seconds)
            except asyncio.TimeoutError:
                pass
            if stop.is_set():
                return
            try:
                await repo.heartbeat(job_id, self.worker_id, self.settings.worker_lease_seconds)
            except Exception:
                pass  # 单次续租失败不致命(租约仍有余量); 连续失败由阶段间fencing兜底

    async def process_job(self, job: dict) -> str:
        """执行单个任务: 解析→索引→原子发布. 返回SUCCESS/RETRY_SCHEDULED/FAILED/CANCELLED.
        异常按attempts分流: 未超限→退避重试(PENDING+next_run_at); 超限→终态FAILED."""
        from apps.worker.ingestion_core import index_chunks_to_qdrant, parse_document_from_oss
        from src.storage.repositories import (
            DocumentVersionRepository,
            IndexingJobRepository,
        )

        s = self.settings
        mysql = await self._db()
        jobs = IndexingJobRepository(mysql)
        versions = DocumentVersionRepository(mysql)
        job_id, version_id = job["id"], job["version_id"]
        attempts = int(job.get("attempts") or 1)

        ctx = await self._load_context(version_id)
        if not ctx:
            await jobs.mark_failed(job_id, self.worker_id, "关联的文档版本已不存在(可能已被清理)")
            return "FAILED"
        if ctx.get("deleted_at"):
            return await self._cancel_job(job_id, version_id, "文档已删除, 任务取消")

        stop = asyncio.Event()
        hb = asyncio.create_task(self._heartbeat_loop(job_id, stop))
        try:
            await self._ensure_lease(job_id)
            await versions.update_status(version_id, "PARSING")
            await jobs.update(job_id, "RUNNING", stage="PARSING")
            oss = await self._oss_client()
            parsed = await parse_document_from_oss(version_id, ctx["oss_key"], oss_store=oss)

            await self._ensure_lease(job_id)
            if (await self._load_context(version_id) or {}).get("deleted_at"):
                return await self._cancel_job(job_id, version_id, "文档已删除, 任务取消")
            await versions.update_status(version_id, "INDEXING")
            await jobs.update(job_id, "RUNNING", stage="INDEXING")
            await index_chunks_to_qdrant(
                version_id, parsed["parsed_key"], kb_id=ctx.get("kb_id") or "default",
                document_id=ctx.get("document_id") or "", tenant_id=ctx.get("tenant_id") or "default",
                oss_store=oss, qdrant=await self._qdrant_client(), mysql=mysql, settings=s)

            await self._ensure_lease(job_id)
            # 发布前终检: 文档被删→取消并清点(不复活数据)
            latest = await self._load_context(version_id)
            if not latest or latest.get("deleted_at"):
                return await self._cancel_job(job_id, version_id, "文档已删除, 任务取消")
            # WP-03原子发布(单事务): version INDEXED + active指针 + job SUCCESS(清租约)
            rowcounts = await self._publish_success(job_id, version_id, latest["document_id"])
            if rowcounts[1] == 1 and rowcounts[2] == 1:
                from src.cache import get_hybrid_cache
                await get_hybrid_cache().invalidate_scope(ctx.get("tenant_id") or "default")
                return "SUCCESS"
            if rowcounts[1] == 1 and rowcounts[2] == 0:
                # SUCCESS守卫0行=租约已被接管(指针却是我们切的) — 新owner会重放收敛(deterministic id),
                # 此处绝不能再动数据(删点会清掉新owner刚写的)
                return "LEASE_LOST"
            # 指针切换0行=文档在事务前被删(竞态) → 清掉本attempt孤儿点
            return await self._cancel_job(job_id, version_id, "发布冲突(文档已删除), 任务取消")
        except LeaseLostError:
            return "LEASE_LOST"  # 新owner已接管, 不再改状态
        except asyncio.CancelledError:
            raise
        except Exception as e:
            error = f"{type(e).__name__}: {e}"
            if attempts >= s.job_max_attempts:
                # 终态: job FAILED + version FAILED(单事务, 可读error供前端/重试入口展示)
                await mysql.execute_transaction([
                    ("UPDATE indexing_jobs SET status='FAILED', stage='FAILED', error_msg=%s, "
                     "worker_id=NULL, lease_expires_at=NULL, next_run_at=NULL "
                     "WHERE id=%s AND worker_id=%s AND status='RUNNING'",
                     (error[:2000], job_id, self.worker_id)),
                    ("UPDATE document_versions SET status='FAILED' WHERE id=%s", (version_id,)),
                ])
                return "FAILED"
            delay = min(s.job_backoff_base_seconds * (2 ** (attempts - 1)), 3600)
            await jobs.schedule_retry(job_id, self.worker_id, error, delay)
            await versions.update_status(version_id, "PENDING")
            return "RETRY_SCHEDULED"
        finally:
            stop.set()
            hb.cancel()

    async def _publish_success(self, job_id: str, version_id: str, document_id: str) -> list[int]:
        """单事务发布: 只允许INDEXED版本切换active指针(语义与set_active_version一致); 返回各语句rowcount."""
        mysql = await self._db()
        return await mysql.execute_transaction([
            ("UPDATE document_versions SET status='INDEXED' WHERE id=%s", (version_id,)),
            ("UPDATE documents d JOIN document_versions v ON v.document_id=d.id "
             "SET d.active_version_id=%s WHERE d.id=%s AND v.id=%s AND v.status IN ('INDEXED','READY') "
             "AND d.deleted_at IS NULL", (version_id, document_id, version_id)),
            ("UPDATE indexing_jobs SET status='SUCCESS', stage='READY', error_msg=NULL, "
             "worker_id=NULL, lease_expires_at=NULL, next_run_at=NULL "
             "WHERE id=%s AND worker_id=%s AND status='RUNNING'", (job_id, self.worker_id)),
        ])

    async def run_once(self) -> bool:
        """认领并处理一条任务. False=本轮无可执行任务(调用方按poll间隔休眠)."""
        job = await self.claim_next()
        if not job:
            return False
        outcome = await self.process_job(job)
        from src.core.logging import log
        log.info("worker_job_done", job_id=job["id"], version_id=job["version_id"],
                 attempts=job.get("attempts"), outcome=outcome, worker=self.worker_id)
        return True

    async def run_forever(self):
        from src.core.logging import log
        log.info("worker_started", worker=self.worker_id,
                 poll_interval=self.settings.worker_poll_interval_seconds,
                 lease=self.settings.worker_lease_seconds, max_attempts=self.settings.job_max_attempts)
        while True:
            try:
                progressed = await self.run_once()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # 认领/记账层异常不退出(下一轮再试)
                log.warning("worker_loop_error", worker=self.worker_id,
                            error=type(e).__name__, msg=str(e))
                progressed = False
            if not progressed:
                await asyncio.sleep(self.settings.worker_poll_interval_seconds)


def main():
    """python -m apps.worker.runner / deeprag worker 入口."""
    from src.core.logging import setup_logging
    setup_logging()
    from src.core.env import load_project_env
    load_project_env()
    asyncio.run(IngestionWorker().run_forever())


if __name__ == "__main__":
    main()
