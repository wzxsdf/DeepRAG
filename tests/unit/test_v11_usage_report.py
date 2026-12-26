"""v1.1 usage report export (offline)."""

import pytest


class _FakeMySQL:
    def __init__(self, rows):
        self.rows = rows
        self.calls = []

    async def fetch(self, sql, *args):
        self.calls.append((sql, args))
        return self.rows


@pytest.mark.asyncio
async def test_usage_aggregate_groups_and_filters():
    from src.ops.usage_report import aggregate

    fake = _FakeMySQL([
        {"day": "2026-12-27", "model": "deepseek-ai/DeepSeek-V4.1-Flash", "purpose": "generate",
         "calls": 2, "prompt_tokens": 100, "completion_tokens": 40, "cost_micros": 500,
         "estimated_calls": 1},
        {"day": "2026-12-27", "model": "BAAI/bge-m3", "purpose": "embedding",
         "calls": 4, "prompt_tokens": None, "completion_tokens": None, "cost_micros": 12,
         "estimated_calls": 4},
    ])
    out = await aggregate(fake, days=7, user_id="u1")
    sql, args = fake.calls[0]
    assert "usage_ledger" in sql and "GROUP BY DATE(created_at), model, purpose" in sql
    assert "DATE_SUB(NOW(), INTERVAL %s DAY)" in sql and args == (7, "u1")
    assert out[0] == {"day": "2026-12-27", "model": "deepseek-ai/DeepSeek-V4.1-Flash",
                      "purpose": "generate", "calls": 2, "prompt_tokens": 100,
                      "completion_tokens": 40, "cost_micros": 500, "estimated_calls": 1,
                      "estimated_ratio": 0.5}
    assert out[1]["estimated_ratio"] == 1.0 and out[1]["prompt_tokens"] == 0


def test_usage_report_csv_and_totals():
    from src.ops.usage_report import summarize, to_csv

    rows = [
        {"day": "2026-12-27", "model": "m", "purpose": "generate", "calls": 2, "prompt_tokens": 100,
         "completion_tokens": 40, "cost_micros": 500, "estimated_calls": 1, "estimated_ratio": 0.5},
        {"day": "2026-12-27", "model": "e", "purpose": "embedding", "calls": 4, "prompt_tokens": 0,
         "completion_tokens": 0, "cost_micros": 12, "estimated_calls": 4, "estimated_ratio": 1.0},
    ]
    csv_text = to_csv(rows)
    lines = csv_text.splitlines()
    assert lines[0] == "day,model,purpose,calls,prompt_tokens,completion_tokens,cost_micros,estimated_calls,estimated_ratio"
    assert lines[1] == "2026-12-27,m,generate,2,100,40,500,1,0.5"
    assert summarize(rows) == {"calls": 6, "prompt_tokens": 100, "completion_tokens": 40,
                               "cost_micros": 512, "estimated_calls": 5}
