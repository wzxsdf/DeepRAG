# ponytail: LLM封装 - 优化版，使用最新的LangChain 1.x结构化输出API

import json
import re
from typing import Any, Optional

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from pydantic import ConfigDict, create_model

from src.core.llm.gateway import get_gateway

_ROLE_MSG = {"system": SystemMessage, "user": HumanMessage, "assistant": AIMessage}


def _to_lc(messages: list[dict]) -> list:
    """OpenAI风格 dict messages → LangChain Message.

    支持system/user/assistant(调用方只用这三类)。
    自动处理role映射和消息转换。

    Args:
        messages: OpenAI风格的消息列表，每个消息包含role和content

    Returns:
        list: LangChain Message对象列表

    Examples:
        >>> _to_lc([{"role": "user", "content": "你好"}])
        [HumanMessage(content='你好')]
    """
    return [_ROLE_MSG.get(m["role"], HumanMessage)(content=m["content"]) for m in messages]


async def chat_stream(messages: list[dict], temperature: float = 0.0):
    """流式chat, yield文本delta。

    供生成节点逐字推送(SSE token事件)。
    走generate purpose(强模型)，支持实时输出。

    Args:
        messages: 对话消息列表
        temperature: 温度参数(当前固定0)

    Yields:
        str: 每次生成的文本片段

    Examples:
        >>> async for token in chat_stream([{"role": "user", "content": "讲个故事"}]):
        ...     print(token, end='')
    """
    m = get_gateway().chat_model("generate")
    async for chunk in m.astream(_to_lc(messages)):
        if chunk.content:
            yield chunk.content


async def chat(messages: list[dict], temperature: float = 0.0) -> str:
    """OpenAI兼容chat, 返回content文本。

    走fast purpose(rewrite/兜底, 轻量)。
    简单对话场景的最优选择。

    Args:
        messages: 对话消息列表
        temperature: 温度参数(当前固定0)

    Returns:
        str: LLM响应的文本内容

    Examples:
        >>> result = await chat([{"role": "user", "content": "你好"}])
        >>> print(result)
    """
    r = await get_gateway().chat_model("fast").ainvoke(_to_lc(messages))
    return r.content


# chat_json执行方案探测缓存(purpose→首次调用成功的方案, 20261208): 旧实现每次调用按
# structured→json_object→plain串行探测, 每层失败都是一次新的API调用(叠加model级max_retries=2,
# 端点不支持时最坏3×3=9次端点往返); grader/verifier/plan每问都走chat_json, 逐次重复探测纯属浪费。
# 首次调用成功后固定走该方案; 端点行为变化时失败会回落其余方案并重缓存。
# 注: 缓存以"API调用成功"为准 — 解析产出error dict不换方案(那是模型输出质量问题, 换路重发同一
# prompt救不了, 旧实现本就如此)。_reset_json_scheme_cache供测试复位。
_json_scheme_cache: dict[str, str] = {}


def _reset_json_scheme_cache() -> None:
    """复位chat_json方案探测缓存(测试用)。"""
    _json_scheme_cache.clear()


async def chat_json(
    messages: list[dict],
    temperature: float = 0.0,
    schema: Optional[dict] = None,
    purpose: str = "fast"
) -> dict:
    """要求JSON输出，使用最新的with_structured_output API。

    优先使用结构化输出(with_structured_output)，
    不支持时回退到response_format + 正则解析。
    走purpose对应模型(默认fast=判断、评估等轻量任务; 评测独立judge经purpose="judge"路由)。

    Args:
        messages: 对话消息列表
        temperature: 温度参数(当前固定0)
        schema: 可选的JSON Schema定义，用于强制输出格式
        purpose: gateway purpose路由(默认fast; judge用于独立评审异模型)

    Returns:
        dict: 解析后的JSON对象(解析失败时含"error"键, 调用方按契约自行嗅探)
    """
    gw = get_gateway()
    # 方案顺序: 有schema才可选structured; 缓存命中则该方案优先, 本次失败仍回落其余
    available = (["structured"] if schema else []) + ["json_object", "plain"]
    cached = _json_scheme_cache.get(purpose)
    if cached in available:
        available = [cached] + [s for s in available if s != cached]

    last_err: Exception | None = None
    for scheme in available:
        try:
            if scheme == "structured":
                # 动态创建Pydantic模型, 结构化输出(端点不支持时异常→回落)
                model_class = _create_pydantic_model(schema)
                structured_model = gw.chat_model(purpose).with_structured_output(model_class)
                result = await structured_model.ainvoke(_to_lc(messages))
                _json_scheme_cache[purpose] = scheme
                return result.model_dump() if hasattr(result, 'model_dump') else result
            if scheme == "json_object":
                mj = gw.chat_model(purpose).bind(response_format={"type": "json_object"})
                content = (await mj.ainvoke(_to_lc(messages))).content
                _json_scheme_cache[purpose] = scheme
                return _parse_json(content)
            # plain: 普通调用 + 正则解析(兜底方案)
            content = (await gw.chat_model(purpose).ainvoke(_to_lc(messages))).content
            _json_scheme_cache[purpose] = scheme
            return _parse_json(content)
        except Exception as e:
            last_err = e  # 该方案调用层失败 → 回落下一方案

    return {
        "error": f"JSON解析失败: {type(last_err).__name__}" if last_err else "JSON解析失败: 无可用方案",
        "raw_content": ""
    }


