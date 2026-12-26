"""v1.1 runtime controls: emergency switch, global daily budget, model concurrency, admin usage/reset."""

import asyncio
import os
import uuid

import pytest
from fastapi import HTTPException

pytestmark = pytest.mark.skipif(os.getenv("DEEPRAG_IT") != "1",
                                reason="需要真实MySQL(DEEPRAG_IT=1)")


def _configure(monkeypatch, **values):
    from src.core.config import get_settings

    s = get_settings()
    defaults = dict(query_rate_per_minute=0, query_daily_budget=0, query_monthly_budget=0,
                    query_monthly_tokens_budget=0, query_monthly_cost_budget_micros=0,
                    global_monthly_cost_budget_micros=0, global_daily_cost_budget_micros=0,
                    model_max_concurrent_queries=0, query_reserve_tokens=0,
                    query_reserve_cost_micros=0, query_deadline_seconds=120)
    defaults.update(values)
    for k, v in defaults.items():
        monkeypatch.setattr(s, k, v)
    return s


def test_emergency_switch_blocks_queries_and_worker_before_model_calls(
        it_loop_run, fenced_store, monkeypatch):
    from apps.api.admin import SwitchUpdate, list_audit, ops_switches, update_ops_switch
    from apps.worker.runner import IngestionWorker
    from src.security.ops_switches import MODEL_CALLS

    run = it_loop_run
    store = fenced_store
    _configure(monkeypatch)
    admin_id = str(uuid.uuid4())
    run(store.execute(
        "INSERT INTO users (id, tenant_id, email, name, password_hash, role) "
        "VALUES (%s,'default',%s,'admin','x','admin')", admin_id, f"{admin_id}@it.local"))
    admin = {"user_id": admin_id, "role": "admin", "tenant_id": "default"}

    # Default: no row -> enabled.
    listing = run(ops_switches(admin=admin, mysql=store))
    sw = {s["name"]: s for s in listing["switches"]}
    assert sw[MODEL_CALLS]["enabled"] is False

    # Turn the emergency switch on (no restart required) and audit it.
    after = run(update_ops_switch(MODEL_CALLS, SwitchUpdate(enabled=True, reason="供应商事故"),
                                  admin=admin, mysql=store))
    assert after["enabled"] is True and after["reason"] == "供应商事故"
    assert after["updated_by"] == admin_id

    from apps.api.query import _begin_query_accounting
    with pytest.raises(HTTPException) as blocked:
        run(_begin_query_accounting(store, "user-" + uuid.uuid4().hex))
    assert blocked.value.status_code == 503
    assert "运维紧急停用" in blocked.value.detail and "供应商事故" in blocked.value.detail

    # Even with APP_ENV=production the switch is rejected before any reservation row is created.
    from src.core.config import get_settings
    monkeypatch.setattr(get_settings(), "app_env", "production")
    with pytest.raises(HTTPException) as prod_blocked:
        run(_begin_query_accounting(store, "user-" + uuid.uuid4().hex))
    assert prod_blocked.value.status_code == 503
    assert run(store.fetchrow("SELECT COUNT(*) AS c FROM usage_ledger"))["c"] == 0

    # Worker must not claim (and therefore not spend embedding budget on) new jobs while stopped.
    owner, kb, doc, ver, job = [f"sw-{uuid.uuid4().hex}" for _ in range(5)]
    run(store.execute(
        "INSERT INTO knowledge_bases (id, tenant_id, owner_id, name) VALUES (%s,'default',%s,'sw')", kb, owner))
    run(store.execute("INSERT INTO documents (id, kb_id, title) VALUES (%s,%s,'d')", doc, kb))
    run(store.execute(
        "INSERT INTO document_versions (id, document_id, oss_key, file_size, sha256, status) "
        "VALUES (%s,%s,%s,10,%s,'UPLOADED')", ver, doc, f"confirmed/{ver}.pdf", "a" * 64))
    run(store.execute(
        "INSERT INTO indexing_jobs (id, version_id, stage, status) VALUES (%s,%s,'PARSING','PENDING')", job, ver))
    worker = IngestionWorker(settings=get_settings(), mysql=store)
    assert run(worker.run_once()) is False
    assert run(store.fetchrow("SELECT status FROM indexing_jobs WHERE id=%s", job))["status"] == "PENDING"

    # Resume.
    off = run(update_ops_switch(MODEL_CALLS, SwitchUpdate(enabled=False, reason="恢复"),
                                admin=admin, mysql=store))
    assert off["enabled"] is False
    monkeypatch.setattr(get_settings(), "app_env", "development")
    assert run(_begin_query_accounting(store, "user-" + uuid.uuid4().hex)) is None
    audit = run(list_audit(limit=10, admin=admin, mysql=store))
    actions = [a["action"] for a in audit]
    assert actions.count("ops_switch.update") == 2
    assert all(a["actor_user_id"] == admin_id for a in audit if a["action"] == "ops_switch.update")


