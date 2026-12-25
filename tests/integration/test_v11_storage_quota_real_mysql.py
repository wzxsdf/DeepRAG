"""v1.1 storage/document/pending-job quotas and per-user overrides against real MySQL."""

import os
import uuid

import pytest

pytestmark = pytest.mark.skipif(os.getenv("DEEPRAG_IT") != "1", reason="需要真实MySQL(DEEPRAG_IT=1)")


def test_storage_and_document_quota_usage_and_override(it_loop_run, fenced_store, monkeypatch):
    from src.core.config import get_settings
    from src.security.storage_quota import StorageQuotaExceededError, StorageQuotaService
    from src.storage.repositories import UserRepository

    run = it_loop_run
    s = get_settings()
    for k, v in dict(user_document_limit=1, user_pending_job_limit=3, user_storage_limit_mb=10,
                    user_kb_limit=5, storage_backend="oss",
                    local_disk_high_watermark_percent=90).items():
        monkeypatch.setattr(s, k, v)
    uid, kb, doc, ver, job = [str(uuid.uuid4()) for _ in range(5)]
    run(UserRepository(fenced_store).create(uid, "default", f"{uid}@it.local", "quota", "x"))
    run(fenced_store.execute(
        "INSERT INTO knowledge_bases (id, tenant_id, owner_id, name) VALUES (%s,'default',%s,'q')",
        kb, uid))
    run(fenced_store.execute(
        "INSERT INTO documents (id, kb_id, title) VALUES (%s,%s,'doc')", doc, kb))
    run(fenced_store.execute(
        "INSERT INTO document_versions (id, document_id, oss_key, file_size, sha256, status) "
        "VALUES (%s,%s,'confirmed/x.pdf',123,'%s','UPLOADED')" % ("%s", "%s", "a" * 64),
        ver, doc))
    run(fenced_store.execute(
        "INSERT INTO indexing_jobs (id, version_id, stage, status) VALUES (%s,%s,'PARSING','PENDING')",
        job, ver))
    svc = StorageQuotaService(fenced_store)
    used = run(svc.usage(uid))
    assert used == {"storage_bytes": 123, "documents": 1, "knowledge_bases": 1, "pending_jobs": 1}
    with pytest.raises(StorageQuotaExceededError) as hit:
        run(svc.ensure_can_upload(uid, 10))
    assert hit.value.code == "document_quota"
    run(svc.set_overrides(uid, {"max_documents": 3, "max_storage_bytes": 100}, "admin"))
    with pytest.raises(StorageQuotaExceededError) as storage_hit:
        run(svc.ensure_can_upload(uid, 10))
    assert storage_hit.value.code == "storage_quota"
    run(svc.set_overrides(uid, {"max_documents": 3, "max_storage_bytes": 1000,
                                 "max_pending_jobs": 5}, "admin"))
    checked = run(svc.ensure_can_upload(uid, 500, confirm=True))
    assert checked["used"]["storage_bytes"] == 123 and checked["limits"]["max_documents"] == 3
    # soft delete releases usage; quota becomes available again
    run(fenced_store.execute("UPDATE documents SET deleted_at=NOW() WHERE id=%s", doc))
    used2 = run(svc.usage(uid))
    assert used2["documents"] == 0 and used2["storage_bytes"] == 0 and used2["pending_jobs"] == 0


def test_worker_claim_respects_per_owner_running_cap(it_loop_run, fenced_store):
    """With two slots and cap=1, a user's second job is skipped so another user gets a turn."""
    from src.storage.repositories import IndexingJobRepository

    run = it_loop_run

    def seed(owner: str, stamp: str) -> tuple[str, str, str]:
        kb, doc, ver, job = [f"fair-{uuid.uuid4().hex}" for _ in range(4)]
        run(fenced_store.execute(
            "INSERT INTO knowledge_bases (id, tenant_id, owner_id, name) VALUES (%s,'default',%s,'fair')",
            kb, owner))
        run(fenced_store.execute("INSERT INTO documents (id, kb_id, title) VALUES (%s,%s,'d')", doc, kb))
        run(fenced_store.execute(
            "INSERT INTO document_versions (id, document_id, oss_key, file_size, sha256, status) "
            "VALUES (%s,%s,%s,1,%s,'UPLOADED')", ver, doc, f"raw/{ver}.pdf", "a" * 64))
        run(fenced_store.execute(
            "INSERT INTO indexing_jobs (id, version_id, stage, status, next_run_at) "
            "VALUES (%s,%s,'PARSING','PENDING',%s)", job, ver, stamp))
        return doc, ver, job

    _, _, a1 = seed("owner-a", "2020-01-01 00:00:00")
    _, _, a2 = seed("owner-a", "2020-01-01 00:01:00")
    _, _, b1 = seed("owner-b", "2020-01-01 00:02:00")
    repo = IndexingJobRepository(fenced_store)
    first = run(repo.claim_next("worker-fair-1", 60, max_running_per_user=1))
    second = run(repo.claim_next("worker-fair-2", 60, max_running_per_user=1))
    assert first["id"] == a1
    assert second["id"] == b1, f"owner-a's second job {a2} must not take the second slot"
    # Without a cap, the normal FIFO would pick a2; a fresh DB-free path here is already RUNNING a1.
    third = run(repo.claim_next("worker-fair-3", 60, max_running_per_user=0))
    assert third["id"] == a2
