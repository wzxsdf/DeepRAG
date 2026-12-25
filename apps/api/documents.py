# ponytail: 文档上传/确认/列表/状态/删除. 删除=软删documents+物理清理Qdrant/OSS/子表(跨存储一致性). 经Repository
# WP-02(20261223): 上传走票据 — presign校验KB可写+大小+PDF类型并落upload_tickets(绑定user/kb/key);
# confirm凭upload_id校验归属/过期/对象存在/实际大小/SHA-256/PDF魔数, 原子claim保幂等(重放返回同一doc).
# 裸oss_key不再是授权凭据(key泄露也无法跨用户确认); 所有失败统一4xx不泄露他户对象存在性.
import os
import uuid
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from apps.api.access import ensure_kb_readable, ensure_kb_writable
from src.core.lifespan import get_mysql, get_oss, get_qdrant
from src.security.auth import get_current_user
from src.security.storage_quota import StorageQuotaExceededError, StorageQuotaService
from src.storage.mysql import MySQLStore
from src.storage.oss import OssStore
from src.storage.qdrant_store import QdrantWriter
from src.storage.repositories import (
    ChunkRepository,
    DocumentRepository,
    DocumentVersionRepository,
    IndexingJobRepository,
    KBRepository,
    UploadTicketRepository,
)

router = APIRouter(prefix="/api/v1", tags=["documents"])

_PDF_MAGIC = b"%PDF-"


def _ticket_expired(ticket: dict) -> bool:
    """票据过期判断(FIX-04口径修正): expires_at与判定都基于MySQL服务器NOW() —
    此前用Python本地naive now对比, MySQL(UTC容器/服务器)与应用机(UTC+8)时钟不一致时
    新票据瞬间'过期'8小时(真实环境全量误杀, FakeMySQL从未暴露). 此函数保留给
    无DB时钟可用的展示层兜底; 路由判定已改为UploadTicketRepository.is_expired(DB NOW())."""
    exp = ticket.get("expires_at")
    if not exp:
        return False
    if isinstance(exp, str):
        try:
            exp = datetime.fromisoformat(exp)
        except ValueError:
            return False
    if exp.tzinfo is not None:
        exp = exp.astimezone().replace(tzinfo=None)
    return exp <= datetime.now()


async def purge_document(document_id: str, user_id: str, mysql: MySQLStore, oss: OssStore,
                         qdrant: QdrantWriter, tenant_id: str = "default"):
    """物理清理文档数据，并在删除前失效租户查询缓存."""
    from src.cache import get_hybrid_cache
    await get_hybrid_cache(mysql=mysql).invalidate_scope(tenant_id)  # FIX-05: DB权威世代(跨进程)
    version_repo = DocumentVersionRepository(mysql)
    doc_repo = DocumentRepository(mysql)
    chunk_repo = ChunkRepository(mysql)
    vids = await version_repo.get_ids(document_id)
    # 1. Qdrant 按version删 — 检索立即不再命中(RAG软删关键)
    for vid in vids:
        await qdrant.delete_by_version(vid)
    # 2. OSS — 原文(oss_key) + parsed/{vid}/ + chunks/{vid}/ + parent_chunks/{pid}
    for key in await version_repo.get_oss_keys(document_id):
        await oss.delete(key)
    for vid in vids:
        await oss.delete_by_prefix(f"parsed/{vid}/")
        await oss.delete_by_prefix(f"chunks/{vid}/")
    for pid in await chunk_repo.get_parent_ids(vids):
        await oss.delete(f"parent_chunks/{pid}.txt")
    # 3. MySQL — chunks/indexing_jobs/document_versions 物理删 + documents 软删(事务级联)
    await doc_repo.purge_with_versions(document_id, vids, user_id)


class PresignRequest(BaseModel):
    filename: str
    file_size: int
    kb_id: str  # WP-02: presign即绑定目标库(公共库/非owner在presign就被拒, 不再等到confirm)