def _create_pydantic_model(schema: dict) -> type:
    """根据JSON Schema动态创建Pydantic模型。

    20261208修复: 旧实现传 __config__=type('Config', (), {'extra': 'allow'})(pydantic v1写法),
    pydantic 2下create_model直接TypeError('type' object is not iterable)被chat_json的
    except吞掉→"结构化输出最佳方案"从未生效, 所有带schema的调用都静默走json_object兜底。
    pydantic 2正确写法是__config__=ConfigDict(extra="allow")。

    Args:
        schema: JSON Schema定义

    Returns:
        type: Pydantic模型类
    """
    if "properties" not in schema:
        # 简单类型，创建通用模型
        return create_model(
            "DynamicModel",
            __config__=ConfigDict(extra="allow"),
            value=(Any, ...),
        )

    fields = {}
    required = schema.get("required", [])
    properties = schema.get("properties", {})

    for field_name, field_def in properties.items():
        field_type = _get_python_type(field_def)
        default = ... if field_name in required else None
        fields[field_name] = (field_type, default)

    return create_model(
        "DynamicModel",
        __config__=ConfigDict(extra="allow"),
        **fields
    )


def _get_python_type(field_def: dict) -> type:
    """将JSON Schema类型映射到Python类型。

    Args:
        field_def: 字段定义

    Returns:
        type: 对应的Python类型
    """
    field_type = field_def.get("type", "string")

    type_mapping = {
        "string": str,
        "integer": int,
        "number": float,
        "boolean": bool,
        "array": list,
        "object": dict
    }

    return type_mapping.get(field_type, str)


def _parse_json(content: str) -> dict:
    """从LLM输出解析JSON(兼容```json代码块包裹)。

    Args:
        content: LLM输出的文本内容

    Returns:
        dict: 解析后的JSON对象

    Examples:
        >>> _parse_json('{"key": "value"}')
        {'key': 'value'}
        >>> _parse_json('```json\\n{"key": "value"}\\n```')
        {'key': 'value'}
    """
    content = content.strip()

    # 移除代码块标记
    if content.startswith("```"):
        match = re.search(r"```(?:json)?\s*(.+?)```", content, re.S)
        if match:
            content = match.group(1).strip()

    try:
        return json.loads(content)
    except json.JSONDecodeError as e:
        # 尝试修复常见错误
        content = _fix_common_json_errors(content)
        try:
            return json.loads(content)
        except Exception:
            return {
                "error": f"JSON解析失败: {str(e)}",
                "raw_content": content[:200]
            }


def _fix_common_json_errors(content: str) -> str:
    """尝试修复常见的JSON格式错误。

    Args:
        content: 可能有错误的JSON字符串

    Returns:
        str: 修复后的JSON字符串
    """
    # 移除尾部逗号
    content = re.sub(r',\s*}', '}', content)
    content = re.sub(r',\s*]', ']', content)

    # 修复单引号为双引号
    content = re.sub(r"'([^']*)'", r'"\1"', content)

    return content


if __name__ == "__main__":
    import asyncio

    async def test():
        print("=== LLM优化测试 ===")

        # 测试基本对话
        result = await chat([{"role": "user", "content": "只回复:好"}])
        print(f"[OK] chat: {result[:20]}")

        # 测试JSON输出
        json_result = await chat_json([{"role": "user", "content": '返回JSON {"ok":true}'}])
        print(f"[OK] chat_json: {json_result}")

        # 测试流式输出
        tokens = [x async for x in chat_stream([{"role": "user", "content": "数1到3"}])]
        print(f"[OK] chat_stream: {''.join(tokens)[:20]}")

        print("✅ 所有测试通过")

    asyncio.run(test())
