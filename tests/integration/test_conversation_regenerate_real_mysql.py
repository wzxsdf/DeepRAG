"""1.0.1 回归: 相同回答重新生成 — 真实MySQL rowcount=0不得被误判为未替换.

旧实现依赖 UPDATE rowcount: content+metadata完全相同时MySQL默认返回0, _persist会回落为
INSERT assistant, 刷新后出现重复消息. 修复后显式锁定末条assistant id并按id更新.
"""

import os
import uuid

import pytest

pytestmark = pytest.mark.skipif(
    os.getenv("DEEPRAG_IT") != "1",
    reason="需要真实MySQL(DEEPRAG_IT=1; 见 tests/integration/conftest.py)")


def test_regenerate_identical_answer_keeps_one_assistant_real_mysql(it_loop_run, fenced_store):
    from apps.api.query import _persist
    from src.storage.repositories import ConversationRepository

    conv_id = f"it-regenerate-{uuid.uuid4().hex}"
    user_id = "it-regenerate-user"
    answer = "完全相同的重新生成回答"
    metadata = {
        "source": "kb_grounded",
        "grounded": True,
        "retry_count": 0,
        "citations": [
            {"chunk_id": "c1", "document_id": "d1", "page": 1, "preview": "证据", "score": 0.9}
        ],
    }

    # 第一轮: 存user+assistant. 重新生成复用同一个question/answer/metadata/mode.
    it_loop_run(_persist(fenced_store, conv_id, user_id, "问题", answer,
                         metadata=metadata, mode="kb"))
    it_loop_run(_persist(fenced_store, conv_id, user_id, "问题", answer,
                         metadata=metadata, mode="kb",
                         save_user=False, replace_last_assistant=True))

    messages = it_loop_run(ConversationRepository(fenced_store).get_messages(conv_id, user_id))
    assert [m.role for m in messages] == ["user", "assistant"], "相同答案重新生成不得追加重复assistant"
    assert messages[1].content == answer
    assert messages[1].metadata == {**metadata, "mode": "kb"}
