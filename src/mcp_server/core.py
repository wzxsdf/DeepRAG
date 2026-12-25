# ponytail: MCP工具纯逻辑层(20261206) — 不import mcp SDK(单测离线可跑, CI依赖闭包不变),
# server.py是FastMCP薄壳。安全口径与API层一致: token→users表→用户, 检索范围=公共库+本人私有库
# (显式kb_ids逐个校验, 空则服务端解析; 无可见库落哨兵) — 复用20261204越权修复的同一套语义。

import hmac
import os
import time
from dataclasses import dataclass
from typing import Any

NO_VISIBLE_KB_SENTINEL = "__no_visible_kb__"  # 与apps.api.query同语义(检索必落空, 而非放行全租户)


@dataclass
class McpDeps:
    """工具依赖包(server.py装配一次, core只认这个结构 — 便于测试注入假对象)."""
    mysql: Any          # MySQLStore(已connect)
    retriever: Any      # Retriever Protocol(HybridRetriever)
    user_id: str
    tenant_id: str


class McpAuthError(Exception):
    """token缺失/无效 → MCP工具返回结构化错误文本(工具层不抛异常, 交由LLM理解)."""


async def resolve_token_user_async(token: str | None, mysql: Any | None = None) -> tuple[str, str]:
    """DEEPRAG_MCP_TOKEN(JWT) → (user_id, tenant_id); 缺失/无效/用户不存在/已吊销 → McpAuthError.

    两种令牌都认: 长效接入令牌(typ=mcp, Web端「MCP 接入」面板签发, 需与users.mcp_token_hash比对 —
    重新生成即旧令牌失效) 与登录JWT(24h, 兼容v0.3.0口径).
    全async(20261206重构): 原sync版内部asyncio.run嵌套事件循环, 在MCP stdio server的anyio
    主循环里经to_thread再嵌套会死挂(e2e实踩)。现与server共用同一事件循环。
    WP-04: 传mysql则复用共享池现查users表(server每次工具调用都走这条路径, 令牌轮换立即生效);
    不传保持短连接直查(CLI/单测口径, lifespan共享池在该进程不存在)。"""
    from src.core.env import env_file_path
    from src.security.auth import MCP_TOKEN_TYPE, decode_claims, hash_mcp_token
    explicit = env_file_path()
    if explicit and not os.path.isfile(explicit):
        raise McpAuthError(f"DEEPRAG_ENV_FILE 指向的配置文件不存在: {explicit}")
    from src.core.config import get_settings
    if not os.getenv("JWT_SECRET") and not get_settings().jwt_secret:
        # ponytail: 找不到后端配置时验签必败, 原来只会报"令牌无效"(e2e实踩, 误导用户去换令牌) — 直接指向真因
        raise McpAuthError("未找到后端配置(.env): 当前目录没有 .env 且未设置 DEEPRAG_ENV_FILE, 无法验签令牌. "
                           "请设置 DEEPRAG_ENV_FILE=<DeepRAG 目录>/.env 后重启 MCP server")
    claims = decode_claims(token or "")
    if not claims or not claims.get("sub"):
        raise McpAuthError("DEEPRAG_MCP_TOKEN 未配置或无效: 请在Web端「MCP 接入」面板生成接入令牌")
    user_id = claims["sub"]
    own_pool = mysql is None
    if own_pool:
        from src.storage.mysql import MySQLStore
        mysql = MySQLStore(cfg=get_settings().mysql_cfg)
        await mysql.connect()
    try:
        row = await mysql.fetchrow(
            "SELECT tenant_id, mcp_token_hash, is_active, token_version FROM users WHERE id=%s", user_id)
    finally:
        if own_pool:
            await mysql.close()
    if not row:
        raise McpAuthError("token对应用户不存在")
    if not row.get("is_active", 1):
        raise McpAuthError("账号已停用")
    if int(claims.get("ver", 0)) != int(row.get("token_version") or 0):
        raise McpAuthError("登录会话已失效，请重新生成 MCP 接入令牌或重新登录")
    if claims.get("typ") == MCP_TOKEN_TYPE:
        stored = row.get("mcp_token_hash") or ""
        if not stored or not hmac.compare_digest(stored, hash_mcp_token(token or "")):
            raise McpAuthError("接入令牌已失效(已在Web端重新生成或清除): 请更新客户端配置里的 DEEPRAG_MCP_TOKEN")
    return user_id, row.get("tenant_id") or "default"


