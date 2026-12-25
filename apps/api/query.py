# ponytail: /query + /query/stream(SSE Agent节点进度流) + 多轮持久化(带user_id). 经Repository
import asyncio
import contextlib
import json
import uuid

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sse_starlette.sse import EventSourceResponse

from apps.api.access import ensure_kb_readable
from src.cache import get_hybrid_cache
from src.core.lifespan import get_graph, get_memory_manager, get_memory_queue, get_mysql
from src.core.logging import log, request_id_var
from src.security.auth import get_current_user
from src.security.usage import begin_usage_collection, end_usage_collection
from src.storage.mysql import MySQLStore
from src.storage.repositories import ConversationRepository, KBRepository

router = APIRouter(prefix="/api/v1", tags=["query"])


# ponytail: 检索范围哨兵 — 用户没有任何可见知识库时占位kb_ids, 保证Qdrant过滤必落空
# (MatchAny无匹配点), 而不是退化成"不限库检索全租户"。不能传[]: graph节点把[]当None(不限)处理。
NO_VISIBLE_KB_SENTINEL = "__no_visible_kb__"


async def _resolve_query_kb_ids(kb_ids: list[str] | None, user_id: str, mysql: MySQLStore) -> list[str]:
    """解析本次查询的检索范围(安全边界, 20261204修复):

    - 显式传kb_ids: 逐个校验可见性(私有库非owner→403, 防枚举他人kb_id越权检索), 原样下推;
    - 未传/空(旧语义"不限"): 服务端解析为"公共库+本人私有库"的显式id列表再下推。
      修复前空列表直通graph→检索层按tenant过滤, 而全部用户/入库payload的tenant都是"default",
      等于检索到所有用户的私有库内容(owner_id只在列表接口生效, 检索层从未按owner过滤)。
    """
    if kb_ids:
        # ponytail: 批量取(20261208, 原N次串行get的N+1查询热路径); 缺失/已软删的id不在映射里
        # → ensure_kb_readable(None)→404, 与逐个get语义一致
        kbs = await KBRepository(mysql).get_many(list(kb_ids))
        for kb_id in kb_ids:
            ensure_kb_readable(kbs.get(kb_id), user_id)
        return list(kb_ids)
    visible = await KBRepository(mysql).list_visible_ids(user_id)
    return visible or [NO_VISIBLE_KB_SENTINEL]


async def _load_history(mysql, conv_id, user_id: str | None = None,
                        trim_trailing_assistant: bool = False):
    # ponytail: 取原始消息→重组为[{question,answer}]对(供CRAG多轮理解指代). 建表已由lifespan ensure_schema
    # P3: user_id按归属过滤 — 复用他人conversation_id不再能读其历史(防越权注入prompt)
    # FIX-07: trim_trailing_assistant=regenerate — 被替换的最后一条旧回答不进上下文
    msgs = await ConversationRepository(mysql).load_history(conv_id, user_id=user_id)
    history, last_user = [], None
    for m in msgs:
        if m.role == "user":
            last_user = m.content
        elif m.role == "assistant" and last_user:
            history.append({"question": last_user, "answer": m.content})
            last_user = None
    if trim_trailing_assistant and history:
        history.pop()
    return history


async def _manage_history(memory_manager, history):
    """短期记忆治理(即插即用): 治理权在此收敛, 下游 graph/agent 只消费返回值。

    - memory_manager 启用: 超预算时旧历史压成摘要 + 保留近期原文(P0 主方案)。
    - memory_manager 为 None(未启用): 轻量窗口兜底(最近8轮), 防 graph 爆 token。
    """
    if not history:
        return history
    if memory_manager is None:
        return history[-8:]  # ponytail: 未启用治理 — 保守窗口兜底
    managed = await memory_manager.manage(history)
    return managed.to_history_list()


def _schedule_memory_write(memory_queue, user_id: str, question: str, answer: str, source: str):
    """A1 写闭环: 入持久化队列(替代create_task, 防崩溃丢记忆)。

    memory_queue 为 None(未启用)则跳过。同步 INSERT(快, ms级), 后台 worker 异步消费。
    持久化保证: 进程崩溃重启后, pending 项继续被消费 → writer.write。
    """
    if memory_queue is None or not answer:
        return
    asyncio.create_task(memory_queue.enqueue(user_id, question, answer, source))


