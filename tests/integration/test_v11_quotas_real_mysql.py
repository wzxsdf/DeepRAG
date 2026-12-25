"""v1.1 persistent quota reservations, concurrency limits and ledger against real MySQL."""

import asyncio
import os
import uuid

import pytest

pytestmark = pytest.mark.skipif(os.getenv("DEEPRAG_IT") != "1",
                                reason="需要真实MySQL(DEEPRAG_IT=1)")


def _configure(monkeypatch, **values):
    from src.core.config import get_settings

    s = get_settings()
    defaults = dict(query_rate_per_minute=0, query_daily_budget=0, query_monthly_budget=0,
                    query_monthly_tokens_budget=0, query_monthly_cost_budget_micros=0,
                    global_monthly_cost_budget_micros=0, query_reserve_tokens=10000,
                    query_reserve_cost_micros=1000)
    defaults.update(values)
    for k, v in defaults.items():
        monkeypatch.setattr(s, k, v)
    return s


def test_daily_quota_survives_restart_and_counts_atomically(it_loop_run, fenced_store, monkeypatch):
    from src.security.quotas import QuotaExceededError, QuotaService
    from src.security.usage import UsageEvent

    _configure(monkeypatch, query_daily_budget=2)
    run = it_loop_run
    uid = f"quota-{uuid.uuid4().hex}"
    svc = QuotaService(fenced_store)
    r1 = run(svc.begin_query(uid, "r1"))
    run(svc.settle_query(r1, [UsageEvent("generate", "m", 100, 20, 360, False)]))
    r2 = run(svc.begin_query(uid, "r2"))
    run(svc.settle_query(r2, []))  # e.g. cache hit: request counts, model cost does not
    with pytest.raises(QuotaExceededError) as hit:
        run(svc.begin_query(uid, "r3"))
    assert hit.value.code == "daily_quota"
    # new service/process reads the same DB counters: restart does not reset quota
    with pytest.raises(QuotaExceededError):
        run(QuotaService(fenced_store).begin_query(uid, "r4"))
    rows = run(fenced_store.fetch(
        "SELECT prompt_tokens, completion_tokens, cost_micros, estimated FROM usage_ledger WHERE request_id=%s",
        "r1"))
    assert rows and rows[0]["prompt_tokens"] == 100 and rows[0]["cost_micros"] == 360


def test_token_reservation_blocks_concurrent_overrun_and_settles_actual(it_loop_run, fenced_store, monkeypatch):
    from src.security.quotas import QuotaExceededError, QuotaService
    from src.security.usage import UsageEvent

    _configure(monkeypatch, query_monthly_tokens_budget=25000, query_reserve_tokens=10000)
    run = it_loop_run
    uid = f"tokens-{uuid.uuid4().hex}"
    svc = QuotaService(fenced_store)

    async def three():
        return await asyncio.gather(*[svc.begin_query(uid, f"req{i}") for i in range(3)],
                                    return_exceptions=True)
    results = run(three())
    accepted = [r for r in results if not isinstance(r, Exception)]
    rejected = [r for r in results if isinstance(r, QuotaExceededError)]
    assert (len(accepted), len(rejected)) == (2, 1), f"accepted={len(accepted)} results={results!r}"
    assert rejected[0].code == "monthly_tokens"
    for r in accepted:
        run(svc.settle_query(r, [UsageEvent("generate", "m", 150, 50, 500, False)]))
    snap = run(svc.snapshot(uid))
    assert snap["monthly_tokens"] == 400, "结算后只保留实际 token，预扣余量已释放"
    ledger = run(fenced_store.fetch(
        "SELECT id FROM usage_ledger WHERE request_id=%s", accepted[0].request_id))
    assert ledger


def test_global_cost_budget_protects_all_users_and_releases_on_settle(it_loop_run, fenced_store, monkeypatch):
    from src.security.quotas import QuotaExceededError, QuotaService
    from src.security.usage import UsageEvent

    _configure(monkeypatch, query_monthly_cost_budget_micros=10000,
               global_monthly_cost_budget_micros=1500, query_reserve_cost_micros=1000)
    run = it_loop_run
    svc = QuotaService(fenced_store)
    u1, u2 = f"a-{uuid.uuid4().hex}", f"b-{uuid.uuid4().hex}"
    r1 = run(svc.begin_query(u1, "g1"))
    with pytest.raises(QuotaExceededError) as hit:
        run(svc.begin_query(u2, "g2"))
    assert hit.value.code == "global_budget"
    run(svc.settle_query(r1, [UsageEvent("generate", "m", 100, 100, 500, False)]))
    r2 = run(svc.begin_query(u2, "g3"))  # 500 actual + 1000 reservation == 1500 global cap
    run(svc.settle_query(r2, [UsageEvent("generate", "m", 100, 50, 350, False)]))
    snap = run(svc.snapshot(u1))
    assert snap["global_monthly_cost_micros"] == 850


def test_admin_quota_overrides_take_effect_for_user(it_loop_run, fenced_store, monkeypatch):
    from src.security.quotas import QuotaExceededError, QuotaService

    _configure(monkeypatch, query_rate_per_minute=999)
    run = it_loop_run
    svc = QuotaService(fenced_store)
    uid = f"override-{uuid.uuid4().hex}"
    run(svc.set_overrides(uid, {"updates_per_minute": 1}, "admin"))
    run(svc.begin_query(uid, "o1"))
    with pytest.raises(QuotaExceededError) as hit:
        run(svc.begin_query(uid, "o2"))
    assert hit.value.code == "rate_limited"
    assert run(svc.get_overrides(uid))["updates_per_minute"] == 1
