"""WP-04 offboarding helper: optional long-term memory cleanup (offline)."""

import pytest


@pytest.mark.asyncio
async def test_long_term_memory_cleanup_filters_by_user():
    from src.security.account_offboarding import _delete_long_term_memories

    calls = []

    class Client:
        def collection_exists(self, name):
            calls.append(("exists", name))
            return True

        def delete(self, collection_name=None, points_selector=None, **kw):
            calls.append(("delete", collection_name, points_selector))

    class Qdrant:
        client = Client()

    await _delete_long_term_memories(Qdrant(), "user-123")
    assert calls[0] == ("exists", "agent_memory")
    kind, collection, selector = calls[1]
    assert kind == "delete" and collection == "agent_memory"
    cond = selector.must[0]
    assert cond.key == "user_id" and cond.match.value == "user-123"


@pytest.mark.asyncio
async def test_long_term_memory_cleanup_skipped_when_collection_absent():
    from src.security.account_offboarding import _delete_long_term_memories

    calls = []

    class Client:
        def collection_exists(self, name):
            calls.append(("exists", name))
            return False

        def delete(self, **kw):
            raise AssertionError("must not delete from a missing collection")

    class Qdrant:
        client = Client()

    await _delete_long_term_memories(Qdrant(), "user-123")
    assert calls == [("exists", "agent_memory")]
