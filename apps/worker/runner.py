# ponytail: 独立入库worker(WP-03, 20261223; FIX-03按真实MySQL验收重写fencing) —
# indexing_jobs为任务真相源, 本进程轮询认领执行.
# 与API进程解耦: API confirm只落PENDING任务, 不再依赖进程内BackgroundTasks作为唯一执行者.
# 调度语义: at-least-once + 幂等执行(不声称exactly-once):
#   - 原子认领: 事务内 SELECT...FOR UPDATE SKIP LOCKED 取精确id再按主键更新/取回
#     (旧实现派生表UPDATE缺参数, 真实MySQL TypeError永远认领不到; 返回按worker_id猜行有歧义)
#   - 租约+heartbeat: 认领即记worker_id/lease_expires_at, 处理期间定时续租; 进程被杀后租约过期
#     → 任务重新可认领(崩溃恢复); 关键阶段前 fencing 校验租约仍在, 心跳丢失置共享标志
#     → 写chunk循环批次间也检查(不止阶段边界), 丢了立即中止(防双写)
#   - fencing判据用事务内显式SELECT...FOR UPDATE(行存在+归属+RUNNING+租约>DB NOW()),
#     不用UPDATE rowcount推断 — 未开FOUND_ROWS时无变化更新也是0, 曾把[0,0,1]误判成文档已删
#     而把SUCCESS版本的chunks删光(验收在真实MySQL复现的数据丢失)
#   - 幂等: deterministic_id(version,kind,seq) + 写前清理本version数据 — 重放不产生重复chunks
#   - 原子发布: 先证明发布权再写 version INDEXED + active指针 + job SUCCESS 单事务(幂等收敛);
#     非所有者→LEASE_LOST回滚绝不清点; 文档被删→取消且清点(仅当前owner, 不复活数据)
#   - 重试: 暂时失败→指数退避回PENDING; 超过job_max_attempts→version/job终态FAILED(可读error),
#     全部fenced到本worker仍拥有任务 — 0行即已被接管, 不再无条件改version干扰新owner

import asyncio
import os
import socket
import time
import uuid
from typing import Any

from apps.worker.errors import LeaseLostError