async def _persist(mysql, conv_id, user_id, question, ans, metadata: dict | None = None,
                   *, mode: str | None = None, save_user: bool = True,
                   replace_last_assistant: bool = False):
    """落库一轮对话. FIX-07: ①user/assistant的metadata都记mode(历史恢复原模式, 重试不再一律回退kb);
    ②regenerate=true时不重复存user、替换(而非追加)最后一条assistant — 刷新后无重复历史.
    替换未命中(上次停止在done前未落库)则照常插入assistant行."""
    # ponytail: 共享池不再connect/close; WP-05: metadata持久化source/grounded/citations
    repo = ConversationRepository(mysql)
    if save_user:
        await repo.save_message(conv_id, user_id, "user", question,
                                metadata={"mode": mode} if mode else None)
    assistant_meta = dict(metadata or {})
    if mode:
        assistant_meta.setdefault("mode", mode)
    if replace_last_assistant:
        replaced = await repo.replace_last_assistant(conv_id, user_id, ans,
                                                     metadata=assistant_meta or None)
        if replaced:
            return
    await repo.save_message(conv_id, user_id, "assistant", ans, metadata=assistant_meta or None)


def _answer_metadata(values: dict) -> dict:
    """WP-05: assistant回答元数据(done事件同源的source/grounded/citations) — 会话历史恢复引用用."""
    docs = values.get("documents", []) or []
    ver = values.get("verification") or {}
    return {
        "source": values.get("source", ""),
        "grounded": bool(ver.get("grounded")),
        "retry_count": values.get("retry_count", 0),
        "citations": [{"chunk_id": d.chunk_id, "document_id": d.document_id,
                       "page": d.locator.get("page", 0), "preview": d.content[:150],
                       "score": round(d.score, 3)} for d in docs],
    }


async def _require_conversation_owner(mysql, conv_id: str, user_id: str) -> None:
    """FIX-07: regenerate只允许会话owner — 跨用户携带他人conversation_id重生成=越权改写其历史."""
    from fastapi import HTTPException

    from src.storage.repositories import ConversationRepository
    if not await ConversationRepository(mysql).owns_conversation(conv_id, user_id):
        raise HTTPException(404, "会话不存在")  # 与消息列表端点同文案(不泄露他人会话存在性)


async def _begin_query_accounting(mysql, user_id: str):
    """生产 profile 走持久配额/账本；本地开发保留 v1.0 的轻量进程内限流。"""
    from apps.api.ratelimit import enforce_query_quota
    from src.core.config import get_settings
    from src.security.ops_switches import ModelCallsDisabledError, ensure_model_calls_enabled

    # 运维紧急停用：所有环境、在调用任何付费模型前拒绝（不消耗配额、不写账本）。
    try:
        await ensure_model_calls_enabled(mysql)
    except ModelCallsDisabledError as e:
        detail = "服务暂时停止模型调用（运维紧急停用）"
        if e.reason:
            detail += f": {e.reason}"
        raise HTTPException(503, detail) from None

    if (get_settings().app_env or "development").lower() != "production":
        enforce_query_quota(user_id)
        return None
    from src.security.quotas import QuotaExceededError, QuotaService

    rid = request_id_var.get() or uuid.uuid4().hex[:16]
    try:
        return await QuotaService(mysql).begin_query(user_id, rid)
    except QuotaExceededError as e:
        raise HTTPException(429, e.message, headers={"Retry-After": str(e.retry_after)}) from None


async def _finish_query_accounting(mysql, reservation, collector, token, *, failed: bool = False) -> None:
    if reservation is None:
        return
    from src.security.quotas import QuotaService

    try:
        await QuotaService(mysql).settle_query(
            reservation, collector.events, failed=bool(failed and not collector.events))
    except Exception as e:
        log.warning("query_usage_settle_failed", error=type(e).__name__, msg=str(e)[:160])
    finally:
        end_usage_collection(token)


