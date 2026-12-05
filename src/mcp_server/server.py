# ponytail: DeepRAG MCP server(20261206) — FastMCP薄壳(stdio), 让Claude Code/Cursor等Agent把
# DeepRAG知识库当工具用。安装: pip install -e ".[mcp]"; 运行: deeprag-mcp(读项目.env同款配置)。
# 鉴权: env DEEPRAG_MCP_TOKEN=JWT(后端/auth/login签发) → 检索范围=公共库+本人私有库(与API同口径)。
# 工具: kb_list(列可见库) / kb_search(检索片段, 便宜快) / kb_ask(完整CRAG问答, 10-30s)。

from functools import lru_cache

from mcp.server.fastmcp import FastMCP

mcp = FastMCP("deeprag", instructions=(
    "DeepRAG知识库检索服务(Corrective RAG)。kb_search: 先用关键词式query检索知识库片段(便宜快, "
    "适合多轮探查); kb_ask: 完整CRAG问答(检索→证据评估→生成→校验, 10-30s, 答案自带引用与"
    "grounded标记, source!=kb_grounded表示未经知识库验证需谨慎引用)。两个工具都只访问该token"
    "用户可见的知识库(公共库+本人私有库)。"
))


@lru_cache(maxsize=1)
def _get_settings():
    from src.core.config import get_settings
    return get_settings()


_deps_cache = None


async def _deps():
    """懒建共享资源(MySQL池+HybridRetriever, 对象存储按STORAGE_BACKEND装配), 进程内复用.
    验签查库全async(与server同一事件循环 — 嵌套asyncio.run在stdio anyio主循环下会死挂, e2e实踩)."""
    global _deps_cache
    if _deps_cache is None:
        import os
        from src.mcp_server.core import McpDeps, resolve_token_user_async
        user_id, tenant_id = await resolve_token_user_async(os.getenv("DEEPRAG_MCP_TOKEN", ""))
        from src.core.config import get_settings
        from src.storage.factory import build_object_store
        from src.storage.mysql import MySQLStore
        from src.storage.qdrant_store import QdrantWriter
        from src.retrieval.hybrid import HybridRetriever
        s = get_settings()
        mysql = MySQLStore(cfg=s.mysql_cfg)
        await mysql.connect()
        qdrant = QdrantWriter(cfg=s.qdrant_cfg)
        retriever = HybridRetriever(qdrant=qdrant, oss=build_object_store(s), mysql=mysql, settings=s)
        _deps_cache = McpDeps(mysql=mysql, retriever=retriever, user_id=user_id, tenant_id=tenant_id)
    return _deps_cache


def _err(e: Exception) -> str:
    """工具内异常→结构化文本(MCP工具约定: 返回错误说明而非抛栈, 交由Agent理解重试)."""
    from src.mcp_server.core import McpAuthError
    if isinstance(e, McpAuthError):
        return f"auth_error: {e}"
    return f"error: {type(e).__name__}: {e}"


@mcp.tool()
async def kb_list() -> str:
    """列出当前token用户可见的DeepRAG知识库(公共库+本人私有库, 含文档数). 用途: 检索前先看有哪些库."""
    import json
    try:
        from src.mcp_server.core import list_visible_kbs
        deps = await _deps()
        return json.dumps({"kbs": await list_visible_kbs(deps)}, ensure_ascii=False)
    except Exception as e:
        return _err(e)


@mcp.tool()
async def kb_search(query: str, kb_ids: list[str] | None = None, top_k: int = 5) -> str:
    """在DeepRAG知识库做混合检索(BGE-M3+BM25+Cross-Encoder精排), 返回top片段(分数/页码/预览).
    不调LLM、快且便宜, 适合Agent多轮探查. query用关键词式表达效果最好."""
    import json
    try:
        from src.mcp_server.core import search_kb
        deps = await _deps()
        return json.dumps(await search_kb(deps, query, kb_ids=kb_ids, top_k=top_k), ensure_ascii=False)
    except Exception as e:
        return _err(e)


@mcp.tool()
async def kb_ask(question: str, kb_ids: list[str] | None = None) -> str:
    """DeepRAG完整CRAG问答: 检索→证据评估→生成→grounded校验→(必要时)改写重检索. 10-30s.
    返回answer+citations+source: source=kb_grounded表示答案经知识库校验且引用有效;
    其他source表示未经知识库验证(诚实降级), 引用需谨慎."""
    import json
    try:
        from src.mcp_server.core import kb_ask as core_ask
        deps = await _deps()
        return json.dumps(await core_ask(deps, _get_settings(), question, kb_ids=kb_ids),
                          ensure_ascii=False)
    except Exception as e:
        return _err(e)


def main():
    """pyproject入口 deeprag-mcp — stdio传输(Claude Code/Cursor标准接法)."""
    # 日志先改道stderr(20261206): stdout是MCP JSON-RPC协议通道, 节点日志混入会令客户端
    # 狂刷"Failed to parse JSONRPC message"(e2e实踩)。必须在预热导入(会打日志)之前。
    from src.core.logging import setup_logging
    setup_logging(to_stderr=True)
    # 预热重依赖链(20261206 e2e实踩): numpy等C扩展若延迟到stdio anyio循环运行中首次import
    # (工具执行时拉起HybridRetriever→qdrant_client→numpy), 在Windows上ExtensionFileLoader
    # 会无限期挂死(py-spy实锤: 多次dump全部停在multiarray.pyd的create_module); 而stdio循环
    # 启动前同步导入与普通进程无异(~2-3s)。代价仅server启动稍慢, 换取首次工具调用不再挂死。
    from src.retrieval.hybrid import HybridRetriever  # noqa: F401 (预热: 拉起qdrant_client/numpy链)
    from src.storage.factory import build_object_store  # noqa: F401 (预热: oss后端链)
    mcp.run()


if __name__ == "__main__":
    main()
