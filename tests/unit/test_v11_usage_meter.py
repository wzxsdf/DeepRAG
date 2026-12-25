"""v1.1 usage collector: accurate-vs-cumulative callback usage and cost calculations."""

import json
from types import SimpleNamespace
from uuid import uuid4

import pytest
from langchain_core.messages import AIMessage, HumanMessage

from src.security import usage as u


@pytest.fixture(autouse=True)
def _prices(monkeypatch):
    from src.core.config import get_settings

    monkeypatch.setattr(get_settings(), "usage_price_table_json", json.dumps(
        {"test-model": {"input_micros_per_million": 2_000_000, "output_micros_per_million": 8_000_000}}))


def test_usage_collector_uses_provider_usage_when_plausible():
    c = u.UsageCollector("u1", "r1")
    c.start("run1", "generate", "test-model", 100)
    c.end("run1", completion_est=20, usage={"input_tokens": 110, "output_tokens": 30})
    ev = c.events[0]
    assert (ev.prompt_tokens, ev.completion_tokens, ev.estimated) == (110, 30, False)
    assert ev.cost_micros == 460  # 110*2 + 30*8 micro-yuan per million-token prices


def test_usage_collector_rejects_cumulative_stream_overcount():
    c = u.UsageCollector("u1", "r1")
    c.start("run1", "generate", "test-model", 100)
    c.end("run1", completion_est=20, usage={"input_tokens": 100_000, "output_tokens": 100_000})
    ev = c.events[0]
    assert ev.estimated is True
    assert (ev.prompt_tokens, ev.completion_tokens) == (100, 20)
    assert ev.cost_micros == 360


def test_langchain_callback_records_in_current_query_context():
    collector, token = u.begin_usage_collection("u1", "req1")
    try:
        cb = u.ModelUsageCallback("generate", "test-model")
        run_id = str(uuid4())
        cb.on_chat_model_start({}, [[HumanMessage(content="hello world")]], run_id=run_id)
        msg = AIMessage(content="hi", usage_metadata={"input_tokens": 12, "output_tokens": 3,
                                                     "total_tokens": 15})
        resp = SimpleNamespace(generations=[[SimpleNamespace(message=msg, text="hi")]], llm_output={})
        cb.on_llm_end(resp, run_id=run_id)
        assert collector.totals()["calls"] == 1
        assert collector.events[0].purpose == "generate"
        # 12 input / 3 output are plausible against the estimated prompt/output lengths.
        assert collector.events[0].estimated is False
    finally:
        u.end_usage_collection(token)


def test_direct_embedding_estimate_outside_collector_is_noop():
    u.record_estimated_usage("embedding", "m", "text")  # no collector -> no error, nothing retained
    collector, token = u.begin_usage_collection("u1", "req2")
    try:
        u.record_estimated_usage("embedding", "m", "一段中文文本")
        assert collector.events and collector.events[0].estimated is True
    finally:
        u.end_usage_collection(token)
