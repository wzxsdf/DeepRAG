"""v1.1 per-user storage/document/job quotas and local disk high-watermark."""

from __future__ import annotations

import hashlib
import shutil
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any


class StorageQuotaExceededError(Exception):
    def __init__(self, code: str, message: str, status_code: int = 413):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


class StorageQuotaService:
    def __init__(self, mysql: Any):
        self._m = mysql

    async def set_overrides(self, user_id: str, values: dict, updated_by: str) -> dict:
        from src.security.quotas import QuotaService
        return await QuotaService(self._m).set_overrides(user_id, values, updated_by)

    @asynccontextmanager
    async def user_lock(self, user_id: str, timeout: int = 10):
        """Serialize one user's presign/confirm resource checks via a MySQL named lock."""
        key = "deeprag_upl_" + hashlib.sha256(user_id.encode()).hexdigest()[:32]
        async with self._m.dedicated_conn() as conn:
            row = await conn.fetchrow("SELECT GET_LOCK(%s, %s) AS ok", key, int(timeout))
            if not row or row.get("ok") != 1:
                raise StorageQuotaExceededError("upload_busy", "上传校验繁忙，请稍后重试", 503)
            try:
                yield
            finally:
                try:
                    await conn.execute("SELECT RELEASE_LOCK(%s)", key)
                except Exception:
                    pass

    async def effective_limits(self, user_id: str) -> dict:
        from src.core.config import get_settings
        from src.security.quotas import QuotaService

        s = get_settings()
        ov = await QuotaService(self._m).get_overrides(user_id)
        def pick(name: str, default: int) -> int:
            value = ov.get(name)
            return default if value is None else int(value)
        return {
            "max_storage_bytes": pick("max_storage_bytes", s.user_storage_limit_mb * 1024 * 1024),
            "max_documents": pick("max_documents", s.user_document_limit),
            "max_kbs": pick("max_kbs", s.user_kb_limit),
            "max_pending_jobs": pick("max_pending_jobs", s.user_pending_job_limit),
        }

    async def usage(self, user_id: str) -> dict:
        row = await self._m.fetchrow(
            "SELECT COALESCE(SUM(v.file_size),0) AS storage_bytes "
            "FROM document_versions v JOIN documents d ON d.id=v.document_id "
            "JOIN knowledge_bases k ON k.id=d.kb_id "
            "WHERE k.owner_id=%s AND k.deleted_at IS NULL AND d.deleted_at IS NULL", user_id)
        docs = await self._m.fetchrow(
            "SELECT COUNT(*) AS c FROM documents d JOIN knowledge_bases k ON k.id=d.kb_id "
            "WHERE k.owner_id=%s AND k.deleted_at IS NULL AND d.deleted_at IS NULL", user_id)
        kbs = await self._m.fetchrow(
            "SELECT COUNT(*) AS c FROM knowledge_bases WHERE owner_id=%s AND deleted_at IS NULL", user_id)
        pending = await self._m.fetchrow(
            "SELECT COUNT(*) AS c FROM indexing_jobs j JOIN document_versions v ON v.id=j.version_id "
            "JOIN documents d ON d.id=v.document_id JOIN knowledge_bases k ON k.id=d.kb_id "
            "WHERE k.owner_id=%s AND k.deleted_at IS NULL AND d.deleted_at IS NULL "
            "AND j.status IN ('PENDING','RUNNING')", user_id)
        return {
            "storage_bytes": int((row or {}).get("storage_bytes", 0)),
            "documents": int((docs or {}).get("c", 0)),
            "knowledge_bases": int((kbs or {}).get("c", 0)),
            "pending_jobs": int((pending or {}).get("c", 0)),
        }

    async def check_disk_watermark(self, expected_bytes: int = 0) -> int:
        """Return used percent for local storage; raises 507 when high watermark is reached."""
        from src.core.config import get_settings

        s = get_settings()
        if s.storage_backend != "local":
            return 0
        path = Path(s.local_storage_dir).expanduser()
        while not path.exists() and path.parent != path:
            path = path.parent
        try:
            usage = shutil.disk_usage(str(path))
        except OSError:
            return 0
        if usage.total <= 0:
            return 0
        pct = usage.used / usage.total * 100
        if s.local_disk_high_watermark_percent > 0 and (
                pct >= s.local_disk_high_watermark_percent or usage.free < expected_bytes):
            raise StorageQuotaExceededError("disk_full", "服务器存储空间不足，请稍后再试或联系管理员", 507)
        return int(pct)

    async def ensure_can_upload(self, user_id: str, file_size: int, *, confirm: bool = False) -> dict:
        """Caller should hold user_lock() for the check+write critical section."""
        limits, used = await self.effective_limits(user_id), await self.usage(user_id)
        if limits["max_documents"] > 0 and used["documents"] + 1 > limits["max_documents"]:
            raise StorageQuotaExceededError("document_quota", "个人文档数量已达上限，请删除旧文档后再试", 413)
        if limits["max_storage_bytes"] > 0 and used["storage_bytes"] + int(file_size) > limits["max_storage_bytes"]:
            raise StorageQuotaExceededError("storage_quota", "个人存储空间不足，请删除旧文档后再试", 413)
        if limits["max_pending_jobs"] > 0 and used["pending_jobs"] + 1 > limits["max_pending_jobs"]:
            raise StorageQuotaExceededError("pending_job_quota", "待处理入库任务过多，请等待后再试", 429)
        used["disk_percent"] = await self.check_disk_watermark(int(file_size))
        return {"limits": limits, "used": used, "confirm": confirm}

    async def ensure_can_create_kb(self, user_id: str) -> None:
        limits, used = await self.effective_limits(user_id), await self.usage(user_id)
        if limits["max_kbs"] > 0 and used["knowledge_bases"] + 1 > limits["max_kbs"]:
            raise StorageQuotaExceededError("kb_quota", "知识库数量已达上限", 429)
