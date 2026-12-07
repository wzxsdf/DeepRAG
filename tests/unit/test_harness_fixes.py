# harness 修复回归(20261208) — 全部离线(假对象/monkeypatch模块缝), 不依赖外部服务:
# ① _stream_answer 缺参 bug: plan_agent 跨模块调用只传 messages → TypeError 被 except 吞掉,
#   plan 模式综合从未流式(每次静默走非流式兜底); 修复后 llm=None 解析默认单例。
# ② 证据注入总预算: 长文档场景(单块数千字)prompt 膨胀; 超预算证据降为占位符但 [n] 编号保留。
# ③ plan 步骤并行(planner 产出的步骤相互独立, 串行=求和, 并行=最慢一步)。
# ④ kb 片段截断口径 150→600(kb_search 工具与 plan_agent kb 步骤共用 SNIPPET_MAX_CHARS)。

import asyncio

from src.storage.protocol import RetrievedDocument


def _run(coro):
    return asyncio.run(coro)


def _doc(i, content_len=600, parent_len=0):
    return RetrievedDocument(
        chunk_id=f"c{i}", document_id="d1", version_id="v1", parent_id=f"p{i}",
        content="证" * content_len,
        locator={"page": 1}, score=1.0 - i * 0.01, retrieval_source="rerank",
        parent_content=("父" * parent_len) if parent_len else "",
    )


# ---------- ① _stream_answer 缺省 llm ----------

def test_stream_answer_without_llm_uses_default_client(monkeypatch):
    """缺省 llm 走默认单例(修复前: TypeError→静默非流式兜底); 流式成功时不落 chat 兜底。"""
    from src.agents.graph import _stream_answer

    async def fake_chat_stream(messages):
        for t in ["综合", "答案"]:
            yield t

    async def must_not_chat(messages, temperature=0.0):
        raise AssertionError("流式路径应成功, 不应落到非流式兜底")

    monkeypatch.setattr("src.core.llm.chat_stream", fake_chat_stream)
    monkeypatch.setattr("src.core.llm.chat", must_not_chat)
    assert _run(_stream_answer([{"role": "user", "content": "q"}])) == "综合答案"


def test_stream_answer_failure_still_falls_back(monkeypatch):
    """流式抛错 → 兜底非流式(原降级语义保持)。"""
    from src.agents.graph import _stream_answer

    async def bad_stream(messages):
        raise RuntimeError("stream down")
        yield  # pragma: no cover (使函数成为异步生成器)

    async def fake_chat(messages, temperature=0.0):
        return "兜底回答"

    monkeypatch.setattr("src.core.llm.chat_stream", bad_stream)
    monkeypatch.setattr("src.core.llm.chat", fake_chat)
    assert _run(_stream_answer([{"role": "user", "content": "q"}])) == "兜底回答"


# ---------- ② plan_agent 综合: 流式 + 步骤并行 + 顺序保持 ----------

def test_plan_agent_synthesis_streams_and_steps_run_parallel(monkeypatch):
    """修复后 plan 综合走流式(不再 TypeError→非流式兜底); 独立 kb 步骤并行执行且结果按计划顺序回填。"""
    import src.agents.plan_agent as pa

    events = []

    class FakeRetriever:
        async def retrieve(self, query, filters, top_k):
            events.append(f"in-{query}")
            await asyncio.sleep(0.01)  # 让出事件循环, 并行时另一步应已进入
            events.append(f"out-{query}")
            return [_doc(0, content_len=20)]

    async def fake_rerank(query, docs, top_n=5):
        return docs[:top_n]

    async def fake_chat_json(messages, temperature=0.0, schema=None, purpose="fast"):
        return {"steps": [{"type": "kb", "query": "a"}, {"type": "kb", "query": "b"}]}

    async def fake_chat_stream(messages):
        for t in ["综合", "回答"]:
            yield t

    async def must_not_chat(messages, temperature=0.0):
        raise AssertionError("综合不应落到非流式兜底(plan_agent的chat兜底)")

    monkeypatch.setattr("src.retrieval.reranker.rerank", fake_rerank)
    monkeypatch.setattr("src.agents.llm.chat_json", fake_chat_json)
    monkeypatch.setattr("src.core.llm.chat_stream", fake_chat_stream)
    monkeypatch.setattr("src.agents.llm.chat", must_not_chat)

    res = _run(pa.run_plan_agent(FakeRetriever(), "问题", tenant_id="t", kb_ids=["kb1"]))
    assert res["source"] == "planned"
    assert res["generation"] == "综合回答"
    # 并行证据: 两步的 in 都发生在任一 out 之前(串行时 in-a → out-a → in-b → out-b)
    assert events.index("in-a") < events.index("out-a")
    assert events.index("in-b") < events.index("out-a")


