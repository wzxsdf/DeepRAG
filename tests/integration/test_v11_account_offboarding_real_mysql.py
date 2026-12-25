"""v1.1 account offboarding: admin delete-user data cleanup + disable-cancels-jobs (real MySQL)."""

import os
import uuid

import pytest
from fastapi import HTTPException

pytestmark = pytest.mark.skipif(os.getenv("DEEPRAG_IT") != "1",
                                reason="需要真实MySQL(DEEPRAG_IT=1)")


class FakeQdrant:
    def __init__(self):
        self.deleted_versions = []
        self.client = None

    async def delete_by_version(self, version_id):
        self.deleted_versions.append(version_id)


class FakeOss:
    def __init__(self):
        self.deleted = []
        self.prefixes = []

    async def delete(self, key):
        self.deleted.append(key)

    async def delete_by_prefix(self, prefix):
        self.prefixes.append(prefix)


class FakeHybridCache:
    def __init__(self):
        self.invalidated = []

    async def invalidate_scope(self, tenant_id="default"):
        self.invalidated.append(tenant_id)
        return 0


@pytest.fixture
def fake_cache(monkeypatch):
    cache = FakeHybridCache()
    monkeypatch.setattr("src.cache.get_hybrid_cache", lambda **kw: cache)
    return cache


def _new_user(store, run, *, role="user", active=1):
    from src.storage.repositories import UserRepository

    uid = str(uuid.uuid4())
    email = f"{uid}@it.local"
    run(UserRepository(store).create(uid, "default", email, "it", "x", role=role))
    if not active:
        run(store.execute("UPDATE users SET is_active=0 WHERE id=%s", uid))
    return uid, email


def _seed_kb(store, run, *, owner_id, name="kb"):
    kb_id = str(uuid.uuid4())
    run(store.execute(
        "INSERT INTO knowledge_bases (id, tenant_id, owner_id, name) VALUES (%s,'default',%s,%s)",
        kb_id, owner_id, name))
    return kb_id


def _seed_doc(store, run, *, kb_id, uploader_id=None, status="SUCCESS", tag="doc"):
    """Insert document/version/chunk/job (+ bound upload ticket) and return their ids."""
    doc_id, ver_id, job_id, chunk_id = (str(uuid.uuid4()) for _ in range(4))
    run(store.execute("INSERT INTO documents (id, kb_id, title) VALUES (%s,%s,%s)",
                      doc_id, kb_id, f"{tag}-{doc_id[:6]}"))
    run(store.execute(
        "INSERT INTO document_versions (id, document_id, oss_key, file_size, sha256, status) "
        "VALUES (%s,%s,%s,10,%s,%s)",
        ver_id, doc_id, f"confirmed/{ver_id}.pdf", "a" * 64,
        "INDEXED" if status == "SUCCESS" else "UPLOADED"))
    run(store.execute(
        "INSERT INTO chunks (id, version_id, oss_key) VALUES (%s,%s,%s)",
        chunk_id, ver_id, f"chunks/{ver_id}/0.txt"))
    run(store.execute(
        "INSERT INTO indexing_jobs (id, version_id, stage, status) VALUES (%s,%s,%s,%s)",
        job_id, ver_id, "READY" if status == "SUCCESS" else "PARSING", status))
    if uploader_id is not None:
        run(store.execute(
            "INSERT INTO upload_tickets (id, user_id, kb_id, title, oss_key, file_size, status, "
            "document_id, version_id, job_id, expires_at, confirmed_at) "
            "VALUES (%s,%s,%s,'doc',%s,10,'CONFIRMED',%s,%s,%s,NOW(),NOW())",
            str(uuid.uuid4()), uploader_id, kb_id, f"raw/{ver_id}.pdf", doc_id, ver_id, job_id))
    return {"doc": doc_id, "ver": ver_id, "job": job_id, "chunk": chunk_id}


