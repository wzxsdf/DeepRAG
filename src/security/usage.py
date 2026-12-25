"""v1.1 模型用量采集: 上下文内挂一个 collector，查询结束后统一记入 ledger/结算预算.

LangChain callback 对非流式通常能给出准确 usage；部分流式端点逐块回报累计 usage，
LangChain 回调求和可能虚高（见 evaluation/longbench/usage.py）。这里用输入/输出字符
估算做合理性校验：超出合理范围时采用保守估算并标记 estimated=1，不拿虚高的数扣用户额度。
不处于查询上下文（CLI/离线评测/脚本）时不采集，不影响既有调用路径。
"""

from __future__ import annotations

import json
import math
from contextvars import ContextVar, Token
from dataclasses import asdict, dataclass
from typing import Any

from langchain_core.callbacks import BaseCallbackHandler


@dataclass
class UsageEvent:
    purpose: str
    model: str
    prompt_tokens: int
    completion_tokens: int
    cost_micros: int
    estimated: bool = False

    def as_dict(self) -> dict:
        return asdict(self)


def estimate_text_tokens(text: Any) -> int:
    """Conservative token estimate: CJK ≈ 1 token/char, other text ≈ 4 chars/token."""
    if text is None:
        return 0
    s = str(text)
    cjk = sum(1 for ch in s if "\u3400" <= ch <= "\u9fff" or "\uf900" <= ch <= "\ufaff")
    other = max(0, len(s) - cjk)
    return max(1 if s else 0, cjk + math.ceil(other / 4))


def _message_text(messages: Any) -> str:
    """Flatten LangChain message/prompt values into text for a rough prompt-token estimate."""
    try:
        if isinstance(messages, list) and messages and isinstance(messages[0], list):
            messages = [m for batch in messages for m in batch]
        if not isinstance(messages, list):
            messages = [messages]
        parts = []
        for m in messages:
            content = getattr(m, "content", m)
            if isinstance(content, list):
                content = " ".join(str(x.get("text", x)) if isinstance(x, dict) else str(x) for x in content)
            parts.append(str(content))
            tool_calls = getattr(m, "tool_calls", None)
            if tool_calls:
                parts.append(str(tool_calls))
        return "\n".join(parts)
    except Exception:
        return str(messages)


def _price_table() -> dict:
    from src.core.config import get_settings

    raw = (get_settings().usage_price_table_json or "").strip()
    if not raw:
        return {}
    try:
        table = json.loads(raw)
        return table if isinstance(table, dict) else {}
    except (ValueError, TypeError):
        return {}


def estimate_cost_micros(model: str, prompt_tokens: int, completion_tokens: int) -> int:
    """Cost in micro-yuan from a configured table: values are micro-yuan per 1M tokens."""
    table = _price_table()
    entry = table.get(model) or table.get("*") or {}
    try:
        pin = int(entry.get("input_micros_per_million", 0))
        pout = int(entry.get("output_micros_per_million", 0))
    except (AttributeError, TypeError, ValueError):
        pin = pout = 0
    return max(0, round((int(prompt_tokens) * pin + int(completion_tokens) * pout) / 1_000_000))


@dataclass
class _Pending:
    purpose: str
    model: str
    prompt_est: int


