"""WP-05: 会话历史引用恢复 — metadata持久化(迁移003/save/get) + API返回 + 归属过滤不放松.

基线缺陷: conversation_messages只存role/content, done事件已有的source/grounded/citations
刷新后全丢(历史没有引用卡片/来源徽章); 前端sources恒[]."""

import json
from contextlib import asynccontextmanager

import pytest

from src.storage.repositories import ConversationRepository


class FakeConvMySQL:
    """记录INSERT参数; fetch返回罐头消息行(含metadata列)."""

    def __init__(self, rows=None):
        self.inserts: list[tuple] = []
        self._rows = rows or []

    async def execute(self, sql, *args):
        if sql.startswith("INSERT INTO conversation_messages"):
            self.inserts.append(args)
        return 1

    async def fetch(self, sql, *args):
        return self._rows

    async def fetchrow(self, sql, *args):
        return None


class ScriptedReplaceMySQL(FakeConvMySQL):
    """模拟MySQL的rowcount语义: UPDATE命中旧行但值未变化时rowcount=0.

    has_assistant控制末条assistant是否存在; dedicated_conn返回自身以记录事务边界.
    """

    def __init__(self, has_assistant: bool):
        super().__init__()
        self.last_assistant_id = 9001 if has_assistant else None
        self.update_args = None
        self.events: list[str] = []

    @asynccontextmanager
    async def dedicated_conn(self):
        yield self

    async def begin(self):
        self.events.append("begin")

    async def commit(self):
        self.events.append("commit")

    async def rollback(self):
        self.events.append("rollback")

    async def fetchrow(self, sql, *args):
        if "FROM conversation_messages" in sql and "FOR UPDATE" in sql:
            return {"id": self.last_assistant_id} if self.last_assistant_id is not None else None
        return await super().fetchrow(sql, *args)

    async def execute(self, sql, *args):
        if sql.startswith("UPDATE conversation_messages SET content"):
            self.update_args = args
            self.events.append("update")
            return 0  # MySQL默认FOUND_ROWS关闭: 相同content+metadata的UPDATE rowcount=0
        return await super().execute(sql, *args)


@pytest.mark.asyncio
async def test_save_message_persists_metadata_json():
    m = FakeConvMySQL()
    meta = {"source": "kb_grounded", "grounded": True, "retry_count": 1,
            "citations": [{"chunk_id": "c1", "document_id": "d1", "page": 1, "preview": "p", "score": 0.9}]}
    await ConversationRepository(m).save_message("conv1", "user_a", "assistant", "回答", metadata=meta)
    assert len(m.inserts) == 1
    sql_args = m.inserts[0]
    assert sql_args[2] == "assistant" and sql_args[3] == "回答"
    saved = json.loads(sql_args[4])
    assert saved["source"] == "kb_grounded" and saved["citations"][0]["document_id"] == "d1"


@pytest.mark.asyncio
async def test_save_message_without_metadata_is_null():
    m = FakeConvMySQL()
    await ConversationRepository(m).save_message("conv1", "user_a", "user", "问题")
    assert m.inserts[0][4] is None, "user消息/无元数据时metadata必须为NULL(不写'null'字符串)"


@pytest.mark.asyncio
async def test_get_messages_returns_parsed_metadata_and_survives_bad_json():
    rows = [{"role": "assistant", "content": "答", "created_at": "2026-01-01",
             "metadata": json.dumps({"source": "kb_grounded", "grounded": True, "citations": []})},
            {"role": "assistant", "content": "坏数据", "created_at": "2026-01-02", "metadata": "{not-json"},
            {"role": "user", "content": "问", "created_at": "2026-01-03", "metadata": None}]
    msgs = await ConversationRepository(FakeConvMySQL(rows)).get_messages("conv1", "user_a")
    assert msgs[0].metadata["source"] == "kb_grounded"
    assert msgs[1].metadata is None, "坏JSON不影响正文返回"
    assert msgs[2].metadata is None


@pytest.mark.asyncio
async def test_messages_api_returns_metadata():
    from apps.api.conversations import list_messages

    # get_messages按TEXT列解析(metadata为JSON字符串, 同MySQL真实返回形态)
    rows = [{"role": "assistant", "content": "答", "created_at": "2026-01-01",
             "metadata": json.dumps({"source": "kb_grounded", "grounded": True, "citations": []})}]
    m = FakeConvMySQL(rows)
    out = await list_messages("conv1", {"user_id": "user_a"}, m)
    assert out[0]["metadata"]["source"] == "kb_grounded"