def test_admin_delete_user_removes_owned_data_everywhere(it_loop_run, fenced_store, fake_cache):
    from apps.api.admin import delete_user
    from src.storage.repositories import ConversationRepository
    from src.storage.repositories_v11 import AuditLogRepository

    run = it_loop_run
    store = fenced_store
    admin_id, _ = _new_user(store, run, role="admin")
    target_id, target_email = _new_user(store, run)
    other_id, _ = _new_user(store, run)

    owned_kb = _seed_kb(store, run, owner_id=target_id, name="owned")
    public_kb = _seed_kb(store, run, owner_id=None, name="public")
    other_kb = _seed_kb(store, run, owner_id=other_id, name="other")
    owned = _seed_doc(store, run, kb_id=owned_kb, uploader_id=target_id, tag="owned")
    public = _seed_doc(store, run, kb_id=public_kb, uploader_id=target_id, tag="public")
    other = _seed_doc(store, run, kb_id=other_kb, uploader_id=other_id, tag="other")

    # Legacy + current conversations
    legacy_conv = str(uuid.uuid4())
    msg_id = str(uuid.uuid4())
    run(store.execute("INSERT INTO conversations (id, user_id) VALUES (%s,%s)", legacy_conv, target_id))
    run(store.execute("INSERT INTO messages (id, conversation_id, role, content) VALUES (%s,%s,'user','hi')",
                      msg_id, legacy_conv))
    conv_repo = ConversationRepository(store)
    run(conv_repo.save_message("conv-current", target_id, "user", "question"))
    run(conv_repo.save_message("conv-current", target_id, "assistant", "answer"))
    run(conv_repo.save_message("conv-other", other_id, "user", "other-question"))

    # quota overrides / user counters / global counter / ledger
    run(store.execute(
        "INSERT INTO user_quota_overrides (user_id, monthly_queries, updated_by) VALUES (%s,3,%s)",
        target_id, admin_id))
    for key, val in ((f"rate:u:{target_id}:202612251200", 1),
                     (f"dq:u:{target_id}:20261225", 2),
                     (f"mq:u:{target_id}:202612", 3),
                     (f"mt:u:{target_id}:202612", 4),
                     (f"mc:u:{target_id}:202612", 5),
                     ("mc:global:202612", 777)):
        run(store.execute("INSERT INTO quota_counters (counter_key, used_value) VALUES (%s,%s)", key, val))
    run(store.execute(
        "INSERT INTO usage_ledger (request_id, user_id, purpose, model, prompt_tokens, completion_tokens, "
        "cost_micros, estimated) VALUES ('r1',%s,'generate','m',10,5,7,0)", target_id))

    # Optional memory tables (runtime-created)
    from src.memory.queue import MemoryWriteQueue
    from src.memory.user_facts import UserFactStore
    run(UserFactStore(store).ensure_schema())
    run(MemoryWriteQueue(store).ensure_schema())
    run(store.execute("INSERT INTO user_facts (user_id, fact_key, fact_value) VALUES (%s,'k','v')", target_id))
    run(store.execute(
        "INSERT INTO memory_write_queue (user_id, question, answer) VALUES (%s,'q','a')", target_id))

    qdrant = FakeQdrant()
    oss = FakeOss()
    result = run(delete_user(target_id, admin={"user_id": admin_id, "role": "admin", "tenant_id": "default"},
                             mysql=store, oss=oss, qdrant=qdrant))

    assert result["status"] == "DELETED" and result["deleted"] is True
    assert result["documents_purged"] == 2
    counts = result["counts"]
    assert counts["user"] == 1 and counts["knowledge_bases"] == 1
    assert counts["documents_remaining"] == 1
    assert counts["upload_tickets"] == 2
    assert counts["conversation_messages"] == 2
    assert counts["conversations"] == 1 and counts["messages"] == 1
    assert counts["quota_overrides"] == 1 and counts["quota_counters"] == 5
    assert counts["user_facts"] == 1 and counts["memory_write_queue"] == 1

    # users row gone, other user & KB intact, public KB kept but uploader's doc soft-deleted
    assert run(store.fetchrow("SELECT id FROM users WHERE id=%s", target_id)) is None
    assert run(store.fetchrow("SELECT id FROM users WHERE id=%s", other_id)) is not None
    assert run(store.fetchrow("SELECT id FROM knowledge_bases WHERE id=%s", owned_kb)) is None
    assert run(store.fetchrow("SELECT id FROM knowledge_bases WHERE id=%s", other_kb)) is not None
    assert run(store.fetchrow("SELECT id FROM knowledge_bases WHERE id=%s", public_kb)) is not None
    pub_doc = run(store.fetchrow("SELECT id, deleted_at FROM documents WHERE id=%s", public["doc"]))
    assert pub_doc is not None and pub_doc["deleted_at"] is not None
    assert run(store.fetchrow("SELECT id FROM documents WHERE id=%s", other["doc"])) is not None
    assert run(store.fetchrow("SELECT COUNT(*) AS c FROM documents WHERE kb_id=%s", owned_kb))["c"] == 0

    for ids in (owned, public):
        assert run(store.fetchrow("SELECT id FROM document_versions WHERE id=%s", ids["ver"])) is None
        assert run(store.fetchrow("SELECT COUNT(*) AS c FROM chunks WHERE version_id=%s", ids["ver"]))["c"] == 0
        assert run(store.fetchrow("SELECT id FROM indexing_jobs WHERE id=%s", ids["job"])) is None
        assert ids["ver"] in qdrant.deleted_versions
        assert f"confirmed/{ids['ver']}.pdf" in oss.deleted
        assert f"parsed/{ids['ver']}/" in oss.prefixes
        assert f"chunks/{ids['ver']}/" in oss.prefixes
    assert other["ver"] not in qdrant.deleted_versions
    assert run(store.fetchrow("SELECT COUNT(*) AS c FROM chunks WHERE version_id=%s", other["ver"]))["c"] == 1

    # user-scoped rows are gone; global cost counter / usage ledger / audit are kept
    assert run(store.fetchrow("SELECT COUNT(*) AS c FROM quota_counters WHERE counter_key LIKE %s",
                               f"%:u:{target_id}:%"))["c"] == 0
    assert run(store.fetchrow("SELECT used_value FROM quota_counters WHERE counter_key='mc:global:202612'"))["used_value"] == 777
    assert run(store.fetchrow("SELECT COUNT(*) AS c FROM usage_ledger WHERE user_id=%s", target_id))["c"] == 1
    assert run(store.fetchrow("SELECT COUNT(*) AS c FROM conversation_messages WHERE user_id=%s", target_id))["c"] == 0
    assert run(store.fetchrow("SELECT COUNT(*) AS c FROM conversation_messages WHERE user_id=%s", other_id))["c"] == 1
    assert run(store.fetchrow("SELECT COUNT(*) AS c FROM user_facts WHERE user_id=%s", target_id))["c"] == 0
    assert run(store.fetchrow("SELECT COUNT(*) AS c FROM memory_write_queue WHERE user_id=%s", target_id))["c"] == 0

    audit = run(AuditLogRepository(store).list_recent(5))
    entry = next(a for a in audit if a["action"] == "user.delete")
    assert entry["actor_user_id"] == admin_id and entry["target_id"] == target_id
    assert entry["details"]["documents_purged"] == 2
    assert "default" in fake_cache.invalidated


