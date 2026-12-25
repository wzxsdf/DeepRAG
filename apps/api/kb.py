# ponytail: 知识库CRUD + 生命周期(创建/列表/改名/删除). 删除=软删元数据+物理清理Qdrant/OSS/子表. 经Repository
import uuid

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from apps.api.access import ensure_kb_writable
from apps.api.documents import (
    purge_document,  # ponytail: 复用documents的purge(DRY, 删KB=循环删其下文档)
)
from src.core.config import get_settings
from src.core.lifespan import get_mysql, get_oss, get_qdrant
from src.security.auth import get_current_user
from src.security.storage_quota import StorageQuotaExceededError, StorageQuotaService
from src.storage.mysql import MySQLStore
from src.storage.oss import OssStore
from src.storage.qdrant_store import QdrantWriter
from src.storage.repositories import KBRepository

router = APIRouter(prefix="/api/v1", tags=["knowledge-bases"])


class KbCreate(BaseModel):
    name: str


class KbRename(BaseModel):
    name: str


@router.post("/kbs")
async def create_kb(req: KbCreate, user=Depends(get_current_user), mysql: MySQLStore = Depends(get_mysql)):
    """创建知识库. P3: 归属当前用户(私有库)."""
    if get_settings().app_env.lower() == "production":
        try:
            await StorageQuotaService(mysql).ensure_can_create_kb(user["user_id"])
        except StorageQuotaExceededError as e:
            raise HTTPException(e.status_code, e.message) from None
    kb_id = str(uuid.uuid4())
    await KBRepository(mysql).create(kb_id, user.get("tenant_id", "default"), req.name, owner_id=user["user_id"])
    return {"id": kb_id, "name": req.name}


@router.get("/kbs")
async def list_kbs(user=Depends(get_current_user), mysql: MySQLStore = Depends(get_mysql)):
    """知识库列表(含文档数, 过滤已软删). P3: 仅公共库+当前用户私有库.
    WP-01: can_write标记公共库只读/私有库owner, 前端据此隐藏写控件(后端才是安全边界)."""
    kbs = await KBRepository(mysql).list_with_doc_count(user_id=user["user_id"])
    return [{"id": k.id, "name": k.name, "doc_count": k.doc_count, "created_at": str(k.created_at),
             "can_write": k.owner_id == user["user_id"]} for k in kbs]


@router.patch("/kbs/{kb_id}")
async def rename_kb(kb_id: str, req: KbRename, user=Depends(get_current_user),
                    mysql: MySQLStore = Depends(get_mysql)):
    """重命名知识库(元数据更新). P3: 私有库仅owner可改."""
    repo = KBRepository(mysql)
    kb = ensure_kb_writable(await repo.get(kb_id), user["user_id"])
    await repo.rename(kb.id, req.name)
    return {"id": kb.id, "name": req.name}


@router.delete("/kbs/{kb_id}")
async def delete_kb(kb_id: str, user=Depends(get_current_user),
                    mysql: MySQLStore = Depends(get_mysql),
                    oss: OssStore = Depends(get_oss),
                    qdrant: QdrantWriter = Depends(get_qdrant)):
    """删除知识库: 软删kb(审计) + 物理清理所有文档(Qdrant/OSS/MySQL子表).
    ponytail: 跨存储一致性 — 置DELETING(禁并发上传)→逐文档purge→Qdrant按kb兜底→软删kb. 幂等.
    P3: 私有库仅owner可删."""
    if kb_id == "default":
        raise HTTPException(403, "默认知识库不可删除")
    repo = KBRepository(mysql)
    # ponytail: 幂等检查用不过滤deleted_at(find_including_deleted); get过滤了已删会误404 — 先幂等后归属
    row = await repo.find_including_deleted(kb_id)
    if not row:
        raise HTTPException(404, "知识库不存在")
    if row.get("deleted_at"):
        return {"id": kb_id, "status": "DELETED"}  # 幂等: 已删直接返回
    ensure_kb_writable(await repo.get(kb_id), user["user_id"])
    await repo.set_status(kb_id, "DELETING")  # 置DELETING — confirm上传会校验status拒绝(并发保护)
    doc_ids = await repo.list_document_ids(kb_id)
    for doc_id in doc_ids:
        await purge_document(doc_id, user["user_id"], mysql, oss, qdrant,
                             user.get("tenant_id", "default"))
    await qdrant.delete_by_kb(kb_id)  # 按 kb_id 兜底一次清(防逐version遗漏, 含历史脏数据)
    await repo.soft_delete(kb_id, user["user_id"])
    return {"id": kb_id, "status": "DELETED", "documents_removed": len(doc_ids)}