_HEARTBEAT_MAX_CONSECUTIVE_ERRORS = 3  # 连续续租异常达阈值 → 视同租约丢失(宁可中止重做, 不可盲写)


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
        """FIX-03: 先connect成功再赋值 — 旧实现先赋值后connect, connect抛错后pool=None永不重连."""
        if self._mysql is None:
            from src.storage.mysql import MySQLStore
            store = MySQLStore(cfg=self.settings.mysql_cfg)
            await store.connect()  # 失败抛错, self._mysql保持None → 下一轮重新连接
            self._mysql = store
        return self._mysql

    async def _write_heartbeat(self, mysql) -> None:
        """进程存活心跳（unix 秒）写 quota_counters；告警检查据此发现 worker 下线."""
        try:
            await mysql.execute(
                "INSERT INTO quota_counters (counter_key, used_value) "
                "VALUES ('ops:worker:heartbeat', %s) "
                "ON DUPLICATE KEY UPDATE used_value=VALUES(used_value)", int(time.time()))
        except Exception as e:
            from src.core.logging import log

            log.warning("worker_heartbeat_write_failed", error=type(e).__name__, msg=str(e)[:120])

    async def claim_next(self) -> dict | None:
        """原子认领下一条可执行任务(见IndexingJobRepository.claim_next)."""
        from src.storage.repositories import IndexingJobRepository
        mysql = await self._db()
        return await IndexingJobRepository(mysql).claim_next(
            self.worker_id, self.settings.worker_lease_seconds,
            max_running_per_user=getattr(self.settings, "worker_max_running_per_user", 0))

    async def _ensure_lease(self, job_id: str) -> None:
        """fencing: 续租失败(0行)=已被接管 → 中止. 每个重阶段开始前调用."""
        from src.storage.repositories import IndexingJobRepository
        mysql = await self._db()
        if not await IndexingJobRepository(mysql).heartbeat(
                job_id, self.worker_id, self.settings.worker_lease_seconds):
            raise LeaseLostError(f"job={job_id} 租约已被接管, 中止本次处理")

    async def _load_context(self, version_id: str) -> dict | None:
        """version→document→kb上下文(oss_key/file_size/sha256/document_id/kb_id/tenant_id/软删标记).
        FIX-04: 带出file_size/sha256 — worker解析前对确认区对象重验(确认后被覆盖的内容在此拒绝)."""
        mysql = await self._db()
        r = await mysql.fetchrow(
            "SELECT v.oss_key, v.file_size, v.sha256, v.document_id, d.kb_id, d.deleted_at, "
            "k.tenant_id, k.owner_id, "
            # 账号停用/注销后，即使任务已认领也不得继续发布：
            # 私有库看 owner，公共库（owner_id=NULL）看该版本的上传入（upload_tickets）。
            "(SELECT u.is_active FROM users u WHERE u.id=k.owner_id) AS owner_active, "
            "(SELECT u.is_active FROM upload_tickets t JOIN users u ON u.id=t.user_id "
            " WHERE t.version_id=v.id LIMIT 1) AS uploader_active "
            "FROM document_versions v "
            "JOIN documents d ON d.id=v.document_id "
            "LEFT JOIN knowledge_bases k ON k.id=d.kb_id "
            "WHERE v.id=%s", version_id)
        return dict(r) if r else None

    async def _cancel_job(self, job_id: str, version_id: str, reason: str) -> str:
        """文档被删/丢失: FIX-03 — 先原子取得取消所有权(try_mark_cancelled: 仅当任务仍归属本worker
        且RUNNING有租约), 真正改了任务状态才清点; 已SUCCESS/被接管/租约过期→绝不动数据
        (旧实现mark_failed可能0行仍无条件删Qdrant/chunks, 曾删光SUCCESS版本数据)."""
        from src.storage.repositories import ChunkRepository, IndexingJobRepository
        mysql = await self._db()
        if not await IndexingJobRepository(mysql).try_mark_cancelled(job_id, self.worker_id, reason):
            return "LEASE_LOST"  # 状态已终态或被别人接管: 不写入不复活不清理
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

    async def _heartbeat_loop(self, job_id: str, stop: asyncio.Event, lease_lost: asyncio.Event):
        """处理期间定时续租. FIX-03: 续租False(已被接管/过期)立即置lease_lost并退出 —
        主处理在阶段边界与写循环批次间轮询该标志尽快中止; 连续异常达阈值同样置位
        (连接故障时宁可中止由新owner重做, 不可盲写覆盖)."""
        from src.storage.repositories import IndexingJobRepository
        mysql = await self._db()
        repo = IndexingJobRepository(mysql)
        consecutive_errors = 0
        while not stop.is_set():
            try:
                await asyncio.wait_for(stop.wait(), timeout=self.settings.worker_heartbeat_seconds)
            except asyncio.TimeoutError:
                pass
            if stop.is_set():
                return
            try:
                renewed = await repo.heartbeat(job_id, self.worker_id, self.settings.worker_lease_seconds)
                consecutive_errors = 0
                if not renewed:
                    lease_lost.set()  # 0行归属判定=任务已归他人: 主处理尽快中止, 不再写任何数据
                    return
            except Exception:
                consecutive_errors += 1
                if consecutive_errors >= _HEARTBEAT_MAX_CONSECUTIVE_ERRORS:
                    lease_lost.set()
                    return

    @staticmethod
    def _check_fence(lease_lost: asyncio.Event, job_id: str) -> None:
        """FIX-03: 心跳丢失标志的即时中止点(阶段边界之外补充; 写循环批次间由should_abort回调轮询)."""
        if lease_lost.is_set():
            raise LeaseLostError(f"job={job_id} 心跳续租失败(租约已被接管/连续异常), 中止本次处理")

    async def process_job(self, job: dict) -> str:
        """执行单个任务: 解析→索引→fenced原子发布. 返回SUCCESS/RETRY_SCHEDULED/FAILED/CANCELLED/
        LEASE_LOST(已被接管, 未写任何数据). 异常按attempts分流: 未超限→退避重试; 超限→fenced终态FAILED."""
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
            # fenced: 0行=已被接管 → 不得置终态(新owner可能正在处理)
            marked = await jobs.mark_failed(job_id, self.worker_id, "关联的文档版本已不存在(可能已被清理)")
            return "FAILED" if marked else "LEASE_LOST"
        if ctx.get("deleted_at"):
            return await self._cancel_job(job_id, version_id, "文档已删除, 任务取消")
        if ctx.get("owner_active") in (0, False) or ctx.get("uploader_active") in (0, False):
            return await self._cancel_job(job_id, version_id, "账号已停用, 任务取消")

        stop = asyncio.Event()
        lease_lost = asyncio.Event()
        hb = asyncio.create_task(self._heartbeat_loop(job_id, stop, lease_lost))
        usage_token = None
        usage_collector = None
        if ctx.get("owner_id"):
            from src.security.usage import begin_usage_collection
            usage_collector, usage_token = begin_usage_collection(ctx["owner_id"], job_id)
        try:
            await self._ensure_lease(job_id)
            await versions.update_status(version_id, "PARSING")
            await jobs.update(job_id, "RUNNING", stage="PARSING")
            oss = await self._oss_client()
            # FIX-04: 解析前重验确认区对象(存在/大小/SHA-256/PDF魔数) — 确认后被覆盖的内容在此拒绝,
            # job以可读error失败且不改旧活跃版本; validate失败属明确失败, 不再继续解析可疑字节
            from apps.worker.ingestion_core import ensure_object_matches
            await ensure_object_matches(oss, ctx["oss_key"],
                                        file_size=ctx.get("file_size"), sha256=ctx.get("sha256"))
            parsed = await parse_document_from_oss(version_id, ctx["oss_key"], oss_store=oss)

            self._check_fence(lease_lost, job_id)  # FIX-03: 心跳标志即时中止
            await self._ensure_lease(job_id)
            if (await self._load_context(version_id) or {}).get("deleted_at"):
                return await self._cancel_job(job_id, version_id, "文档已删除, 任务取消")
            await versions.update_status(version_id, "INDEXING")
            await jobs.update(job_id, "RUNNING", stage="INDEXING")
            await index_chunks_to_qdrant(
                version_id, parsed["parsed_key"], kb_id=ctx.get("kb_id") or "default",
                document_id=ctx.get("document_id") or "", tenant_id=ctx.get("tenant_id") or "default",
                oss_store=oss, qdrant=await self._qdrant_client(), mysql=mysql, settings=s,
                should_abort=lease_lost.is_set)  # FIX-03: 写循环批次间fencing检查

            self._check_fence(lease_lost, job_id)
            await self._ensure_lease(job_id)
            # 发布前终检: 文档被删→取消并清点(不复活数据)
            latest = await self._load_context(version_id)
            if not latest or latest.get("deleted_at"):
                return await self._cancel_job(job_id, version_id, "文档已删除, 任务取消")
            # FIX-03 fenced原子发布: 事务内显式证明发布权再写; 返回SUCCESS/LEASE_LOST/DOC_DELETED
            outcome = await self._publish_success(job_id, version_id, latest["document_id"])
            if outcome == "DOC_DELETED":
                # 发布竞态窗口内文档被删且仍持有效租约 → 走所有权保护的取消+清点
                return await self._cancel_job(job_id, version_id, "发布冲突(文档已删除), 任务取消")
            if outcome == "OWNER_DISABLED":
                # 处理期间账号被管理员停用/注销 → 回滚发布并清理本次写入
                return await self._cancel_job(job_id, version_id, "账号已停用, 任务取消")
            if outcome == "SUCCESS":
                from src.cache import get_hybrid_cache
                await get_hybrid_cache(mysql=mysql).invalidate_scope(
                    ctx.get("tenant_id") or "default")  # FIX-05: DB权威世代, 失效跨进程可感知
                return "SUCCESS"
            return "LEASE_LOST"  # 发布权校验失败: 事务已回滚, 不得动任何数据
        except LeaseLostError:
            return "LEASE_LOST"  # 新owner已接管, 不再改状态
        except asyncio.CancelledError:
            raise
        except Exception as e:
            error = f"{type(e).__name__}: {e}"
            if attempts >= s.job_max_attempts:
                # fenced终态: 仅当仍拥有任务才写job FAILED+version FAILED; 0行=被接管→LEASE_LOST
                return "FAILED" if await self._finalize_failed(job_id, version_id, error) else "LEASE_LOST"
            delay = min(s.job_backoff_base_seconds * (2 ** (attempts - 1)), 3600)
            # fenced退避: guard 0行=已被接管 → 绝不再无条件改version(旧实现会干扰新owner)
            if not await jobs.schedule_retry(job_id, self.worker_id, error, delay):
                return "LEASE_LOST"
            await versions.update_status(version_id, "PENDING")
            return "RETRY_SCHEDULED"
        finally:
            stop.set()
            hb.cancel()
            if usage_collector is not None:
                try:
                    from src.core.logging import log
                    from src.security.quotas import QuotaService
                    from src.security.usage import end_usage_collection
                    await QuotaService(mysql).record_usage(
                        ctx["owner_id"], job_id, usage_collector.events)
                except Exception as e:
                    log.warning("worker_usage_record_failed", job_id=job_id,
                                error=type(e).__name__, msg=str(e)[:160])
                finally:
                    end_usage_collection(usage_token)

    async def _publish_success(self, job_id: str, version_id: str, document_id: str) -> str:
        """FIX-03 fenced原子发布: 单事务内先SELECT...FOR UPDATE证明发布权(job行存在+归属本worker
        +RUNNING+租约>DB NOW()), 再写 version INDEXED + active指针 + job SUCCESS 并提交.
        幂等收敛: 有有效租约的当前所有者重复发布同样收敛为SUCCESS(不再依赖rowcount,
        '已是INDEXED/指针已指向'的无变化更新不会误判); 非所有者/租约过期→rollback返回LEASE_LOST,
        绝不清点; 文档已删→rollback返回DOC_DELETED(取消走所有权保护的_cancel_job)."""
        from src.storage.repositories import _owns_job_row
        mysql = await self._db()
        async with mysql.dedicated_conn() as conn:
            await conn.begin()
            try:
                job = await conn.fetchrow(
                    "SELECT status, worker_id, lease_expires_at, NOW() AS db_now "
                    "FROM indexing_jobs WHERE id=%s FOR UPDATE", job_id)
                if not _owns_job_row(job, self.worker_id):
                    await conn.rollback()
                    return "LEASE_LOST"
                doc = await conn.fetchrow(
                    "SELECT deleted_at, "
                    "(SELECT u.is_active FROM knowledge_bases k JOIN users u ON u.id=k.owner_id "
                    " WHERE k.id=documents.kb_id) AS owner_active, "
                    "(SELECT u.is_active FROM upload_tickets t JOIN users u ON u.id=t.user_id "
                    " WHERE t.version_id=%s LIMIT 1) AS uploader_active "
                    "FROM documents WHERE id=%s FOR UPDATE", version_id, document_id)
                if not doc or doc["deleted_at"] is not None:
                    await conn.rollback()
                    return "DOC_DELETED"
                if doc.get("owner_active") in (0, False) or doc.get("uploader_active") in (0, False):
                    await conn.rollback()
                    return "OWNER_DISABLED"
                await conn.execute("UPDATE document_versions SET status='INDEXED' WHERE id=%s", version_id)
                await conn.execute("UPDATE documents SET active_version_id=%s WHERE id=%s",
                                   version_id, document_id)
                await conn.execute(
                    "UPDATE indexing_jobs SET status='SUCCESS', stage='READY', error_msg=NULL, "
                    "worker_id=NULL, lease_expires_at=NULL, next_run_at=NULL WHERE id=%s", job_id)
                await conn.commit()
                return "SUCCESS"
            except Exception:
                await conn.rollback()
                raise

    async def _finalize_failed(self, job_id: str, version_id: str, error: str) -> bool:
        """FIX-03 fenced终态: 事务内先证明所有权才写job FAILED+version FAILED(可读error供前端/重试入口).
        False=已被接管(新owner可能已成功发布) → 不改任何数据, 避免旧owner把新owner的version改FAILED."""
        from src.storage.repositories import _owns_job_row
        mysql = await self._db()
        async with mysql.dedicated_conn() as conn:
            await conn.begin()
            try:
                job = await conn.fetchrow(
                    "SELECT status, worker_id, lease_expires_at, NOW() AS db_now "
                    "FROM indexing_jobs WHERE id=%s FOR UPDATE", job_id)
                if not _owns_job_row(job, self.worker_id):
                    await conn.rollback()
                    return False
                await conn.execute(
                    "UPDATE indexing_jobs SET status='FAILED', stage='FAILED', error_msg=%s, "
                    "worker_id=NULL, lease_expires_at=NULL, next_run_at=NULL WHERE id=%s",
                    error[:2000], job_id)
                await conn.execute("UPDATE document_versions SET status='FAILED' WHERE id=%s", version_id)
                await conn.commit()
                return True
            except Exception:
                await conn.rollback()
                raise

    async def run_once(self) -> bool:
        """认领并处理一条任务. False=本轮无可执行任务(调用方按poll间隔休眠)."""
        # 运维紧急停用：不再认领新任务（即不再发起 Embedding 计费）。已认领的在途任务
        # 仍会跑完/按租约回收，管理员需要立即止损时可同时再停用相关账号。
        from src.security.ops_switches import ModelCallsDisabledError, ensure_model_calls_enabled

        mysql = await self._db()
        await self._write_heartbeat(mysql)
        try:
            await ensure_model_calls_enabled(mysql)
        except ModelCallsDisabledError as e:
            now = time.monotonic()
            if now - getattr(self, "_emergency_stop_log_at", 0.0) >= 60:
                from src.core.logging import log

                log.warning("worker_emergency_stop", reason=str(e)[:160])
                self._emergency_stop_log_at = now
            return False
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
        slots = max(1, min(8, int(getattr(self.settings, "worker_concurrency", 1) or 1)))
        log.info("worker_started", worker=self.worker_id,
                 poll_interval=self.settings.worker_poll_interval_seconds,
                 lease=self.settings.worker_lease_seconds, max_attempts=self.settings.job_max_attempts)
        await self._db()  # initialize pool once before concurrent slots share self._mysql

        async def slot():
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

        tasks = [asyncio.create_task(slot(), name=f"ingestion-slot-{i}") for i in range(slots)]
        try:
            await asyncio.gather(*tasks)
        except asyncio.CancelledError:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise


def main():
    """python -m apps.worker.runner / deeprag worker 入口."""
    from src.core.logging import setup_logging
    setup_logging()
    from src.core.env import load_project_env
    load_project_env()
    asyncio.run(IngestionWorker().run_forever())


if __name__ == "__main__":
    main()
