"""v1.1 ops helpers: Qdrant snapshot stream and alert evaluation (offline)."""

import json
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest


@pytest.mark.asyncio
async def test_qdrant_snapshot_create_download_and_restore(monkeypatch):
    from src.ops import qdrant_backup as qb

    calls = []

    class FakeClient:
        def collection_exists(self, collection):
            calls.append(("exists", collection))
            return True

        def create_snapshot(self, collection, wait=True):
            calls.append(("create", collection))
            return SimpleNamespace(name="snap-1")

        def delete_snapshot(self, collection, name, wait=True):
            calls.append(("delete", collection, name))

    class FakeQdrantWriter:
        def __init__(self, cfg=None, **kwargs):
            self.client = FakeClient()
            self.collection_name = "chunks"

    class Resp:
        content = b"SNAPSHOT-BYTES"
        is_error = False
        status_code = 200
        text = ""

        def raise_for_status(self):
            return None

    class FakeAsyncClient:
        def __init__(self, *a, **kw):
            pass
        async def __aenter__(self):
            return self
        async def __aexit__(self, *a):
            return None
        async def get(self, url, headers=None):
            calls.append(("get", url, headers))
            return Resp()
        async def post(self, url, headers=None, files=None):
            calls.append(("post", url, headers, files["snapshot"][1]))
            return Resp()

    monkeypatch.setattr("src.storage.qdrant_store.QdrantWriter", FakeQdrantWriter)
    monkeypatch.setattr(qb.httpx, "AsyncClient", FakeAsyncClient)
    name, data = await qb.create_snapshot_bytes()
    assert name == "snap-1" and data == b"SNAPSHOT-BYTES"
    assert ("exists", "chunks") in calls and ("create", "chunks") in calls
    assert ("delete", "chunks", "snap-1") in calls
    await qb.restore_snapshot_bytes(b"RESTORE-BYTES")
    assert any(c[0] == "post" and "snapshots/upload" in c[1] and c[3] == b"RESTORE-BYTES" for c in calls)


@pytest.mark.asyncio
async def test_qdrant_snapshot_empty_collection_roundtrip(monkeypatch):
    """A fresh stack has no collection until the first document is indexed."""
    from src.ops import qdrant_backup as qb

    calls = []
    state = {"exists": False}

    class FakeClient:
        def collection_exists(self, collection):
            return state["exists"]

        def create_snapshot(self, *a, **kw):
            raise AssertionError("must not snapshot a missing collection")

        def delete_collection(self, collection):
            calls.append(("delete_collection", collection))
            state["exists"] = False

    class FakeQdrantWriter:
        def __init__(self, cfg=None, **kwargs):
            self.client = FakeClient()
            self.collection_name = "chunks"

    class NoNetworkAsyncClient:
        def __init__(self, *a, **kw):
            raise AssertionError("missing-collection backup must not call Qdrant HTTP")

    monkeypatch.setattr("src.storage.qdrant_store.QdrantWriter", FakeQdrantWriter)
    monkeypatch.setattr(qb.httpx, "AsyncClient", NoNetworkAsyncClient)

    name, data = await qb.create_snapshot_bytes()
    assert name is None
    assert data == qb.EMPTY_COLLECTION_MARKER

    # Restoring onto a stack where nothing exists yet is a no-op.
    await qb.restore_snapshot_bytes(qb.EMPTY_COLLECTION_MARKER)
    assert calls == []

    # Restoring onto a stack that gained a collection after the backup drops it.
    state["exists"] = True
    await qb.restore_snapshot_bytes(qb.EMPTY_COLLECTION_MARKER)
    assert calls == [("delete_collection", "chunks")]


@pytest.mark.asyncio
async def test_qdrant_missing_collection_is_empty_and_deletion_idempotent():
    """Fresh production stack: no collection until the first document is indexed."""
    from src.storage.qdrant_store import QdrantWriter

    class MissingCollectionClient:
        def collection_exists(self, name):
            return False

        def query_points(self, *a, **kw):
            raise AssertionError("must not query a missing collection")

        def delete(self, *a, **kw):
            raise AssertionError("must not delete from a missing collection")

    w = object.__new__(QdrantWriter)
    w.client = MissingCollectionClient()
    w.collection_name = "chunks"
    assert w.query_hybrid([0.1], "hello", tenant_id="default") == []
    assert await w.query_hybrid_async([0.1], "hello", tenant_id="default") == []
    await w.delete_by_kb("kb-1")
    await w.delete_by_version("v-1")


class _MetricsMySQL:
    async def fetch(self, sql, *args):
        if "GROUP BY status" in sql:
            return [{"status": "PENDING", "c": 2}, {"status": "FAILED", "c": 7}]
        return [{"counter_key": f"mc:global:{datetime.now(timezone.utc):%Y%m}", "used_value": 900}]

    async def fetchrow(self, sql, *args):
        if "MAX(TIMESTAMPDIFF" in sql:
            return {"sec": 4000}
        if "lease_expires_at < NOW" in sql:
            return {"c": 1}
        return {"c": 7}


@pytest.mark.asyncio
async def test_metrics_and_alerts(tmp_path, monkeypatch):
    from src.core.config import get_settings
    from src.ops.metrics import collect_metrics, evaluate_alerts

    marker = tmp_path / "last_success.json"
    marker.write_text(json.dumps({"completed_at": "2020-01-01T00:00:00Z", "archive": "old.tar.gz"}),
                      encoding="utf-8")
    s = get_settings()
    for k, v in dict(storage_backend="oss", ops_backup_dir=str(tmp_path),
                    ops_alert_pending_age_seconds=1800, ops_alert_failed_jobs_last_hour=5,
                    ops_alert_disk_percent=85, ops_alert_backup_max_age_hours=36,
                    global_monthly_cost_budget_micros=1000).items():
        monkeypatch.setattr(s, k, v)
    metrics = await collect_metrics(_MetricsMySQL())
    alerts = evaluate_alerts(metrics)
    assert metrics["jobs_oldest_active_age_seconds"] == 4000
    assert metrics["failed_jobs_last_hour"] == 7
    assert len(alerts) >= 5 and any("备份" in a for a in alerts) and any("费用" in a for a in alerts)
