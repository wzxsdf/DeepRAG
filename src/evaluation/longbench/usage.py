# ponytail: LLM用量计量(20261207) — 一问一表的真实token用量, 并发跑批时归属精确, 且不改任何生产代码路径。
# 探头包在 LangChain 聊天模型类的两个入口上(临时替换类方法, 跑完恢复), 经contextvar归属到当前题:
#   - 非流式: _create_chat_result(每个非流式响应都经它转换) → 取 response.usage
#   - 流式:   _astream(内层生成器) → 逐块是端点原始(累计)usage, 取最后一块
# 为什么不用LangChain回调取usage: DeepSeek风格的流式端点在"每一块"里都带累计用量, LangChain聚合时把各块相加,
# on_llm_end给的usage虚高几十倍(实测真实约540/130的一次调用被记成71544/8666), 而回调里看不到原始块。
# 回调仍保留, 只用来数"一共发生了多少次LLM调用", 与探头计数对账。
# 为什么不包 OpenAI 客户端的 create: 库对返回值做 `async with`, 裸生成器替代会让流式调用抛错并被生产代码的
# 兜底静默换成非流式(答案照出但路径已变) — 对账机制标出来后改到了这一层。

from __future__ import annotations

import contextlib
import contextvars

from langchain_core.callbacks import BaseCallbackHandler

_current_meter: contextvars.ContextVar = contextvars.ContextVar("deeprag_bench_meter", default=None)


class UsageMeter(BaseCallbackHandler):
    """用法: meter = UsageMeter().activate(); await graph.ainvoke(state, config={"callbacks": [meter]});
    meter.totals()。activate() 把meter绑到当前asyncio任务(contextvar), 该任务及其子任务里的LLM调用都记到这里。"""

    def __init__(self) -> None:
        self.calls: list[dict] = []  # 探头记录(真实usage); usage缺失时各token字段为None
        self.callback_calls = 0  # LangChain回调看到的LLM调用次数(只对账, 不取usage)

    def activate(self) -> UsageMeter:
        _current_meter.set(self)
        return self

    def record(self, usage, model: str | None = None) -> None:
        """usage: openai 的 CompletionUsage 对象, 或 LangChain 的 usage_metadata 字典, 或 None(没回报)。"""
        if usage is None:
            self.calls.append({"model": model, "prompt_tokens": None, "completion_tokens": None,
                               "reasoning_tokens": None})
            return
        if isinstance(usage, dict):
            prompt, completion = usage.get("input_tokens"), usage.get("output_tokens")
            reasoning = (usage.get("output_token_details") or {}).get("reasoning")
        else:
            prompt, completion = usage.prompt_tokens, usage.completion_tokens
            reasoning = getattr(getattr(usage, "completion_tokens_details", None), "reasoning_tokens", None)
        self.calls.append({
            "model": model,
            "prompt_tokens": int(prompt or 0),
            "completion_tokens": int(completion or 0),
            "reasoning_tokens": int(reasoning or 0),  # 推理模型的隐藏思考token
        })

    def on_llm_end(self, response, *, run_id, **kwargs) -> None:
        self.callback_calls += 1

    def totals(self) -> dict:
        """聚合为可JSON落盘的用量记录(字段口径见 scoring.aggregate_usage)。"""
        out = {"calls": len(self.calls), "metered_calls": 0, "prompt_tokens": 0, "completion_tokens": 0,
               "reasoning_tokens": 0, "callback_calls": self.callback_calls}
        for c in self.calls:
            if c["prompt_tokens"] is not None:  # 端点没回报usage的调用只计数(metered_calls不加), 不估算
                out["metered_calls"] += 1
                out["prompt_tokens"] += c["prompt_tokens"]
                out["completion_tokens"] += c["completion_tokens"]
                out["reasoning_tokens"] += c["reasoning_tokens"]
        return out


def _tapped_astream(original):
    async def astream(self, messages, stop=None, run_manager=None, **kwargs):
        meter = _current_meter.get()
        last = None
        try:
            async for chunk in original(self, messages, stop=stop, run_manager=run_manager, **kwargs):
                usage = getattr(getattr(chunk, "message", None), "usage_metadata", None)
                if usage:
                    last = usage  # 累计口径: 最后一个带usage的块 = 整次调用的真实用量
                yield chunk
        finally:
            if meter is not None:
                meter.record(last, getattr(self, "model_name", None))
    return astream


def _tapped_result(original):
    def create_result(self, response, generation_info=None):
        meter = _current_meter.get()
        if meter is not None:
            meter.record(getattr(response, "usage", None), getattr(self, "model_name", None))
        return original(self, response, generation_info)
    return create_result


@contextlib.contextmanager
def tap_chat_models(models):
    """给这些 LangChain 聊天模型(按类, 去重)装计量探头; with 结束即恢复原类方法。
    只观测、原样透传: 两个包装都不改变入参、返回值与流式协议。"""
    patched: list[tuple[type, str, object]] = []
    seen: set[type] = set()
    for model in models:
        cls = type(model)
        if cls in seen:
            continue
        seen.add(cls)
        for name, wrap in (("_astream", _tapped_astream), ("_create_chat_result", _tapped_result)):
            original = getattr(cls, name)
            setattr(cls, name, wrap(original))
            patched.append((cls, name, original))
    try:
        yield
    finally:
        for cls, name, original in reversed(patched):
            setattr(cls, name, original)
