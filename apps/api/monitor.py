# ponytail: 监控接口 - 入库job统计/文档chunk会话计数/依赖健康 + 记忆管理端点(F2/F3). 计数经Repository
# WP-07: 依赖健康统一走能力探测(Qdrant用配置collection非硬编码"chunks"; 对象存储走health()抽象
# 兼容local/OSS两后端; 同步IO包to_thread不阻塞事件循环)
import asyncio

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from src.core.lifespan import (
    get_consolidator,
    get_fact_store,
    get_long_term_store,
    get_memory_queue,
    get_mysql,
    get_oss,
    get_qdrant,
)
from src.core.logging import log
from src.security.auth import get_current_user, require_admin
from src.storage.mysql import MySQLStore
from src.storage.oss import OssStore
from src.storage.qdrant_store import QdrantWriter
from src.storage.repositories import (
    ChunkRepository,
    ConversationRepository,
    DocumentRepository,
    IndexingJobRepository,
)

router = APIRouter(prefix="/api/v1", tags=["monitor"])


@router.get("/metrics")
async def metrics(user: dict = Depends(require_admin),
                  mysql: MySQLStore = Depends(get_mysql),
                  qdrant: QdrantWriter = Depends(get_qdrant),
                  oss: OssStore = Depends(get_oss),
                  long_term_store=Depends(get_long_term_store),
                  fact_store=Depends(get_fact_store),
                  memory_queue=Depends(get_memory_queue)):
    counts: dict[str, object] = {}
    count_errors: list[str] = []
    # FIX-05: 计数失败必须可见(旧except:pass静默返回部分0, HTTP 200让前端显示绿色"实时")
    for name, fn in (
        ("jobs", lambda: IndexingJobRepository(mysql).count_by_status()),
        ("documents", lambda: DocumentRepository(mysql).count()),
        ("chunks", lambda: ChunkRepository(mysql).count()),
        ("conversations", lambda: ConversationRepository(mysql).count_distinct_conversations()),
        ("messages", lambda: ConversationRepository(mysql).count_messages()),
    ):
        try:
            counts[name] = await fn()
        except Exception as e:
            counts[name] = None
            count_errors.append(name)
            log.warning("monitor_count_failed", item=name, error=type(e).__name__, msg=str(e)[:120])
    jobs = counts.get("jobs") or {}
    doc_count = counts.get("documents") if counts.get("documents") is not None else 0
    chunk_count = counts.get("chunks") if counts.get("chunks") is not None else 0
    conv_count = counts.get("conversations") if counts.get("conversations") is not None else 0
    msg_count = counts.get("messages") if counts.get("messages") is not None else 0

    # ponytail: mysql健康真实ping(原硬编码"ok", 连接池坏也显示ok)
    deps = {"mysql": "unknown", "qdrant": "unknown", "oss": "unknown"}
    try:
        await mysql.fetch("SELECT 1")
        deps["mysql"] = "ok"
    except Exception:
        deps["mysql"] = "error"
    try:
        # WP-07: 用配置的collection(原写死"chunks", QDRANT_COLLECTION_NAME非默认时误报); 同步IO入to_thread
        await asyncio.to_thread(qdrant.client.get_collection, qdrant.collection_name)
        deps["qdrant"] = "ok"
    except Exception:
        deps["qdrant"] = "error"
    try:
        # WP-07: 统一health()能力(local后端无bucket属性, 原direct get_bucket_info必报error误报)
        deps["oss"] = "ok" if await oss.health() else "error"
    except Exception:
        deps["oss"] = "error"

    # F1: 记忆库健康指标(各store未启用则对应字段缺省)
    memory = {}
    try:
        if long_term_store is not None:
            memory["agent_memory_total"] = await long_term_store.count()
        if fact_store is not None:
            memory["user_facts_total"] = await fact_store.count()
        if memory_queue is not None:
            memory["queue_pending"] = await memory_queue.count_pending()
    except Exception:
        pass

    return {"jobs": jobs, "documents": doc_count, "chunks": chunk_count,
            "conversations": conv_count, "messages": msg_count, "dependencies": deps,
            "memory": memory,
            "degraded": bool(count_errors),  # FIX-05: 任一计数失败→前端可识别并显示失败/重试, 不再假0
            "count_errors": count_errors}


@router.post("/memory/consolidate")
async def consolidate_memory(user: dict = Depends(get_current_user),
                             consolidator=Depends(get_consolidator)):
    """P3 手动触发当前用户的记忆整合(去重+抽象提炼)。

    ponytail: 原可传任意user_id或全量整合(任意登录用户可对他人触发LLM整合, 越权) — 收紧为仅本人。
    全量整合属管理操作, 待有角色体系再暴露。
    """
    if consolidator is None:
        return {"skipped": True, "reason": "memory consolidator disabled (P1 long_term off)"}
    stats = await consolidator.consolidate_user(user["user_id"])
    return {"status": "ok", "stats": stats}