def test_admin_delete_user_guards(it_loop_run, fenced_store, fake_cache):
    from apps.api.admin import delete_user

    run = it_loop_run
    store = fenced_store
    admin_id, _ = _new_user(store, run, role="admin")
    inactive_admin, _ = _new_user(store, run, role="admin", active=0)
    target_id, _ = _new_user(store, run)

    # self-deletion is refused
    with pytest.raises(HTTPException) as self_err:
        run(delete_user(admin_id, admin={"user_id": admin_id, "role": "admin"},
                        mysql=store, oss=FakeOss(), qdrant=FakeQdrant()))
    assert self_err.value.status_code == 409
    # the last active admin cannot be deleted by another (inactive) admin
    with pytest.raises(HTTPException) as last_admin:
        run(delete_user(admin_id, admin={"user_id": inactive_admin, "role": "admin"},
                        mysql=store, oss=FakeOss(), qdrant=FakeQdrant()))
    assert last_admin.value.status_code == 409
    assert run(store.fetchrow("SELECT id FROM users WHERE id=%s", admin_id)) is not None
    # unknown user
    with pytest.raises(HTTPException) as missing:
        run(delete_user(str(uuid.uuid4()), admin={"user_id": admin_id, "role": "admin"},
                        mysql=store, oss=FakeOss(), qdrant=FakeQdrant()))
    assert missing.value.status_code == 404
    assert target_id  # unrelated user untouched by the guarded calls


def test_disable_user_cancels_jobs_and_revokes_sessions(it_loop_run, fenced_store, monkeypatch):
    from apps.api.admin import UserUpdate, update_user
    from src.security.auth import create_access_token, get_current_user
    from src.storage.repositories import IndexingJobRepository
    from src.storage.repositories_v11 import AuditLogRepository

    run = it_loop_run
    store = fenced_store
    admin_id, _ = _new_user(store, run, role="admin")
    target_id, _ = _new_user(store, run)
    kb = _seed_kb(store, run, owner_id=target_id)
    seeded = _seed_doc(store, run, kb_id=kb, uploader_id=target_id, status="PENDING")

    token = create_access_token(target_id, 0)
    import src.core.lifespan as life
    monkeypatch.setattr(life, "get_mysql", lambda: store)
    assert run(get_current_user(token=token))["user_id"] == target_id

    result = run(update_user(target_id, UserUpdate(is_active=False),
                             admin={"user_id": admin_id, "role": "admin"}, mysql=store))
    assert result["is_active"] is False and result["changed"] == ["is_active"]
    assert result["jobs_cancelled"] == 1 and result["versions_cancelled"] == 1

    job = run(IndexingJobRepository(store).get(seeded["job"]))
    assert job["status"] == "CANCELLED" and job["worker_id"] is None
    assert "账号已停用" in (job.get("error_msg") or "")
    ver = run(store.fetchrow("SELECT status FROM document_versions WHERE id=%s", seeded["ver"]))
    assert ver["status"] == "CANCELLED"

    with pytest.raises(HTTPException) as revoked:
        run(get_current_user(token=token))
    assert revoked.value.status_code == 401

    audit = run(AuditLogRepository(store).list_recent(5))
    assert audit[0]["action"] == "user.update"
    assert audit[0]["details"]["jobs_cancelled"] == 1


