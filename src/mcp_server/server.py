# ponytail: DeepRAG MCP server(20261206) — FastMCP薄壳(stdio), 让Claude Code/Cursor等Agent把
# DeepRAG知识库当工具用。安装: pip install -e ".[mcp]" 或 uv tool install "git+...(见README)"; 运行: deeprag-mcp。
# 配置: 读项目.env(同后端) — 从非仓库目录启动时用 DEEPRAG_ENV_FILE=/abs/path/.env 显式指定。
# 鉴权: env DEEPRAG_MCP_TOKEN=接入令牌(Web端「MCP 接入」面板签发, 长效单活; 登录JWT也认) → 检索范围=公共库+本人私有库。
# WP-04: 授权结果不缓存 — 每次工具调用都验签+比对users.mcp_token_hash, 重新生成/清除令牌后下一次调用即auth_error。
# 工具: kb_list(列可见库) / kb_search(检索片段, 便宜快) / kb_ask(完整CRAG问答, 一般15~30s)。

from dataclasses import dataclass
from functools import lru_cache
from typing import Any

from mcp.server.fastmcp import FastMCP

mcp = FastMCP("deeprag", instructions=(
    "DeepRAG知识库检索服务(Corrective RAG)。kb_search: 先用关键词式query检索知识库片段(便宜快, "
    "适合多轮探查); kb_ask: 完整CRAG问答(检索→证据评估→生成→校验, 一般15~30s, 证据不足触发改写重检索时更久, "
    "答案自带引用与grounded标记, source!=kb_grounded表示未经知识库验证需谨慎引用)。两个工具都只访问该token"
    "用户可见的知识库(公共库+本人私有库)。"
))


@lru_cache(maxsize=1)
def _get_settings():
    from src.core.config import get_settings
    return get_settings()


@dataclass
class _Infra:
    """共享服务对象(WP-04): 只放无授权语义的基础设施, 授权结果(user_id/tenant_id)不进任何缓存."""
    mysql: Any
    retriever: Any


_infra_cache = None


async def _infra():
    """懒建共享服务对象(MySQL池+HybridRetriever, 对象存储按STORAGE_BACKEND装配), 进程内复用.
    池化/检索器装配全async(与server同一事件循环 — 嵌套asyncio.run在stdio anyio主循环下会死挂, e2e实踩)."""
    global _infra_cache
    if _infra_cache is None:
        from src.core.config import get_settings
        from src.retrieval.hybrid import HybridRetriever
        from src.storage.factory import build_object_store
        from src.storage.mysql import MySQLStore
        from src.storage.qdrant_store import QdrantWriter
        s = get_settings()
        mysql = MySQLStore(cfg=s.mysql_cfg)
        await mysql.connect()
        qdrant = QdrantWriter(cfg=s.qdrant_cfg)
        retriever = HybridRetriever(qdrant=qdrant, oss=build_object_store(s), mysql=mysql, settings=s)
        _infra_cache = _Infra(mysql=mysql, retriever=retriever)
    return _infra_cache


async def _deps():
    """每次工具调用现组依赖(WP-04): 服务对象复用_infra共享池(不重建连接),
    授权结果现查现验 — 签名/exp/sub/用户存在/mcp_token_hash比对全部每次执行.
    令牌在Web端重新生成/清除、用户被删或令牌过期后, 下一次kb_list/kb_search/kb_ask立即auth_error, 进程无需重启."""
    import os

    from src.mcp_server.core import McpDeps, resolve_token_user_async
    infra = await _infra()
    user_id, tenant_id = await resolve_token_user_async(os.getenv("DEEPRAG_MCP_TOKEN", ""), mysql=infra.mysql)
    return McpDeps(mysql=infra.mysql, retriever=infra.retriever, user_id=user_id, tenant_id=tenant_id)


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
    """DeepRAG完整CRAG问答: 检索→证据评估→生成→grounded校验→(必要时)改写重检索. 一般15~30s(取决于LLM端点;
    证据不足触发改写重检索时更久), 请把客户端工具超时设到120s以上.
    返回answer+citations+source: source=kb_grounded表示答案经知识库校验且引用有效;
    其他source表示未经知识库验证(诚实降级), 引用需谨慎."""
    import json
    try:
        from src.mcp_server.core import kb_ask as core_ask
        from src.mcp_server.warm import ensure_warm
        deps = await _deps()
        await ensure_warm()  # 重依赖链(CRAG图+LLM客户端)就绪; 未就绪则等待, 事件循环不被阻塞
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
    # 配置定位最先做(20261206): DEEPRAG_ENV_FILE显式指定时, 后面所有导入与Settings都取同一份env
    from src.core.env import load_project_env
    load_project_env()
    # 预热重依赖链(20261206 e2e实踩): numpy等C扩展若延迟到stdio anyio循环运行中首次import
    # (工具执行时拉起HybridRetriever→qdrant_client→numpy), 在Windows上ExtensionFileLoader
    # 会无限期挂死(py-spy实锤: 多次dump全部停在multiarray.pyd的create_module); 而stdio循环
    # 启动前同步导入与普通进程无异(~2-3s)。代价仅server启动稍慢, 换取首次工具调用不再挂死。
    # 传输层先行载入, 缩小主线程与后台预热线程并发import的窗口。
    # 必须用 from-import 起别名(20261206 e2e实踩): 写成 `import mcp.server.stdio` 会在函数作用域把名字mcp
    # 重新绑到SDK包上, 遮蔽模块级的FastMCP实例 → mcp.run() 变成调用包对象(AttributeError: no attribute 'run')
    from mcp.server import stdio as _stdio  # noqa: F401

    # kb_ask的重依赖链(CRAG图+LLM客户端)放后台线程预热: 放循环里首次调用要空转~66s(日志实锤),
    # 全塞启动阶段又会拖慢initialize; 详见warm.py
    from src.mcp_server.warm import start_background_warm
    from src.retrieval.hybrid import HybridRetriever  # noqa: F401 (预热: 拉起qdrant_client/numpy链)
    from src.storage.factory import build_object_store  # noqa: F401 (预热: oss后端链)
    start_background_warm()
    mcp.run()


if __name__ == "__main__":
    main()