def test_plan_agent_kb_snippets_use_shared_truncation(monkeypatch):
    """plan 的 kb 步骤截断口径与 kb_search 工具对齐(600字符+省略号), 不再是裸 150。"""
    import src.agents.plan_agent as pa
    from src.tools.kb_search import SNIPPET_MAX_CHARS

    seen_results = []

    class FakeRetriever:
        async def retrieve(self, query, filters, top_k):
            return [_doc(0, content_len=2000)]

    async def fake_rerank(query, docs, top_n=5):
        return docs[:top_n]

    async def fake_chat_json(messages, temperature=0.0, schema=None, purpose="fast"):
        return {"steps": [{"type": "kb", "query": "a"}]}

    async def fake_chat_stream(messages):
        # 综合阶段把各步结果喂给了 prompt — 从消息里捕获片段形态
        seen_results.append(messages[0]["content"])
        yield "综合"

    monkeypatch.setattr("src.retrieval.reranker.rerank", fake_rerank)
    monkeypatch.setattr("src.agents.llm.chat_json", fake_chat_json)
    monkeypatch.setattr("src.core.llm.chat_stream", fake_chat_stream)
    prompt = _run(pa.run_plan_agent(FakeRetriever(), "问题"))["generation"]
    assert prompt == "综合"
    evidence = seen_results[0]
    assert "证" * SNIPPET_MAX_CHARS in evidence      # 截断到共享常量
    assert evidence.count("…") >= 1                  # 截断有省略号标注
    assert "证" * 2000 not in evidence               # 全文未泄漏进 prompt


# ---------- ② 证据注入总预算 ----------

def test_format_evidence_total_budget_keeps_numbering():
    """超总预算: 后面的证据降为占位符但 [n] 编号全保留(verifier 的 citations_valid 仍可校验)。"""
    from src.agents.graph import EVIDENCE_TOTAL_MAX_CHARS, _format_evidence

    docs = [_doc(i, content_len=600, parent_len=1500) for i in range(40)]
    text = _format_evidence(docs)
    assert all(f"[{i+1}]" in text for i in range(40)), "编号必须与 documents 一一对应"
    assert len(text) < EVIDENCE_TOTAL_MAX_CHARS + 40 * 60, "总长必须有界(占位符+标头线性开销)"
    assert "证" * 600 in text                        # 高分证据完整保留
    assert "超出证据总预算" in text                   # 低分证据占位


def test_format_evidence_short_corpus_unaffected():
    """golden 短文档语料(每块数百字)不触发预算, 输出与旧逻辑等价(内容+父块)。"""
    from src.agents.graph import _format_evidence

    docs = [_doc(i, content_len=200, parent_len=400) for i in range(5)]
    text = _format_evidence(docs)
    assert text.count("证" * 200) == 5
    assert text.count("(上下文: 父") == 5


# ---------- ④ kb_search 工具截断 ----------

def test_kb_search_tool_truncates_snippets(monkeypatch):
    from src.tools.kb_search import SNIPPET_MAX_CHARS, search_kb_tool

    class FakeRetriever:
        async def retrieve(self, query, filters, top_k):
            return [_doc(0, content_len=2000)]

    async def fake_rerank(query, docs, top_n=5):
        return docs[:top_n]

    monkeypatch.setattr("src.retrieval.reranker.rerank", fake_rerank)
    out = _run(search_kb_tool.ainvoke(
        {"query": "q"},
        config={"configurable": {"retriever": FakeRetriever(), "tenant_id": "t", "kb_ids": ["kb1"]}},
    ))
    assert "证" * SNIPPET_MAX_CHARS in out
    assert out.endswith("...")
    assert "证" * 2000 not in out


def test_kb_search_dead_model_removed():
    """KBSearchResult 死模型已删(工具返回 str, 该 BaseModel 从未被引用)。"""
    import src.tools.kb_search as m
    assert not hasattr(m, "KBSearchResult")
