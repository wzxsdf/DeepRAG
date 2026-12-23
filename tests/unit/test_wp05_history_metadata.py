"""WP-05: 会话历史引用恢复 — metadata持久化(迁移003/save/get) + API返回 + 归属过滤不放松.

基线缺陷: conversation_messages只存role/content, done事件已有的source/grounded/citations
刷新后全丢(历史没有引用卡片/来源徽章); 前端sources恒[]."""

import json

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
    # 幂等: 已有列不再ALTER
    m2 = FakeMigMySQL({"id", "metadata"})
    await _m003_message_metadata(m2)
    assert m2.executes == []


@pytest.mark.asyncio
async def test_persist_writes_metadata_for_assistant_answer():
    """query._persist: user消息无metadata, assistant消息带done同源元数据."""
    from apps.api.query import _persist

    m = FakeConvMySQL()
    await _persist(m, "conv1", "user_a", "问题", "回答",
                   metadata={"source": "kb_grounded", "grounded": True, "retry_count": 0, "citations": []})
    assert m.inserts[0][2] == "user" and m.inserts[0][4] is None
    assert m.inserts[1][2] == "assistant" and json.loads(m.inserts[1][4])["source"] == "kb_grounded"