def test_worker_aborts_when_owner_disabled_before_or_at_publish(it_loop_run, fenced_store):
    from apps.worker.runner import IngestionWorker
    from src.core.config import get_settings
    from src.storage.repositories import IndexingJobRepository

    run = it_loop_run
    store = fenced_store

    def claimed_job(owner_id, kb_id):
        seeded = _seed_doc(store, run, kb_id=kb_id, uploader_id=owner_id, status="PENDING")
        repo = IndexingJobRepository(store)
        job = run(repo.claim_next(f"worker-{uuid.uuid4().hex[:8]}", 300))
        assert job is not None and job["id"] == seeded["job"]
        return seeded, job

    user_id, _ = _new_user(store, run)
    owned_kb = _seed_kb(store, run, owner_id=user_id)

    worker = IngestionWorker(settings=get_settings(), mysql=store, qdrant=FakeQdrant(), oss=FakeOss())
    worker.worker_id = "worker-offboard-" + uuid.uuid4().hex[:8]

    # In-flight: job already RUNNING with this worker's lease, then owner is disabled.
    seeded_a, job_a = claimed_job(user_id, owned_kb)
    worker_id = job_a["worker_id"]
    worker.worker_id = worker_id
    run(store.execute("UPDATE users SET is_active=0 WHERE id=%s", user_id))
    outcome = run(worker.process_job(job_a))
    assert outcome in ("LEASE_LOST", "CANCELLED"), outcome
    row = run(store.fetchrow("SELECT status FROM indexing_jobs WHERE id=%s", seeded_a["job"]))
    assert row["status"] != "SUCCESS"
    ver_a = run(store.fetchrow("SELECT status FROM document_versions WHERE id=%s", seeded_a["ver"]))
    assert ver_a["status"] != "INDEXED"
    doc_a = run(store.fetchrow("SELECT active_version_id FROM documents WHERE id=%s", seeded_a["doc"]))
    assert doc_a["active_version_id"] is None

    # Publish window: still RUNNING + leased, owner disabled right before the publish transaction.
    seeded_b, job_b = claimed_job(user_id, owned_kb)
    worker.worker_id = job_b["worker_id"]
    outcome = run(worker._publish_success(seeded_b["job"], seeded_b["ver"], seeded_b["doc"]))
    assert outcome == "OWNER_DISABLED"
    row = run(store.fetchrow("SELECT status, worker_id FROM indexing_jobs WHERE id=%s", seeded_b["job"]))
    assert row["status"] == "RUNNING" and row["worker_id"] == job_b["worker_id"]
    ver_b = run(store.fetchrow("SELECT status FROM document_versions WHERE id=%s", seeded_b["ver"]))
    assert ver_b["status"] != "INDEXED"
    # The worker still owns a valid lease, so it can cleanly cancel + clean its partial writes.
    cleanup = run(worker._cancel_job(seeded_b["job"], seeded_b["ver"], "账号已停用, 任务取消"))
    assert cleanup == "CANCELLED"
    row = run(store.fetchrow("SELECT status FROM indexing_jobs WHERE id=%s", seeded_b["job"]))
    assert row["status"] == "CANCELLED"
    assert seeded_b["ver"] in worker._qdrant.deleted_versions

    # Public KB (owner_id NULL): the uploader's disabled account also blocks publish.
    public_kb = _seed_kb(store, run, owner_id=None, name="public")
    seeded_c, job_c = claimed_job(user_id, public_kb)
    worker.worker_id = job_c["worker_id"]
    outcome = run(worker._publish_success(seeded_c["job"], seeded_c["ver"], seeded_c["doc"]))
    assert outcome == "OWNER_DISABLED"
    assert run(store.fetchrow(
        "SELECT active_version_id FROM documents WHERE id=%s", seeded_c["doc"]))["active_version_id"] is None
