# 知识库检索工具 - 优化版

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import tool

# ponytail: 工具返回的单片段截断(20261208: 原150字符常把中文陈述拦腰截断, ReAct/plan拿到
# 半句话只能靠常识补全 — P0_VERIFICATION遗留待办; top_n=3 × 600 ≈ 1.8k字符, 总预算可控)。
# 消费方: 本工具 + plan_agent的kb步骤(共用此常量, 两处口径一致)。
SNIPPET_MAX_CHARS = 600


@tool
async def search_kb_tool(query: str, config: RunnableConfig) -> str:
    """在知识库检索与查询相关的文档片段。

    当需要查找知识库中的事实证据(如简历内容、上传文档、公司资料等)时调用此工具。
    通过向量检索和重排序返回最相关的文档片段。

    Args:
        query: 检索查询，应该使用关键词或简洁的问题
        config: 运行时配置，自动注入retriever、tenant_id、kb_ids等参数

    Returns:
        str: 检索结果，每个文档片段显示前600字符，或错误信息

    Examples:
        >>> await search_kb_tool.invoke("张三的工作经历", config={...})
        "- 张三，2018-2020年在ABC公司担任软件工程师..."
        "- 张三，2020年至今在XYZ公司担任技术主管..."

        >>> await search_kb_tool.invoke("公司产品线", config={...})
        "- 公司主要产品包括AI助手、数据分析平台..."
        "- 产品客户群体覆盖金融、医疗、教育等领域..."
    """
    from src.retrieval.reranker import DEFAULT_RETRIEVAL_CANDIDATES, rerank
    from src.storage.protocol import RetrievalFilter

    cfg = (config or {}).get("configurable", {})
    retriever = cfg.get("retriever")

    if retriever is None:
        return "(检索器未配置)"

    tenant_id = cfg.get("tenant_id", "default")
    kb_ids = cfg.get("kb_ids")

    try:
        # 召回扩大候选池，再由Cross-Encoder精排到工具摘要需要的3条
        docs = await retriever.retrieve(
            query,
            RetrievalFilter(tenant_id=tenant_id, kb_ids=kb_ids),
            top_k=DEFAULT_RETRIEVAL_CANDIDATES,
        )

        # 重排序：top_n=3
        docs = await rerank(query, docs, top_n=3)

        # 格式化结果(截断加省略号标注, 模型能分辨是片段非全文)
        results = []
        for doc in docs:
            content = doc.content[:SNIPPET_MAX_CHARS]
            if len(doc.content) > SNIPPET_MAX_CHARS:
                content += "..."
            results.append(f"- {content}")

        return "\n".join(results) or "(无结果)"

    except Exception as e:
        return f"(检索失败: {type(e).__name__})"


__all__ = ["search_kb_tool", "SNIPPET_MAX_CHARS"]