@pytest.mark.asyncio
async def test_migration_003_adds_metadata_column():
    from src.storage.migrations import _m003_message_metadata

    class FakeMigMySQL:
        def __init__(self, cols):
            self._cols = cols
            self.executes = []

        async def fetch(self, sql, *args):
            return [{"Field": c} for c in self._cols]

        async def execute(self, sql, *args):
            self.executes.append(sql)
            return 1

    m = FakeMigMySQL({"id", "conversation_id", "user_id", "role", "content", "created_at"})
    await _m003_message_metadata(m)
    assert any("ADD COLUMN metadata" in s for s in m.executes)
    # 幂等: 已有列不再ALTER(FIX-02后迁移会先兜底CREATE TABLE IF NOT EXISTS, 但不重复ALTER/不重建已有表)
    m2 = FakeMigMySQL({"id", "metadata"})
    await _m003_message_metadata(m2)
    assert not any("ADD COLUMN metadata" in s for s in m2.executes), "已有metadata列不得重复ALTER"
    assert all("CREATE TABLE" in s for s in m2.executes), "仅允许幂等的兜底建表语句"


@pytest.mark.asyncio
async def test_persist_writes_metadata_for_assistant_answer():
    """query._persist: user消息无metadata, assistant消息带done同源元数据."""
    from apps.api.query import _persist

    m = FakeConvMySQL()
    await _persist(m, "conv1", "user_a", "问题", "回答",
                   metadata={"source": "kb_grounded", "grounded": True, "retry_count": 0, "citations": []})
    assert m.inserts[0][2] == "user" and m.inserts[0][4] is None
    assert m.inserts[1][2] == "assistant" and json.loads(m.inserts[1][4])["source"] == "kb_grounded"


# ---------- FIX-07: regenerate持久化语义(不重复存user, 替换末条assistant, mode入metadata) ----------


@pytest.mark.asyncio
async def test_persist_records_mode_for_user_and_assistant():
    """FIX-07: user/assistant的metadata都记mode — 历史恢复原模式(旧实现重试一律回退kb)."""
    from apps.api.query import _persist

    m = FakeConvMySQL()
    await _persist(m, "conv1", "user_a", "问题", "回答",
                   metadata={"source": "kb_grounded"}, mode="agent")
    assert m.inserts[0][2] == "user" and "agent" in (m.inserts[0][4] or "")
    assert m.inserts[1][2] == "assistant" and "agent" in (m.inserts[1][4] or "")


@pytest.mark.asyncio
async def test_persist_regenerate_skips_user_and_replaces_last_assistant():
    """1.0.1: 相同回答重新生成时UPDATE rowcount=0, 仍应识别为已替换而不追加assistant."""
    from apps.api.query import _persist

    m = ScriptedReplaceMySQL(has_assistant=True)
    await _persist(m, "conv1", "user_a", "问题", "新回答", metadata={"source": "kb_grounded"},
                   mode="agent", save_user=False, replace_last_assistant=True)
    assert not any(i[2] == "user" for i in m.inserts), "重试后不得再存一条user(刷新出现重复历史)"
    assert m.inserts == [], "找到了末条assistant时, 即使UPDATE rowcount=0也不得再追加assistant行"
    assert m.update_args is not None and m.update_args[2] == 9001, "必须按显式读取的最后一条消息id更新"
    assert "agent" in (m.update_args[1] or "")
    assert m.events == ["begin", "update", "commit"], "读取与更新必须在同一事务内完成"


@pytest.mark.asyncio
async def test_persist_regenerate_falls_back_to_insert_when_no_assistant_row():
    """上次停止在done前未落库(无assistant行) → 替换0行 → 回退插入assistant(历史不丢这轮回答)."""
    from apps.api.query import _persist

    m = ScriptedReplaceMySQL(has_assistant=False)
    await _persist(m, "conv1", "user_a", "问题", "回答", mode="kb",
                   save_user=False, replace_last_assistant=True)
    assert m.update_args is None, "无assistant行时不得按空id执行UPDATE"
    assert [i[2] for i in m.inserts] == ["assistant"], "0行替换必须回退为插入assistant"
    assert m.events == ["begin", "rollback"], "无assistant行时只回滚只读事务"