class QueryRequest(BaseModel):
    question: str
    tenant_id: str = "default"  # 已废弃(P3): tenant从JWT→users表贯通, 请求值被忽略(防跨租户伪造)
    kb_ids: list[str] | None = None  # 限定检索的知识库(None/空=全部可见库)
    conversation_id: str | None = None
    mode: str = "quick"  # ponytail: quick/kb/agent, 用户显式选(取代LLM意图识别)
    regenerate: bool = False  # FIX-07: 重新生成语义 — 必须带conversation_id; 不重复存user, 替换末条assistant


_ALLOWED_MODES = {"quick", "kb", "agent"}


def _validate_query_input(req: QueryRequest) -> None:
    """WP-06: 输入约束在调LLM/embedding之前强制(脏数据不进图), 上限经Settings可配, 无效请求稳定4xx."""
    from fastapi import HTTPException

    from src.core.config import get_settings
    s = get_settings()
    if not req.question or not req.question.strip():
        raise HTTPException(422, "问题不能为空")
    if len(req.question) > s.query_max_question_chars:
        raise HTTPException(422, f"问题长度超过上限{s.query_max_question_chars}字符")
    if req.mode not in _ALLOWED_MODES:
        raise HTTPException(422, f"不支持的查询模式: {req.mode}(仅支持quick/kb/agent)")
    if req.kb_ids and len(req.kb_ids) > s.query_max_kb_ids:
        raise HTTPException(422, f"kb_ids数量超过上限{s.query_max_kb_ids}")
    if any(not kb or len(kb) > 64 for kb in (req.kb_ids or [])):
        raise HTTPException(422, "kb_id非法")
    if req.conversation_id and len(req.conversation_id) > 64:
        raise HTTPException(422, "conversation_id非法(超长)")
    if req.regenerate and not req.conversation_id:
        raise HTTPException(422, "重新生成必须携带conversation_id(后端替换末条回答, 不重复存问题)")


class Citation(BaseModel):
    chunk_id: str
    document_id: str
    page: int
    preview: str = ""  # 块内容前150字(前端引用溯源卡片)
    score: float = 0.0  # rerank后相关性分数


class QueryResponse(BaseModel):
    answer: str
    citations: list[Citation]
    retry_count: int
    grounded: bool
    conversation_id: str
    source: str  # 答案来源: kb_grounded/non_kb/open_qa/fallback_unverified/refused


def _step_detail(node: str, update: dict) -> dict:
    """提取节点中间结果(供前端'思考过程'展示). 返回 {title, detail}."""
    if node == "entry":
        m = update.get("mode", "quick")
        it = update.get("intent", "")
        intent_cn = {"chitchat": "闲聊/能力"}.get(it, "")
        detail = f"模式: {m}" + (f"，{intent_cn}直达" if intent_cn else "")
        return {"title": "入口分发", "detail": detail}
    if node == "pre_rewrite":
        q = (update.get("query") or "")[:50]
        return {"title": "查询预处理", "detail": f"预改写: {q}" if q else "查询无需改写, 直通"}
    if node == "retrieve":
        n = len(update.get("documents") or [])
        return {"title": "混合检索", "detail": f"检索到 {n} 条证据"}
    if node == "grade":
        n = len(update.get("documents") or [])
        dec = update.get("search_decision", "")
        return {"title": "证据评估", "detail": f"{n} 条相关，进入{'生成' if dec == 'generate' else (dec or '判定')}"}
    if node == "rewrite":
        q = (update.get("query") or "")[:60]
        return {"title": "查询改写", "detail": f"改写为「{q}」（第{update.get('retry_count', 0)}次）"}
    if node == "generate":
        return {"title": "生成回答", "detail": "基于证据合成最终回答"}
    if node == "verify":
        ver = update.get("verification") or {}
        g = "✓" if ver.get("grounded") else "✗"
        c = "✓" if ver.get("citations_valid") else "✗"
        return {"title": "校验引用", "detail": f"证据支撑 {g}，引用有效 {c}"}
    if node == "reply_direct":
        return {"title": "直接回复", "detail": "闲聊/能力问询"}
    if node == "tool_agent":
        return {"title": "调用工具", "detail": "获取实时/外部信息"}
    if node == "plan_agent":
        return {"title": "多源编排", "detail": "规划并组合多源信息"}
    return {"title": node, "detail": ""}