class PresignResponse(BaseModel):
    upload_id: str  # WP-02: 票据id — confirm凭它, 不再收裸oss_key
    upload_url: str
    oss_key: str
    headers: dict
    expires_in: int  # 票据/上传URL有效秒数


class ConfirmUploadRequest(BaseModel):
    upload_id: str  # WP-02: 票据id替代裸oss_key/kb_id/file_size(均在票据里, 服务端权威)
    sha256: str


class DocumentResponse(BaseModel):
    document_id: str
    version_id: str
    status: str


def _validate_pdf_upload(filename: str, file_size: int, max_mb: int) -> None:
    """presign即校验(PDF-only/大小上限), 无效请求不发票据不产生孤儿对象."""
    if not filename.lower().endswith(".pdf"):
        raise HTTPException(400, "仅支持PDF文档")
    if file_size <= 0:
        raise HTTPException(400, "文件大小非法")
    if file_size > max_mb * 1024 * 1024:
        raise HTTPException(413, f"文件超过上限{max_mb}MB")


@router.post("/uploads/presign")
async def presign_upload(req: PresignRequest, user: dict = Depends(get_current_user),
                         oss: OssStore = Depends(get_oss),
                         mysql: MySQLStore = Depends(get_mysql)) -> PresignResponse:
    """生成预签名上传URL并落上传票据(WP-02): 校验KB可写(WP-01公共库403)+PDF-only+大小上限."""
    from src.core.config import get_settings
    s = get_settings()
    _validate_pdf_upload(req.filename, req.file_size, s.upload_max_mb)
    kb = ensure_kb_writable(await KBRepository(mysql).get(req.kb_id), user["user_id"])
    if kb.status in ("DELETING", "DELETED"):
        raise HTTPException(409, "知识库正在删除或已删除, 无法上传")
    if s.app_env.lower() == "production":
        svc = StorageQuotaService(mysql)
        try:
            async with svc.user_lock(user["user_id"]):
                await svc.ensure_can_upload(user["user_id"], req.file_size)
        except StorageQuotaExceededError as e:
            raise HTTPException(e.status_code, e.message, headers={"Retry-After": "60"}) from None
    # ponytail: 对象key仅ASCII(upload_id+固定.pdf), 规避中文文件名presigned PUT时URL重编码与签名失配(403)
    upload_id = str(uuid.uuid4())
    oss_key = f"raw/{upload_id}/{upload_id}.pdf"
    presign = await oss.presign_upload(oss_key, expires=s.upload_ticket_ttl_minutes * 60)
    await UploadTicketRepository(mysql).create(
        upload_id, user["user_id"], req.kb_id, os.path.splitext(req.filename)[0] or req.filename,
        oss_key, req.file_size, s.upload_ticket_ttl_minutes)
    return PresignResponse(upload_id=upload_id, upload_url=presign.url, oss_key=presign.key,
                           headers=presign.headers, expires_in=s.upload_ticket_ttl_minutes * 60)


@router.post("/documents/confirm")
async def confirm_upload(req: ConfirmUploadRequest,
                         user=Depends(get_current_user),
                         mysql: MySQLStore = Depends(get_mysql),
                         oss: OssStore = Depends(get_oss)) -> DocumentResponse:
    """v1.1: per-user lock + storage/document/pending-job quota covers check→confirm atomic."""
    from src.core.config import get_settings
    if get_settings().app_env.lower() != "production":
        return await _confirm_upload_impl(req, user, mysql, oss)
    svc = StorageQuotaService(mysql)
    try:
        async with svc.user_lock(user["user_id"]):
            ticket = await UploadTicketRepository(mysql).get(req.upload_id)
            if ticket and ticket["user_id"] == user["user_id"] and ticket["status"] == "PENDING":
                await svc.ensure_can_upload(user["user_id"], ticket["file_size"], confirm=True)
            return await _confirm_upload_impl(req, user, mysql, oss)
    except StorageQuotaExceededError as e:
        raise HTTPException(e.status_code, e.message, headers={"Retry-After": "60"}) from None