def test_global_daily_cost_budget_blocks_before_new_reservations(it_loop_run, fenced_store, monkeypatch):
    from src.security.quotas import QuotaExceededError, QuotaService
    from src.security.usage import UsageEvent

    _configure(monkeypatch, global_daily_cost_budget_micros=1500,
               query_reserve_cost_micros=1000)
    run = it_loop_run
    svc = QuotaService(fenced_store)
    u1, u2 = f"d1-{uuid.uuid4().hex}", f"d2-{uuid.uuid4().hex}"

    r1 = run(svc.begin_query(u1, "d1"))
    with pytest.raises(QuotaExceededError) as hit:
        run(svc.begin_query(u2, "d2"))
    assert hit.value.code == "global_daily_budget"
    run(svc.settle_query(r1, [UsageEvent("generate", "m", 100, 50, 500, False)]))
    assert run(svc.snapshot(u1))["global_daily_cost_micros"] == 500

    r2 = run(svc.begin_query(u2, "d3"))  # 500 actual + 1000 reservation == 1500 daily cap
    run(svc.settle_query(r2, [UsageEvent("generate", "m", 100, 50, 350, False)]))
    snap = run(svc.snapshot(u1))
    assert snap["global_daily_cost_micros"] == 850
    assert snap["global_monthly_cost_micros"] == 850
    # Worker-recorded usage (no pre-reservation) also feeds the daily counter.
    run(svc.record_usage(u1, "w1", [UsageEvent("embedding", "m", 10, 0, 200, True)]))
    snap = run(svc.snapshot(u1))
    assert snap["global_daily_cost_micros"] == 1050 and snap["global_monthly_cost_micros"] == 1050


def test_model_concurrency_lease_serializes_and_releases(it_loop_run, fenced_store, monkeypatch):
    from src.security.quotas import QuotaExceededError, QuotaService
    from src.security.usage import UsageEvent

    _configure(monkeypatch, model_max_concurrent_queries=1)
    run = it_loop_run
    svc = QuotaService(fenced_store)
    u1, u2 = f"c1-{uuid.uuid4().hex}", f"c2-{uuid.uuid4().hex}"

    r1 = run(svc.begin_query(u1, "c1"))
    assert run(fenced_store.fetchrow("SELECT COUNT(*) AS c FROM model_call_leases"))["c"] == 1
    with pytest.raises(QuotaExceededError) as hit:
        run(svc.begin_query(u2, "c2"))
    assert hit.value.code == "model_concurrency" and hit.value.retry_after == 5

    # settle (even a failed one) releases the slot
    run(svc.settle_query(r1, [], failed=True))
    assert run(fenced_store.fetchrow("SELECT COUNT(*) AS c FROM model_call_leases"))["c"] == 0

    r2 = run(svc.begin_query(u2, "c3"))
    # a crashed request's lease expires and is reclaimed on admission
    run(fenced_store.execute(
        "UPDATE model_call_leases SET expires_at = DATE_SUB(NOW(), INTERVAL 1 SECOND) WHERE lease_id=%s",
        r2.lease_id))
    r3 = run(svc.begin_query(u1, "c4"))
    assert run(fenced_store.fetchrow("SELECT COUNT(*) AS c FROM model_call_leases"))["c"] == 1
    run(svc.settle_query(r3, [UsageEvent("generate", "m", 1, 1, 0, False)]))
    assert run(fenced_store.fetchrow("SELECT COUNT(*) AS c FROM model_call_leases"))["c"] == 0

    async def racing():
        return await asyncio.gather(svc.begin_query(u1, "race1"), svc.begin_query(u2, "race2"),
                                    return_exceptions=True)

    results = run(racing())
    accepted = [r for r in results if not isinstance(r, Exception)]
    rejected = [r for r in results if isinstance(r, QuotaExceededError)]
    assert (len(accepted), len(rejected)) == (1, 1), results
    assert rejected[0].code == "model_concurrency"
    run(svc.settle_query(accepted[0], []))