async def list_visible_kbs(deps: McpDeps) -> list[dict]:
    """该用户可见知识库(公共库+本人私有库, 含文档数) — 只读口径与前端列表一致."""
    from src.storage.repositories import KBRepository
    kbs = await KBRepository(deps.mysql).list_with_doc_count(user_id=deps.user_id)
    return [{"id": k.id, "name": k.name, "doc_count": k.doc_count} for k in kbs]


async def _resolve_kb_ids(deps: McpDeps, kb_ids: list[str] | None) -> list[str]:
    """与apps.api.query._resolve_query_kb_ids同一安全口径: 显式则逐个校验可见性, 空则解析可见库."""
    from fastapi import HTTPException  # ensure_kb_readable抛HTTPException, 统一转McpAuthError语义

    from apps.api.access import ensure_kb_readable
    from src.storage.repositories import KBRepository
    if kb_ids:
        for kb_id in kb_ids:
            try:
                ensure_kb_readable(await KBRepository(deps.mysql).get(kb_id), deps.user_id)
            except HTTPException as e:
                raise McpAuthError(f"知识库 {kb_id} 不可访问({e.status_code}): 仅公共库或本人私有库可检索")
        return list(kb_ids)
    visible = await KBRepository(deps.mysql).list_visible_ids(deps.user_id)
    return visible or [NO_VISIBLE_KB_SENTINEL]


async def search_kb(deps: McpDeps, query: str, kb_ids: list[str] | None = None,
                    top_k: int = 5) -> dict:
    """混合检索+Cross-Encoder精排, 返回结构化片段(分数/文档/页码/预览) — 不调LLM, 便宜且快.

    返回 {query, total, results:[{score,preview,page,document_id,kb_id,kb,parent_chars}]} 供Agent直接消费。
    parent_chars=该片段可用父块上下文的字符数: 为0说明对象存储不可达(典型: 宿主机进程连Docker全栈, 对象在容器卷里),
    不报错但答案质量下降 — 自检脚本据此判定部署方式对不对。"""
    from src.retrieval.reranker import DEFAULT_RETRIEVAL_CANDIDATES, rerank
    from src.storage.protocol import RetrievalFilter
    from src.storage.repositories import KBRepository

    kb_scope = await _resolve_kb_ids(deps, kb_ids)
    kb_name_by_id = {k.id: k.name for k in await KBRepository(deps.mysql).list_with_doc_count(user_id=deps.user_id)}
    docs = await deps.retriever.retrieve(query, RetrievalFilter(tenant_id=deps.tenant_id, kb_ids=kb_scope),
                                         top_k=DEFAULT_RETRIEVAL_CANDIDATES)
    ranked = await rerank(query, docs, top_n=max(1, min(top_k, 10)))
    return {
        "query": query,
        "total": len(ranked),
        "results": [{"score": round(d.score, 3), "preview": d.content[:200],
                     "page": d.locator.get("page", 0), "document_id": d.document_id,
                     "kb_id": (getattr(d, "kb_id", "") or ""), "kb": kb_name_by_id.get(getattr(d, "kb_id", ""), ""),
                     "parent_chars": len(d.parent_content or "")}
                    for d in ranked],
    }


async def kb_ask(deps: McpDeps, settings, question: str, kb_ids: list[str] | None = None) -> dict:
    """完整CRAG问答(检索→评估→生成→校验, 10-30s) — 返回answer/citations/source/grounded."""
    from src.agents.graph import build_graph
    kb_scope = await _resolve_kb_ids(deps, kb_ids)
    graph = build_graph(deps.retriever)
    values = await graph.ainvoke(
        {"question": question, "query": question, "tenant_id": deps.tenant_id, "retry_count": 0,
         "documents": [], "search_decision": "", "generation": "", "verification": None,
         "conversation_history": [], "kb_ids": kb_scope, "intent": "", "source": "",
         "mode": "kb", "safety": "allow", "user_id": deps.user_id, "memory_context": ""},
        config={"configurable": {"thread_id": f"mcp-{int(time.time())}"}})
    ver = values.get("verification") or {}
    return {"question": question, "answer": values.get("generation", ""),
            "source": values.get("source", ""), "grounded": bool(ver.get("grounded")),
            "citations": [{"document_id": d.document_id, "page": d.locator.get("page", 0),
                           "preview": d.content[:150], "score": round(d.score, 3)}
                          for d in values.get("documents", [])]}