async def _confirm_upload_impl(req: ConfirmUploadRequest,
                               user=Depends(get_current_user),
                               mysql: MySQLStore = Depends(get_mysql),
                               oss: OssStore = Depends(get_oss)) -> DocumentResponse:
    """确认上传,触发入库(WP-02/FIX-04): 凭票据校验归属/过期→KB可写(WP-01: 公共库403/并发删除409)→
    对象存在/实际大小/SHA-256/PDF魔数→把已验证字节复制到确认区(不在presign路径上, 客户端无法再改)→
    单事务原子确认(票据CONFIRMED+document/version/job三行同生共死, 幂等重放返回已提交结果).
    所有失败统一4xx, 不泄露其他用户的对象/票据存在性."""
    tickets = UploadTicketRepository(mysql)
    ticket = await tickets.get(req.upload_id)
    if not ticket or ticket["user_id"] != user["user_id"]:
        raise HTTPException(404, "上传票据不存在")  # 非本人票据与不存在同文案(不泄露存在性)
    if ticket["status"] == "CONFIRMED":
        return await _idempotent_confirm_response(ticket, mysql)  # 幂等: 重复提交返回同一结果
    if ticket["status"] in ("EXPIRED", "FAILED"):
        raise HTTPException(410, "上传票据已过期或已失败, 请重新上传")
    if ticket["status"] != "PENDING":
        raise HTTPException(409, "上传票据状态异常, 请重新上传")
    if await tickets.is_expired(req.upload_id):  # FIX-04: 与DB同钟判定(旧本地时钟对比在时区差下误杀全量新票)
        raise HTTPException(410, "上传票据已过期, 请重新上传")  # PENDING但过期(清理循环还没跑到)
    # 并发保护 — KB正在删除/已删除则拒绝(409); WP-01: 公共库只读403/非owner 403
    kb = ensure_kb_writable(await KBRepository(mysql).get(ticket["kb_id"]), user["user_id"])
    if kb.status in ("DELETING", "DELETED"):
        raise HTTPException(409, "知识库正在删除或已删除, 无法上传")
    # 实际校验对象: 存在/大小/SHA-256/PDF魔数 — 不信客户端申报(单次流式读, 不为校验复制多份)
    info = await oss.inspect(ticket["oss_key"])
    if info is None:
        raise HTTPException(400, "上传对象不存在, 请完成上传后再确认")
    if info.size != ticket["file_size"]:
        raise HTTPException(400, f"文件大小与申报不符(实际{info.size}字节, 申报{ticket['file_size']}字节)")
    if not req.sha256 or not req.sha256.lower() == info.sha256.lower():
        raise HTTPException(400, "文件SHA-256校验失败(上传不完整或文件被改动)")
    if info.head[:5] != _PDF_MAGIC:
        raise HTTPException(400, "文件内容非PDF(仅按内容校验, 不信任Content-Type)")

    # FIX-04: 校验通过的字节立即复制到确认区(presigned URL只绑raw/ key, 客户端永远改不到confirmed/)
    # 入库(worker)只读确认区 — 原始presigned URL过期内再PUT覆盖也不再影响入库内容
    document_id, version_id, job_id = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
    confirmed_key = f"confirmed/{version_id}/{version_id}.pdf"
    try:
        await oss.copy_object(ticket["oss_key"], confirmed_key)
    except KeyError:
        raise HTTPException(400, "上传对象不存在, 请完成上传后再确认")
    except Exception as e:
        from src.core.logging import log
        log.warning("confirm_copy_failed", upload_id=req.upload_id,
                    error=type(e).__name__, msg=str(e)[:200])
        raise HTTPException(502, "确认副本创建失败, 请稍后重试")
    # FIX-04: 单事务原子确认(claim+三INSERT; 任一失败全回滚, 票据仍PENDING可重试, 不再产生假CONFIRMED)
    try:
        ok = await tickets.confirm_atomic(req.upload_id, user["user_id"], document_id=document_id,
                                          version_id=version_id, job_id=job_id,
                                          oss_key=confirmed_key, sha256=info.sha256)
    except Exception as e:
        from src.core.logging import log
        log.warning("confirm_tx_failed", upload_id=req.upload_id,
                    error=type(e).__name__, msg=str(e)[:200])
        raise HTTPException(503, "确认失败(数据库异常), 票据未消耗, 请稍后重试")
    if not ok:
        # 并发对手已确认 → 清掉本请求刚建的副本(唯一key, 不影响赢家副本)并幂等重放其结果
        try:
            await oss.delete(confirmed_key)
        except Exception:
            pass  # 孤儿副本由清理补偿; 不影响正确性(该key不被任何版本引用)
        ticket = await tickets.get(req.upload_id)
        if ticket and ticket["status"] == "CONFIRMED":
            return await _idempotent_confirm_response(ticket, mysql)
        raise HTTPException(409, "上传确认冲突, 请重试")
    try:
        await oss.delete(ticket["oss_key"])  # raw副本使命完成(最佳努力; 失败不影响入库, 读的是confirmed/)
    except Exception:
        pass
    # WP-03: 不再进程内BackgroundTasks执行入库 — job=PENDING由独立worker认领
    # (python -m apps.worker.runner / deeprag worker; compose full栈自带worker服务)
    return DocumentResponse(document_id=document_id, version_id=version_id, status="PENDING")


