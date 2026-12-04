# ponytail: 记忆管理端点隔离与facts的回归单测
# 背景: 原 /memory/list 默认查"default"且可传任意user_id、update/delete不校验归属(IDOR)、
# consolidate可对任意用户/全量触发 — 全部收紧为"仅本人"; facts(user_facts表)原无任何API。

import pytest

from fastapi import HTTPException


class FakeFactStore:
    """记录调用的fact_store桩(upsert/get_all_detail/delete)."""

    def __init__(self):
        self.upserts: list[tuple] = []
        self.deletes: list[tuple] = []

    async def upsert(self, user_id, key, value, confidence=1.0):
        self.upserts.append((user_id, key, value))

    async def get_all_detail(self, user_id):
        return [{"fact_key": "preferred_language", "fact_value": "Python",
                 "confidence": 1.0, "updated_at": "2026-12-04"}]

    async def delete(self, user_id, key):
        self.deletes.append((user_id, key))


class FakeLongTermStore:
    """模拟Qdrant store: 预置记忆归属, get按归属返回."""

    def __init__(self, items: dict[str, dict]):
        self._items = items  # memory_id -> {user_id, ...}
        self.deleted: list[str] = []
        self.updates: list[tuple] = []

    async def get(self, memory_id):
        it = self._items.get(memory_id)
        return dict(it) if it else None

    async def update(self, memory_id, content=None, importance=None, **kw):
        self.updates.append((memory_id, content, importance))
        return True

    async def delete_one(self, memory_id):
        self.deleted.append(memory_id)

    async def list_all(self, user_id, memory_type=None, limit=200):
        return [it for it in self._items.values() if it.get("user_id") == user_id]


@pytest.mark.asyncio
async def test_memory_update_rejects_foreign_memory():
    """update非本人记忆 → error forbidden(IDOR修复)."""
    from apps.api.monitor import update_memory, MemoryUpdateRequest

    store = FakeLongTermStore({"m1": {"id": "m1", "user_id": "user_a"}})
    r = await update_memory(MemoryUpdateRequest(memory_id="m1", content="x"),
                            user={"user_id": "user_b"}, long_term_store=store)
    assert r == {"status": "error", "reason": "forbidden"}
    assert store.updates == [], "非本人记忆不得触发update"


@pytest.mark.asyncio
async def test_memory_update_allows_owner():
    from apps.api.monitor import update_memory, MemoryUpdateRequest

    store = FakeLongTermStore({"m1": {"id": "m1", "user_id": "user_a"}})
    r = await update_memory(MemoryUpdateRequest(memory_id="m1", content="x"),
                            user={"user_id": "user_a"}, long_term_store=store)
    assert r["status"] == "ok"
    assert store.updates == [("m1", "x", None)]


@pytest.mark.asyncio
async def test_memory_update_requires_at_least_one_field():
    """content与importance都不传 → error(至少一个)."""
    from apps.api.monitor import update_memory, MemoryUpdateRequest

    store = FakeLongTermStore({"m1": {"id": "m1", "user_id": "user_a"}})
    r = await update_memory(MemoryUpdateRequest(memory_id="m1"),
                            user={"user_id": "user_a"}, long_term_store=store)
    assert r["status"] == "error"


@pytest.mark.asyncio
async def test_memory_delete_rejects_foreign_memory():
    from apps.api.monitor import delete_memory

    store = FakeLongTermStore({"m1": {"id": "m1", "user_id": "user_a"}})
    r = await delete_memory("m1", user={"user_id": "user_b"}, long_term_store=store)
    assert r == {"status": "error", "reason": "forbidden"}
    assert store.deleted == []


@pytest.mark.asyncio
async def test_memory_delete_owner_ok():
    from apps.api.monitor import delete_memory

    store = FakeLongTermStore({"m1": {"id": "m1", "user_id": "user_a"}})
    r = await delete_memory("m1", user={"user_id": "user_a"}, long_term_store=store)
    assert r["status"] == "ok" and store.deleted == ["m1"]


@pytest.mark.asyncio
async def test_memory_list_forces_current_user():
    """list强制当前用户(原user_id参数默认'default'且可传任意值)."""
    import inspect
    from apps.api.monitor import list_memory

    sig = inspect.signature(list_memory)
    assert "user_id" not in sig.parameters, "list端点不得再暴露user_id参数(越权查看他人记忆)"


@pytest.mark.asyncio
async def test_consolidate_forces_current_user():
    import inspect
    from apps.api.monitor import consolidate_memory

    sig = inspect.signature(consolidate_memory)
    assert "user_id" not in sig.parameters, "consolidate不得再暴露user_id参数(可对他人触发LLM整合)"


@pytest.mark.asyncio
async def test_facts_scoped_to_current_user():
    """facts端点全部以当前user_id操作(非入参)."""
    from apps.api.monitor import list_facts, upsert_fact, delete_fact, FactUpsertRequest

    store = FakeFactStore()
    lst = await list_facts(user={"user_id": "u1"}, fact_store=store)
    assert lst["user_id"] == "u1" and lst["count"] == 1

    up = await upsert_fact(FactUpsertRequest(key="语言", value="Python"),
                           user={"user_id": "u1"}, fact_store=store)
    assert up["status"] == "ok"
    assert store.upserts == [("u1", "语言", "Python")], "upsert必须用当前user_id"

    dl = await delete_fact("preferred_language", user={"user_id": "u1"}, fact_store=store)
    assert dl["status"] == "ok"
    assert store.deletes == [("u1", "preferred_language")]