@router.get("/memory/list")
async def list_memory(user: dict = Depends(get_current_user),
                      memory_type: str | None = None,
                      long_term_store=Depends(get_long_term_store)):
    """F2: 查看当前用户长期记忆(人工核查/调试)。

    ponytail: 原user_id参数默认"default"且可传任意值查看他人记忆(越权) — 强制当前用户。
    """
    if long_term_store is None:
        return {"skipped": True, "reason": "long_term store disabled"}
    items = await long_term_store.list_all(user["user_id"], memory_type=memory_type or None)
    return {"user_id": user["user_id"], "count": len(items), "memories": items}


class MemoryUpdateRequest(BaseModel):
    memory_id: str
    content: str | None = None
    importance: float | None = None


@router.post("/memory/update")
async def update_memory(req: MemoryUpdateRequest,
                        user: dict = Depends(get_current_user),
                        long_term_store=Depends(get_long_term_store)):
    """F2: 编辑本人记忆(人工修正)。content 改会重 embed; importance 调重要性。

    ponytail: 原为Query参数且不校验归属(可改他人记忆, IDOR) — 改JSON Body + get()归属校验。
    """
    if long_term_store is None:
        return {"skipped": True, "reason": "long_term store disabled"}
    if not req.memory_id:
        return {"status": "error", "reason": "memory_id required"}
    if (req.content is None) and (req.importance is None):
        return {"status": "error", "reason": "content 或 importance 至少传一个"}
    item = await long_term_store.get(req.memory_id)
    if not item or item.get("user_id") != user["user_id"]:
        return {"status": "error", "reason": "forbidden"}
    ok = await long_term_store.update(req.memory_id, content=req.content, importance=req.importance)
    return {"status": "ok" if ok else "error", "memory_id": req.memory_id}


@router.delete("/memory/{memory_id}")
async def delete_memory(memory_id: str,
                        user: dict = Depends(get_current_user),
                        long_term_store=Depends(get_long_term_store)):
    """F2: 删除本人单条记忆(过时/错误/隐私)。幂等。

    ponytail: 原不校验归属可删任意记忆(IDOR) — 先get校验user_id。
    """
    if long_term_store is None:
        return {"skipped": True, "reason": "long_term store disabled"}
    item = await long_term_store.get(memory_id)
    if not item or item.get("user_id") != user["user_id"]:
        return {"status": "error", "reason": "forbidden"}
    await long_term_store.delete_one(memory_id)
    return {"status": "ok", "deleted": memory_id}


@router.get("/memory/consolidate/status")
async def consolidate_status(user: dict = Depends(get_current_user),
                             consolidator=Depends(get_consolidator)):
    """F3: 整合器运行状态(跑没跑/耗时/上次结果)。

    返回 {running, last_run_at, last_stats, run_count, last_error}。后台整合可观测。
    """
    if consolidator is None:
        return {"skipped": True, "reason": "memory consolidator disabled"}
    return {"status": "ok", "consolidator": consolidator.get_status()}


# ---------- 用户画像 facts(MySQL user_facts, 原无任何API) ----------

@router.get("/memory/facts")
async def list_facts(user: dict = Depends(get_current_user),
                     fact_store=Depends(get_fact_store)):
    """当前用户全部画像事实(key/value/confidence/updated_at)。"""
    if fact_store is None:
        return {"skipped": True, "reason": "fact store disabled"}
    items = await fact_store.get_all_detail(user["user_id"])
    return {"user_id": user["user_id"], "count": len(items), "facts": items}


class FactUpsertRequest(BaseModel):
    key: str
    value: str


@router.post("/memory/facts")
async def upsert_fact(req: FactUpsertRequest,
                      user: dict = Depends(get_current_user),
                      fact_store=Depends(get_fact_store)):
    """新增/覆盖一条画像事实(经normalize_key归一化+_is_sensitive过滤)。"""
    if fact_store is None:
        return {"skipped": True, "reason": "fact store disabled"}
    if not req.key.strip() or not req.value.strip():
        return {"status": "error", "reason": "key/value required"}
    await fact_store.upsert(user["user_id"], req.key.strip(), req.value.strip())
    return {"status": "ok", "key": req.key.strip()}


@router.delete("/memory/facts/{key}")
async def delete_fact(key: str,
                      user: dict = Depends(get_current_user),
                      fact_store=Depends(get_fact_store)):
    """删除本人一条画像事实。幂等。"""
    if fact_store is None:
        return {"skipped": True, "reason": "fact store disabled"}
    await fact_store.delete(user["user_id"], key)
    return {"status": "ok", "deleted": key}