@router.post("/documents/{document_id}/retry")
async def retry_document(document_id: str, user=Depends(get_current_user),
                         mysql: MySQLStore = Depends(get_mysql)):
    """WP-03手动重试入口: 失败任务(FROM FAILED)重置为PENDING, attempts清零重新计.
    授权与写入口同口径: 公共库只读403/私有库仅owner; 幂等(非FAILED状态返回当前状态不动)."""
    doc_repo = DocumentRepository(mysql)
    row = await doc_repo.find_for_delete(document_id)
    if not row:
        raise HTTPException(404, "文档不存在")
    if row.get("deleted_at"):
        raise HTTPException(409, "文档已删除, 无法重试")
    await _kb_writable_by_id(row["kb_id"], user["user_id"], mysql)
    version_repo = DocumentVersionRepository(mysql)
    vids = await version_repo.get_ids(document_id)
    jobs = IndexingJobRepository(mysql)
    reset = 0
    for vid in vids:
        job = await jobs.get_for_version(vid)
        if job and job.get("status") == "FAILED":
            reset += await jobs.reset_for_retry(job["id"])
            await version_repo.update_status(vid, "PENDING")
    if reset == 0:
        raise HTTPException(409, "没有可重试的失败任务(可能已在队列中或已成功)")
    return {"document_id": document_id, "status": "PENDING", "retried_jobs": reset}


async def _idempotent_confirm_response(ticket: dict, mysql: MySQLStore) -> DocumentResponse:
    """已确认票据的幂等回放: FIX-04原子确认保证CONFIRMED必有完整记录; 记录缺失(文档随后被删/清理)
    如实404, 不再把缺失记录当PENDING假成功(FIX-04验收指名要消灭的可观察状态)."""
    d = await DocumentRepository(mysql).get_detail(ticket["document_id"])
    if d is None:
        raise HTTPException(404, "文档不存在或已删除")
    return DocumentResponse(document_id=ticket["document_id"], version_id=ticket["version_id"],
                            status=d.status)


async def cleanup_expired_uploads(mysql: MySQLStore, oss: OssStore, limit: int = 100) -> int:
    """WP-02孤儿补偿: 过期PENDING票据置EXPIRED并删除其半传对象(失败上传不留永久孤儿)."""
    from src.core.logging import log
    rows = await UploadTicketRepository(mysql).collect_expired(limit)
    for r in rows:
        try:
            await oss.delete(r["oss_key"])
        except Exception as e:  # 清理失败不影响主流程(下轮再试; 票据已EXPIRED不会重复确认)
            log.warning("upload_cleanup_object_failed", key=r["oss_key"], error=type(e).__name__)
    return len(rows)