@router.post("/query", response_model=QueryResponse)
async def query(req: QueryRequest, user: dict = Depends(get_current_user),
                graph=Depends(get_graph), mysql: MySQLStore = Depends(get_mysql),
                memory_manager=Depends(get_memory_manager),
                memory_queue=Depends(get_memory_queue)):
    # P3多租户: 强制鉴权(user_id/tenant_id从JWT→users表贯通, 请求体tenant_id被忽略防伪造);
    # kb_ids逐个校验可见性(私有库非owner→403); 缓存键加user_id(不同用户不共享答案缓存)
    _validate_query_input(req)
    conv_id = req.conversation_id or str(uuid.uuid4())
    user_id = user["user_id"]
    tenant_id = user["tenant_id"]
    if req.regenerate:  # FIX-07: 重新生成=后端可认知语义(必须归属本人会话)
        await _require_conversation_owner(mysql, conv_id, user_id)
    history = await _manage_history(memory_manager, await _load_history(
        mysql, conv_id, user_id, trim_trailing_assistant=req.regenerate))
    # P0修复(20261204): 空kb_ids不再直通"不限库", 服务端解析为可见库显式列表(含哨兵兜底)
    resolved_kb_ids = await _resolve_query_kb_ids(req.kb_ids, user_id, mysql)
    reservation = await _begin_query_accounting(mysql, user_id)
    collector, usage_token = (begin_usage_collection(user_id, reservation.request_id)
                              if reservation is not None else (None, None))

    # ponytail: 缓存检查 - 先尝试从缓存获取结果(仅非多轮的首问走缓存, 多轮带conversation_id不缓存)
    cache = get_hybrid_cache(mysql=mysql)  # FIX-05: 绑定DB权威世代(跨进程失效; 单例首绑后续复用)
    cache_filters = {
        "tenant_id": tenant_id,
        "user_id": user_id,  # P3: 答案缓存按用户隔离(不同用户同问题不复用)
        "kb_ids": resolved_kb_ids,  # 按生效范围作缓存键(显式选择与解析出的等价范围可共享)
        "mode": req.mode
    }
    start_generation = await cache.current_generation(cache_filters)  # FIX-05: 计算前世代(set做CAS)
    if not req.conversation_id:  # ponytail: 多轮对话不缓存(上下文相关, 缓存易错)
        cached_result = await cache.get_query_result(req.question, cache_filters, req.mode)
        if cached_result:
            log.info("query_cache_hit", question=req.question[:50] + "...")
            await _finish_query_accounting(mysql, reservation, collector, usage_token)
            return QueryResponse(
                answer=cached_result.get("answer", ""),
                citations=cached_result.get("citations", []),
                retry_count=cached_result.get("retry_count", 0),
                grounded=cached_result.get("grounded", False),
                conversation_id=conv_id,
                source=cached_result.get("source", "cached")
            )

    # ponytail: P0 checkpoint修复 — thread_id 复用 conversation_id; checkpointer已移除(评审P2),
    # ainvoke直接返回最终state, 多轮上下文每次从MySQL重建
    cfg = {"configurable": {"thread_id": conv_id}}
    from src.core.config import get_settings
    deadline = get_settings().query_deadline_seconds
    try:
        values = await asyncio.wait_for(
            graph.ainvoke(
                {"question": req.question, "query": req.question, "tenant_id": tenant_id,
                 "retry_count": 0, "documents": [], "search_decision": "", "generation": "", "verification": None,
                 "conversation_history": history, "kb_ids": resolved_kb_ids, "intent": "", "source": "",
                 "mode": req.mode, "safety": "allow", "user_id": user_id, "memory_context": ""}, config=cfg),
            timeout=deadline or None)  # WP-06: 端到端总时限(0=不限; 单次模型调用另有chat_request_timeout)
    except asyncio.TimeoutError:
        await _finish_query_accounting(mysql, reservation, collector, usage_token, failed=True)
        raise HTTPException(504, f"查询超时(>{deadline}s), 请缩小问题范围或稍后再试") from None
    except Exception:
        await _finish_query_accounting(mysql, reservation, collector, usage_token, failed=True)
        raise
    await _finish_query_accounting(mysql, reservation, collector, usage_token)
    docs = values.get("documents", [])
    ver = values.get("verification") or {}
    try:
        await _persist(mysql, conv_id, user_id, req.question, values.get("generation", ""),
                       metadata=_answer_metadata(values), mode=req.mode,
                       save_user=not req.regenerate, replace_last_assistant=req.regenerate)
    except Exception as e:
        # 存储抖动不应打断已生成的回答: 记日志后照常返回(会话缺这一轮, 而不是整问报错)
        log.warning("conversation_persist_failed", error=type(e).__name__, msg=str(e))

    # A1 写闭环: 入持久化队列(后台worker消费, 防崩溃丢记忆)
    _schedule_memory_write(memory_queue, user_id, req.question,
                           values.get("generation", ""), values.get("source", ""))

    # 构造响应数据(citations带preview/score供前端引用溯源卡片)
    response_data = {
        "answer": values.get("generation", ""),
        "citations": [{"chunk_id": d.chunk_id, "document_id": d.document_id,
                       "page": d.locator.get("page", 0), "preview": d.content[:150],
                       "score": round(d.score, 3)} for d in docs],
        "retry_count": values.get("retry_count", 0),
        "grounded": bool(ver.get("grounded")),
        "conversation_id": conv_id,
        "source": values.get("source", "")
    }

    # ponytail: 异步缓存结果 - 不阻塞响应(仅单轮缓存); FIX-05: 带计算前世代做CAS,
    # 计算期间发生上传/删除失效(世代推进)时, 旧答案不再写入新世代被后续查询命中
    if not req.conversation_id:
        asyncio.create_task(cache.set_query_result(req.question, response_data, cache_filters,
                                                   req.mode, generation=start_generation))

    return QueryResponse(**response_data)


