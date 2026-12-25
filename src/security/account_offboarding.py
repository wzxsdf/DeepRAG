"""WP-04 account offboarding: admin deletion of a user and their owned data.

Used by ``DELETE /api/v1/admin/users/{user_id}`` and by the disable path
(``cancel_user_jobs``).  Data removed:

* private knowledge bases owned by the user: documents, versions, chunks,
  indexing jobs, their Qdrant points and object-store objects;
* documents the user uploaded into shared/public knowledge bases (resolved
  through ``upload_tickets`` so shared KBs stay intact);
* upload tickets, conversations/messages, quota overrides and user-scoped
  quota counters, user facts, memory write queue and optional long-term
  memory vectors, then finally the ``users`` row.

Deliberately retained: ``audit_logs`` (append-only admin evidence) and
``usage_ledger`` (cost accounting; no question/document text or credentials).
Redis query caches are invalidated by bumping the tenant cache epoch.
"""

from __future__ import annotations

import asyncio
from typing import Any

# Qdrant collection used by src.memory.long_term.LongTermMemoryStore by default.
_LONG_TERM_MEMORY_COLLECTION = "agent_memory"


async def _table_exists(mysql: Any, name: str) -> bool:
    row = await mysql.fetchrow(
        "SELECT COUNT(*) AS c FROM information_schema.tables "
        "WHERE table_schema=DATABASE() AND table_name=%s", name)
    return bool(row and int(row.get("c") or 0))


async def _delete_long_term_memories(qdrant: Any, user_id: str) -> None:
    """Remove this user's optional ``agent_memory`` points (long-term memory)."""
    client = getattr(qdrant, "client", None)
    if client is None or not hasattr(client, "collection_exists"):
        return
    from qdrant_client.models import FieldCondition, Filter, MatchValue

    exists = await asyncio.to_thread(client.collection_exists, _LONG_TERM_MEMORY_COLLECTION)
    if not exists:
        return
    await asyncio.to_thread(
        client.delete, collection_name=_LONG_TERM_MEMORY_COLLECTION,
        points_selector=Filter(must=[
            FieldCondition(key="user_id", match=MatchValue(value=user_id))]))


async def cancel_user_jobs(mysql: Any, user_id: str,
                           reason: str = "账号已停用, 任务取消") -> dict:
    """Cancel PENDING/RUNNING indexing jobs owned by or uploaded by this user.

    RUNNING jobs are marked CANCELLED without touching leases: the worker's next
    heartbeat (or publish transaction) sees a non-RUNNING row and aborts, so it
    can no longer publish results.  Existing INDEXED versions are left alone.
    """
    rows = await mysql.fetch(
        "SELECT j.id, j.version_id FROM indexing_jobs j "
        "JOIN document_versions v ON v.id=j.version_id "
        "JOIN documents d ON d.id=v.document_id "
        "LEFT JOIN knowledge_bases k ON k.id=d.kb_id "
        "WHERE j.status IN ('PENDING','RUNNING') AND ("
        "  k.owner_id=%s OR EXISTS (SELECT 1 FROM upload_tickets t "
        "    WHERE t.version_id=v.id AND t.user_id=%s))", user_id, user_id)
    job_ids = [r["id"] for r in rows]
    if not job_ids:
        return {"jobs_cancelled": 0, "versions_cancelled": 0}
    version_ids = sorted({r["version_id"] for r in rows})
    jph = ",".join(["%s"] * len(job_ids))
    vph = ",".join(["%s"] * len(version_ids))
    await mysql.execute_transaction([
        (f"UPDATE indexing_jobs SET status='CANCELLED', stage='CANCELLED', error_msg=%s, "
         f"worker_id=NULL, lease_expires_at=NULL, next_run_at=NULL WHERE id IN ({jph})",
         (reason[:2000], *job_ids)),
        (f"UPDATE document_versions SET status='CANCELLED' WHERE id IN ({vph}) AND status <> 'INDEXED'",
         tuple(version_ids)),
    ])
    return {"jobs_cancelled": len(job_ids), "versions_cancelled": len(version_ids)}