class UsageCollector:
    def __init__(self, user_id: str, request_id: str):
        self.user_id = user_id
        self.request_id = request_id
        self.events: list[UsageEvent] = []
        self._pending: dict[str, _Pending] = {}

    def start(self, run_id: str, purpose: str, model: str, prompt_est: int) -> None:
        self._pending[str(run_id)] = _Pending(purpose, model, max(0, int(prompt_est)))

    def end(self, run_id: str, *, completion_est: int, usage: dict | None = None) -> None:
        pending = self._pending.pop(str(run_id), None)
        if pending is None:
            return
        use_prompt, use_completion = pending.prompt_est, max(0, int(completion_est))
        estimated = True
        if usage:
            try:
                in_tok = int(usage.get("input_tokens") or usage.get("prompt_tokens") or 0)
                out_tok = int(usage.get("output_tokens") or usage.get("completion_tokens") or 0)
                # Reject the known cumulative-stream overcount. Allow headroom for hidden reasoning.
                if (in_tok > 0 and out_tok >= 0
                        and in_tok <= max(pending.prompt_est * 4 + 64, 128)
                        and out_tok <= max(completion_est * 4 + 2048, 4096)):
                    use_prompt, use_completion, estimated = in_tok, out_tok, False
            except (TypeError, ValueError):
                pass
        cost = estimate_cost_micros(pending.model, use_prompt, use_completion)
        self.events.append(UsageEvent(pending.purpose, pending.model, use_prompt, use_completion,
                                      cost, estimated))

    def fail(self, run_id: str) -> None:
        pending = self._pending.pop(str(run_id), None)
        if pending is not None:
            cost = estimate_cost_micros(pending.model, pending.prompt_est, 0)
            self.events.append(UsageEvent(pending.purpose, pending.model, pending.prompt_est, 0, cost, True))

    def add_estimated(self, purpose: str, model: str, text: Any, *, completion_tokens: int = 0) -> None:
        prompt = estimate_text_tokens(text)
        cost = estimate_cost_micros(model, prompt, completion_tokens)
        self.events.append(UsageEvent(purpose, model, prompt, completion_tokens, cost, True))

    def totals(self) -> dict:
        return {
            "calls": len(self.events),
            "prompt_tokens": sum(e.prompt_tokens for e in self.events),
            "completion_tokens": sum(e.completion_tokens for e in self.events),
            "tokens": sum(e.prompt_tokens + e.completion_tokens for e in self.events),
            "cost_micros": sum(e.cost_micros for e in self.events),
            "estimated_calls": sum(1 for e in self.events if e.estimated),
        }


_current_usage: ContextVar[UsageCollector | None] = ContextVar("deeprag_usage_collector", default=None)


def current_usage() -> UsageCollector | None:
    return _current_usage.get()


def begin_usage_collection(user_id: str, request_id: str) -> tuple[UsageCollector, Token]:
    collector = UsageCollector(user_id, request_id)
    return collector, _current_usage.set(collector)


def end_usage_collection(token: Token) -> None:
    _current_usage.reset(token)


class ModelUsageCallback(BaseCallbackHandler):
    """Attached to purpose-specific LangChain models by ModelGateway; no collector ⇒ cheap no-op."""

    def __init__(self, purpose: str, model: str):
        self.purpose = purpose
        self.model = model

    def on_chat_model_start(self, serialized, messages, *, run_id, **kwargs):  # noqa: N802 (LangChain API)
        try:
            from src.ops import telemetry
            telemetry.model_call_start(str(run_id), self.purpose)
        except Exception:
            pass
        try:
            collector = current_usage()
            if collector is not None:
                collector.start(str(run_id), self.purpose, self.model, estimate_text_tokens(_message_text(messages)))
        except Exception:
            pass

    def on_llm_end(self, response, *, run_id, **kwargs):  # noqa: N802
        try:
            from src.ops import telemetry
            telemetry.model_call_end(str(run_id), success=True, purpose=self.purpose)
        except Exception:
            pass
        try:
            collector = current_usage()
            if collector is None:
                return
            usage = None
            completion_text = ""
            try:
                gens = getattr(response, "generations", None) or []
                gen = gens[0][0] if gens and gens[0] else None
                msg = getattr(gen, "message", None)
                if msg is not None:
                    completion_text = _message_text([msg])
                    usage = getattr(msg, "usage_metadata", None)
                completion_text = completion_text or str(getattr(gen, "text", "") or "")
                if not usage:
                    tu = (getattr(response, "llm_output", None) or {}).get("token_usage") or {}
                    usage = tu if tu else None
            except Exception:
                pass
            collector.end(str(run_id), completion_est=estimate_text_tokens(completion_text), usage=usage)
        except Exception:
            pass

    def on_llm_error(self, error, *, run_id, **kwargs):  # noqa: N802
        try:
            from src.ops import telemetry
            telemetry.model_call_end(str(run_id), success=False, purpose=self.purpose)
        except Exception:
            pass
        try:
            collector = current_usage()
            if collector is not None:
                collector.fail(str(run_id))
        except Exception:
            pass


def record_estimated_usage(purpose: str, model: str, text: Any, *, completion_tokens: int = 0) -> None:
    """For direct HTTP embedding/rerank calls that don't pass through LangChain callbacks."""
    collector = current_usage()
    if collector is not None:
        collector.add_estimated(purpose, model, text, completion_tokens=completion_tokens)