@router.get("/documents")
async def list_documents(kb_id: str | None = None, user=Depends(get_current_user),
                         mysql: MySQLStore = Depends(get_mysql)):
    """文档列表(含入库状态, 过滤已软删). 可按kb_id过滤. join documents+versions+jobs.
    P3: 仅公共库+当前用户私有库的文档."""
    if kb_id:  # 指定kb时顺带做归属校验(404/403语义明确)
        await _kb_readable_by_id(kb_id, user["user_id"], mysql)
    docs = await DocumentRepository(mysql).list_active(kb_id, accessible_owner=user["user_id"])
    return [{"id": d.id, "title": d.title, "kb_id": d.kb_id, "status": d.status,
             "stage": d.stage, "created_at": str(d.created_at)} for d in docs]


async def _kb_readable_by_id(kb_id: str, user_id: str, mysql: MySQLStore):
    """按id取KB并校验读权限(access.ensure_kb_readable的路由侧薄封装)."""
    return ensure_kb_readable(await KBRepository(mysql).get(kb_id), user_id)


async def _kb_writable_by_id(kb_id: str, user_id: str, mysql: MySQLStore):
    """按id取KB并校验写权限(WP-01: 公共库只读→403; 私有库仅owner)."""
    return ensure_kb_writable(await KBRepository(mysql).get(kb_id), user_id)


@router.get("/documents/{document_id}/preview")
async def preview_document(document_id: str, user=Depends(get_current_user),
                           mysql: MySQLStore = Depends(get_mysql), oss: OssStore = Depends(get_oss)):
    """返回原文PDF的presigned GET URL, 供前端在线预览. P3: 文档所在KB须可见."""
    row = await DocumentRepository(mysql).find_for_delete(document_id)
    if not row:
        raise HTTPException(404, "文档不存在")
    await _kb_readable_by_id(row["kb_id"], user["user_id"], mysql)
    oss_key = await DocumentVersionRepository(mysql).latest_oss_key(document_id)
    if not oss_key:
        raise HTTPException(404, "文档原文未找到")
    url = await oss.presign_get(oss_key, expires=3600)
    return {"url": url}


@router.get("/documents/{document_id}")
async def get_document(document_id: str, user=Depends(get_current_user),
                       mysql: MySQLStore = Depends(get_mysql)):
    """查询文档状态(过滤已软删). P3: 文档所在KB须可见."""
    d = await DocumentRepository(mysql).get_detail(document_id)
    if not d:
        raise HTTPException(404, "文档不存在")
    await _kb_readable_by_id(d.kb_id, user["user_id"], mysql)
    return {"document_id": d.document_id, "title": d.title, "version_id": d.version_id,
            "status": d.status, "stage": d.stage, "error_msg": d.error_msg}


@router.delete("/documents/{document_id}")
async def delete_document(document_id: str, user=Depends(get_current_user),
                          mysql: MySQLStore = Depends(get_mysql),
                          oss: OssStore = Depends(get_oss),
                          qdrant: QdrantWriter = Depends(get_qdrant)):
    """删除文档: 软删documents(审计) + 物理清理Qdrant/OSS/MySQL子表. 幂等(已删返回DELETED).
    WP-01: 公共库只读→403; 私有库仅owner."""
    doc_repo = DocumentRepository(mysql)
    row = await doc_repo.find_for_delete(document_id)
    if not row:
        raise HTTPException(404, "文档不存在")
    if row.get("deleted_at"):
        return {"document_id": document_id, "status": "DELETED"}  # 幂等
    await _kb_writable_by_id(row["kb_id"], user["user_id"], mysql)
    await purge_document(document_id, user["user_id"], mysql, oss, qdrant,
                         user.get("tenant_id", "default"))
    return {"document_id": document_id, "status": "DELETED"}