async def delete_user_account(mysql: Any, oss: Any, qdrant: Any, *, user_id: str,
                              tenant_id: str = "default") -> dict:
    """Delete a user's owned data. Caller must have validated existence/admin guards.

    Returns counts; ``deleted`` is False when the users row was already removed
    by a concurrent caller.  Safe to retry after a mid-way failure: Qdrant and
    object-store deletions are idempotent and MySQL purges use IF/row lookups.
    """
    from apps.api.documents import purge_document
    from src.storage.repositories import CacheEpochRepository

    # Revoke every existing session first so the account cannot start new work
    # while its data is being walked.  (A failed run leaves the user disabled.)
    await mysql.execute(
        "UPDATE users SET is_active=0, token_version=token_version+1, "
        "mcp_token_hash=NULL, mcp_token_expires_at=NULL WHERE id=%s", user_id)

    kb_rows = await mysql.fetch(
        "SELECT id, tenant_id FROM knowledge_bases WHERE owner_id=%s", user_id)
    owned_kb_ids = [r["id"] for r in kb_rows]
    tenants = {tenant_id or "default"}
    tenants |= {r["tenant_id"] for r in kb_rows if r.get("tenant_id")}

    doc_ids: set[str] = set()
    if owned_kb_ids:
        ph = ",".join(["%s"] * len(owned_kb_ids))
        rows = await mysql.fetch(f"SELECT id FROM documents WHERE kb_id IN ({ph})", *owned_kb_ids)
        doc_ids |= {r["id"] for r in rows}
    rows = await mysql.fetch(
        "SELECT DISTINCT document_id FROM upload_tickets "
        "WHERE user_id=%s AND document_id IS NOT NULL", user_id)
    doc_ids |= {r["document_id"] for r in rows if r.get("document_id")}

    for doc_id in sorted(doc_ids):
        await purge_document(doc_id, user_id, mysql, oss, qdrant, tenant_id)

    # Explicitly bump the DB-authoritative cache epoch even for users with no docs.
    for tid in sorted(tenants):
        await CacheEpochRepository(mysql).bump(tid)

    await _delete_long_term_memories(qdrant, user_id)

    statements: list[tuple[str, str, tuple]] = []
    if owned_kb_ids:
        ph = ",".join(["%s"] * len(owned_kb_ids))
        statements.append(("documents_remaining", f"DELETE FROM documents WHERE kb_id IN ({ph})",
                           tuple(owned_kb_ids)))
        statements.append(("knowledge_bases", "DELETE FROM knowledge_bases WHERE owner_id=%s",
                           (user_id,)))
    statements += [
        ("messages", "DELETE m FROM messages m JOIN conversations c "
                     "ON c.id=m.conversation_id WHERE c.user_id=%s", (user_id,)),
        ("conversations", "DELETE FROM conversations WHERE user_id=%s", (user_id,)),
        ("conversation_messages", "DELETE FROM conversation_messages WHERE user_id=%s", (user_id,)),
        ("upload_tickets", "DELETE FROM upload_tickets WHERE user_id=%s", (user_id,)),
        ("quota_overrides", "DELETE FROM user_quota_overrides WHERE user_id=%s", (user_id,)),
        ("quota_counters", "DELETE FROM quota_counters WHERE counter_key LIKE %s",
         (f"%:u:{user_id}:%",)),
    ]
    for table in ("user_facts", "memory_write_queue"):
        if await _table_exists(mysql, table):
            statements.append((table, f"DELETE FROM {table} WHERE user_id=%s", (user_id,)))
    statements.append(("user", "DELETE FROM users WHERE id=%s", (user_id,)))

    results = await mysql.execute_transaction([(sql, args) for _, sql, args in statements])
    counts = {label: int(count) for (label, _, _), count in zip(statements, results)}
    counts["knowledge_bases"] = counts.get("knowledge_bases", 0)
    counts["documents_remaining"] = counts.get("documents_remaining", 0)
    return {
        "user_id": user_id,
        "deleted": counts.get("user", 0) == 1,
        "documents_purged": len(doc_ids),
        "counts": counts,
    }