@router.post("/query/stream")
async def query_stream(req: QueryRequest, user: dict = Depends(get_current_user),
                       graph=Depends(get_graph), mysql: MySQLStore = Depends(get_mysql),
                       memory_manager=Depends(get_memory_manager),
                       memory_queue=Depends(get_memory_queue)):
    """SSE流式: 推送Agent各节点进度(step事件) + 最终done事件(answer+citations). 非token级(LLM非流), 展示Agent流程.
    P3: 强制鉴权+tenant贯通, 同/query. WP-06: 输入校验/配额/端到端总时限(超时以error事件收尾, 不挂死)."""
    _validate_query_input(req)
    conv_id = req.conversation_id or str(uuid.uuid4())
    user_id = user["user_id"]
    tenant_id = user["tenant_id"]
    if req.regenerate:  # FIX-07: 重新生成=后端可认知语义(必须归属本人会话)
        await _require_conversation_owner(mysql, conv_id, user_id)
    history = await _manage_history(memory_manager, await _load_history(
        mysql, conv_id, user_id, trim_trailing_assistant=req.regenerate))
    resolved_kb_ids = await _resolve_query_kb_ids(req.kb_ids, user_id, mysql)
    reservation = await _begin_query_accounting(mysql, user_id)
    cfg = {"configurable": {"thread_id": conv_id}}  # ponytail: P0 checkpoint修复 — 复用conversation_id

    async def _event_gen():
        # ponytail: 多模式流 — updates(节点中间结果→step事件+最终state累积) + custom(Agent检索推理→thought事件)
        # checkpointer已移除(评审P2): 最终state从updates流累积, 不再aget_state
        state_acc: dict = {}
        import time as _time

        from src.core.config import get_settings
        deadline = get_settings().query_deadline_seconds
        started = _time.monotonic()
        aiter = graph.astream(
            {"question": req.question, "query": req.question, "tenant_id": tenant_id,
             "retry_count": 0, "documents": [], "search_decision": "", "generation": "", "verification": None,
             "conversation_history": history, "kb_ids": resolved_kb_ids, "intent": "", "source": "",
             "mode": req.mode, "safety": "allow", "user_id": user_id, "memory_context": ""},
            config=cfg, stream_mode=["updates", "custom"]).__aiter__()
        try:
            while True:
                # FIX-06: deadline必须对"无事件等待"生效 — 旧实现只在事件到达后比较时钟,
                # 图/模型调用真正挂起时循环卡死在__anext__, 连接无限占用(CHANGELOG声称的
                # '以error事件收尾'从未在挂起场景成立)。对anext本身限时, 剩余时间为超时窗。
                remaining = None
                if deadline:
                    remaining = deadline - (_time.monotonic() - started)
                    if remaining <= 0:
                        raise asyncio.TimeoutError()
                try:
                    if deadline:
                        mode, data = await asyncio.wait_for(aiter.__anext__(), timeout=remaining)
                    else:
                        mode, data = await aiter.__anext__()
                except StopAsyncIteration:
                    break
                if mode == "custom":
                    # ponytail: tag==token 的custom事件(生成器逐字)走独立token事件, 其余(Agent检索)走thought
                    tag = data.get("tag") if isinstance(data, dict) else None
                    yield {"event": "token" if tag == "token" else "thought", "data": json.dumps(data, ensure_ascii=False)}
                elif mode == "updates":
                    for node, update in (data or {}).items():
                        # ponytail: 返回空dict的节点(如pre_rewrite直通)在updates流里是None — update(None)会崩
                        if update:
                            state_acc.update(update)  # 最终state累积(替代aget_state)
                        yield {"event": "step", "data": json.dumps({"node": node, **_step_detail(node, update or {})}, ensure_ascii=False)}
        except asyncio.TimeoutError:
            with contextlib.suppress(Exception):
                await aiter.aclose()  # 关闭上游生成器(finalize资源), 不吞取消
            yield {"event": "error", "data": json.dumps(
                {"message": f"查询超时(>{deadline}s), 请缩小问题范围或稍后再试"}, ensure_ascii=False)}
            return  # WP-06/FIX-06: 流式超时必须可收尾(客户端收到error事件而非挂死)
        except asyncio.CancelledError:
            with contextlib.suppress(Exception):
                await aiter.aclose()  # 客户端断开: 关上游再上抛, 不吞取消
            raise
        values = state_acc
        try:
            await _persist(mysql, conv_id, user_id, req.question, values.get("generation", ""),
                           metadata=_answer_metadata(values), mode=req.mode,
                           save_user=not req.regenerate, replace_last_assistant=req.regenerate)
        except Exception as e:
            # 存储抖动不应打断已生成的回答: 记日志后done事件照发(token已推完, 缺done前端只会挂起)
            log.warning("conversation_persist_failed", error=type(e).__name__, msg=str(e))
        docs = values.get("documents", [])
        ver = values.get("verification") or {}
        # A1 写闭环: 入持久化队列(后台worker消费)
        _schedule_memory_write(memory_queue, user_id, req.question,
                               values.get("generation", ""), values.get("source", ""))
        yield {"event": "done", "data": json.dumps({
            "answer": values.get("generation", ""),
            "citations": [{"chunk_id": d.chunk_id, "document_id": d.document_id,
                           "page": d.locator.get("page", 0), "preview": d.content[:150],
                           "score": round(d.score, 3)} for d in docs],
            "grounded": bool(ver.get("grounded")), "retry_count": values.get("retry_count", 0),
            "conversation_id": conv_id, "source": values.get("source", ""),
        }, ensure_ascii=False)}

    async def event_gen():
        collector, usage_token = (begin_usage_collection(user_id, reservation.request_id)
                                  if reservation is not None else (None, None))
        completed = False
        try:
            async for event in _event_gen():
                if event.get("event") == "done":
                    completed = True
                yield event
        finally:
            try:
                from src.ops import telemetry
                telemetry.record_sse(completed)
            except Exception:
                pass
            await _finish_query_accounting(
                mysql, reservation, collector, usage_token, failed=not completed)

    return EventSourceResponse(event_gen())