def test_admin_reset_counters_and_recent_usage(it_loop_run, fenced_store, monkeypatch):
    from apps.api.admin import list_audit, recent_usage, reset_user_quota_counters
    from src.security.quotas import QuotaService
    from src.security.usage import UsageEvent

    _configure(monkeypatch)
    run = it_loop_run
    store = fenced_store
    admin_id, user_id = str(uuid.uuid4()), str(uuid.uuid4())
    for uid, role in ((admin_id, "admin"), (user_id, "user")):
        run(store.execute(
            "INSERT INTO users (id, tenant_id, email, name, password_hash, role) "
            "VALUES (%s,'default',%s,'u','x',%s)", uid, f"{uid}@it.local", role))
    admin = {"user_id": admin_id, "role": "admin", "tenant_id": "default"}
    svc = QuotaService(store)
    reservation = run(svc.begin_query(user_id, "reset-r1"))
    run(svc.settle_query(reservation, [UsageEvent("generate", "m", 120, 30, 321, False)]))
    run(svc.record_usage(user_id, "ing-1", [UsageEvent("embedding", "emb", 40, 0, 12, True)]))
    run(store.execute(
        "INSERT INTO quota_counters (counter_key, used_value) VALUES (%s,777) "
        "ON DUPLICATE KEY UPDATE used_value=777", "mc:global:999901"))

    usage = run(recent_usage(limit=10, user_id=user_id, admin=admin, mysql=store))
    assert usage["count"] == 2
    first = usage["items"][0]
    assert {"purpose", "model", "prompt_tokens", "completion_tokens", "cost_micros",
            "estimated", "request_id", "created_at"} <= set(first)
    assert any(i["estimated"] is True for i in usage["items"])
    assert all(i["user_id"] == user_id for i in usage["items"])
    all_usage = run(recent_usage(limit=10, admin=admin, mysql=store))
    assert all_usage["count"] >= 2

    before = run(svc.snapshot(user_id))
    assert before["monthly_cost_micros"] == 333 and before["monthly_queries"] == 1
    result = run(reset_user_quota_counters(user_id, admin=admin, mysql=store))
    assert result["counters_reset"] >= 1
    after = run(svc.snapshot(user_id))
    assert after["monthly_cost_micros"] == 0 and after["monthly_queries"] == 0
    assert after["monthly_tokens"] == 0
    # global counters and the ledger are retained
    assert run(store.fetchrow(
        "SELECT used_value FROM quota_counters WHERE counter_key='mc:global:999901'"))["used_value"] == 777
    assert run(store.fetchrow(
        "SELECT COUNT(*) AS c FROM usage_ledger WHERE user_id=%s", user_id))["c"] == 2
    audit = run(list_audit(limit=10, admin=admin, mysql=store))
    reset_entry = next(a for a in audit if a["action"] == "quota.reset_counters")
    assert reset_entry["target_id"] == user_id and reset_entry["details"]["counters_removed"] >= 1


def test_concurrent_admission_and_settlement_do_not_deadlock(it_loop_run, fenced_store, monkeypatch):
    """Capacity-smoke regression: a 6th admission racing the settle of 5 held slots must never
    surface a MySQL deadlock (1213) as HTTP 500. settle_query now takes sem:query first and
    updates counters in the same order as begin_query."""
    from src.security.quotas import QuotaExceededError, QuotaService

    _configure(monkeypatch, model_max_concurrent_queries=5)
    run = it_loop_run
    svc = QuotaService(fenced_store)
    uid = f"race5-{uuid.uuid4().hex}"
    for rnd in range(8):
        held = [run(svc.begin_query(uid, f"{rnd}-{i}")) for i in range(5)]

        async def race():
            return await asyncio.gather(
                svc.begin_query(uid, f"{rnd}-extra"),
                *[svc.settle_query(res, []) for res in held],
                return_exceptions=True,
            )

        results = run(race())
        extra = results[0]
        for item in results[1:]:
            assert isinstance(item, dict) and item.get("settled") is True, item
        if isinstance(extra, QuotaExceededError):
            assert extra.code == "model_concurrency"
        else:
            assert hasattr(extra, "reservation_id"), repr(extra)
            run(svc.settle_query(extra, []))
        assert run(fenced_store.fetchrow(
            "SELECT COUNT(*) AS c FROM model_call_leases"))["c"] == 0
