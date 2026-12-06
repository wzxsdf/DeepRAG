# LongBench 基准(20261207): 数据切分/提示词适配/官方指标/打分/用量计量/跑批器纯逻辑 — 全部离线

import asyncio
import json
import types
from pathlib import Path

import pytest

from src.evaluation.longbench import data, runner, scoring
from src.evaluation.longbench.data import (
    Sample,
    approx_token_len,
    assign_pages,
    build_question,
    dataset_sizes,
    length_bucket,
    load_samples,
    split_into_blocks,
    strip_citations,
    truncate_approx,
)
from src.evaluation.longbench.metrics import (
    normalize_answer,
    normalize_zh_answer,
    qa_f1_score,
    qa_f1_zh_score,
)
from src.evaluation.longbench.usage import UsageMeter


# ---------- 数据层 ----------
def _write(tmp_path, name, rows):
    (tmp_path / f"{name}.jsonl").write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")


def _row(i, length=100):
    return {"_id": f"id{i}", "input": f"q{i}", "context": f"c{i} " * 50, "answers": [f"a{i}"], "length": length,
            "dataset": "x", "language": "en", "all_classes": []}


def test_load_samples_is_deterministic_and_scoped(tmp_path):
    _write(tmp_path, "narrativeqa", [_row(i) for i in range(5)])
    _write(tmp_path, "qasper", [_row(i, length=i) for i in range(3)])
    first = load_samples(tmp_path, ["qasper", "narrativeqa"], per_dataset=2, seed=7)
    again = load_samples(tmp_path, ["qasper", "narrativeqa"], per_dataset=2, seed=7)
    assert [s.key for s in first] == [s.key for s in again] and len(first) == 4
    # 某数据集的样本不随其它数据集是否入选而变
    assert [s.idx for s in first if s.dataset == "narrativeqa"] == \
        [s.idx for s in load_samples(tmp_path, ["narrativeqa"], per_dataset=2, seed=7)]
    assert [s.dataset for s in first][:2] == ["qasper", "qasper"]  # 保持调用方给的数据集顺序
    assert all(s.bucket and s.kb_id == f"lb:{s.dataset}:{s.idx}" for s in first)
    assert dataset_sizes(tmp_path, ["narrativeqa", "qasper"]) == {"narrativeqa": 5, "qasper": 3}
    assert len(load_samples(tmp_path, ["qasper"], per_dataset=50)) == 3  # 抽样数超过全量=全量
    with pytest.raises(ValueError, match="不支持的数据集"):
        load_samples(tmp_path, ["nope"])
    with pytest.raises(FileNotFoundError):
        load_samples(tmp_path, ["musique"])


def test_build_question_drops_context_and_keeps_official_instruction():
    q = build_question("multifieldqa_en", "What is the name of the club?")
    assert q == ("Now, answer the following question based on the above text, only give me the answer and do "
                 "not output any other words.\n\nQuestion: What is the name of the club?\nAnswer:")
    assert build_question("gov_report", "") == "Now, write a one-page summary of the report.\n\nSummary:"
    assert build_question("multifieldqa_zh", "年会在哪举办？").endswith("问题：年会在哪举办？\n回答：")
    for name in data.DATASETS:  # 每个数据集: 文档不进问题, 任务指令与问题进问题
        built = build_question(name, "Q?")
        assert "{context}" not in built and "{input}" not in built
        if "{input}" in data.PROMPTS[name]:
            assert "Q?" in built


def test_split_into_blocks_paragraph_aware():
    para = "This paragraph is long enough to stand on its own as a retrieval block. " * 2
    text = f"{para}\n\n{para}Second.\n\n\n{para}Third."
    assert split_into_blocks(text) == [para.strip(), f"{para}Second.".strip(), f"{para}Third.".strip()]
    # 空行分开的短段(标题行/剧本角色名)并入后段, 不产生只有几个字的碎块
    words = " ".join(["word"] * 30)
    assert split_into_blocks(f"THE\n\n\nBY HENRY JAMES\n\n{words}") == [f"THE\nBY HENRY JAMES\n{words}"]
    # 古腾堡式硬换行: 同段内的短行合并成一块
    wrapped = "\n".join(f"line number {i} of the same paragraph" for i in range(5))
    assert split_into_blocks(wrapped) == [wrapped]
    assert split_into_blocks("   \n\n  ") == []


def test_split_into_blocks_sentence_aligned_for_single_line_docs():
    sentences = [f"Sentence number {i} talks about procurement rules." for i in range(60)]
    blocks = split_into_blocks(" ".join(sentences))
    assert len(blocks) > 1 and all(len(b) <= 1000 for b in blocks)
    assert " ".join(b.replace("\n", " ") for b in blocks) == " ".join(sentences)  # 不丢不乱序
    assert all(sum(s in b for b in blocks) == 1 for s in sentences)  # 不在句子中间断开
    zh = "。".join(f"第{i}条讲了采购流程的要点" for i in range(80)) + "。"
    zh_blocks = split_into_blocks(zh)
    assert all(len(b) <= 1000 for b in zh_blocks)
    assert "".join("".join(zh_blocks).split("\n")) == zh  # 只多出块内换行, 不丢不乱序


def test_split_into_blocks_hard_cuts_unbreakable_runs():
    assert [len(b) for b in split_into_blocks("a" * 2500)] == [1000, 1000, 500]
    # 无空行的逐行排版(会议记录): 累计到目标长度成块, 单行不跨块
    lines = [f"Speaker {i}: this utterance is about topic {i}." for i in range(30)]
    blocks = split_into_blocks("\n".join(lines))
    assert all(len(b) <= 1000 for b in blocks)
    assert [ln for b in blocks for ln in b.split("\n")] == lines


def test_pages_buckets_citations_and_truncation():
    assert assign_pages(["x" * 1000] * 7) == [1, 1, 1, 2, 2, 2, 3]
    assert (length_bucket(3999), length_bucket(4000), length_bucket(7999), length_bucket(8000)) == \
        ("0-4k", "4-8k", "4-8k", "8k+")
    assert strip_citations("Paris [1] is the capital [2, 3] of France[4].") == "Paris is the capital of France."
    assert strip_citations("no markers [Page 4] here") == "no markers [Page 4] here"  # 非数字方括号不动
    assert truncate_approx("one two three four five", 3) == "one two three"
    assert truncate_approx("short", 10) == "short"
    assert approx_token_len("a1 中文") == 3


# ---------- 官方指标 ----------
def test_official_metrics_match_known_values():
    assert normalize_answer("The, cat! sat") == "cat sat"
    assert normalize_zh_answer("你好，世界。") == "你好世界"
    assert qa_f1_score("the Paris, France", "Paris") == pytest.approx(2 / 3)
    assert qa_f1_score(" completely different ", "Paris") == 0
    assert qa_f1_zh_score("厦门大学。", "厦门大学") == pytest.approx(1.0)
    assert qa_f1_zh_score("清华大学", "厦门大学") == 0


def test_rouge_metrics_when_dependency_present():
    pytest.importorskip("rouge")  # 可选依赖 [bench]
    from src.evaluation.longbench.metrics import rouge_score, rouge_zh_score
    assert rouge_score("the cat sat on the mat", "the cat sat on the mat") == pytest.approx(1.0)
    assert rouge_score("", "anything") == 0.0  # 空预测: 官方口径记0分
    assert 0 < rouge_zh_score("会议讨论了预算", "会议讨论了预算和排期") < 1


def test_answer_in_text_uses_word_boundaries_and_skips_short_references():
    from src.evaluation.longbench.scoring import answer_in_text
    assert answer_in_text("hotpotqa", ["Paris"], ["a comparison of cities"]) is False
    assert answer_in_text("hotpotqa", ["Paris"], ["I love Paris so much"]) is True
    assert answer_in_text("qasper", ["yes"], ["yes no maybe"]) is None  # 过短参考不判定
    assert answer_in_text("gov_report", ["Multiyear procurement"], ["Multiyear procurement"]) is None  # 摘要不适用
    assert answer_in_text("multifieldqa_zh", ["厦门大学"], ["第十八届年会在厦门大学举办。"]) is True
    assert answer_in_text("multifieldqa_zh", ["清华大学"], ["第十八届年会在厦门大学举办。"]) is False


# ---------- 打分与汇总 ----------
def _rec(key, score, **kw):
    return {"key": key, "dataset": "hotpotqa", "bucket": "8k+", "score": score, "source": "kb_grounded",
            "retries": 0, "lat_ms": 1000, "chunks": 10, "usage": None, **kw}


def test_score_records_marks_errors_zero_and_strips_citations():
    records = [
        {"key": "hotpotqa#0", "dataset": "hotpotqa", "answers": ["Miller v. California"],
         "answer": "The case is Miller v. California [2]."},
        {"key": "hotpotqa#1", "dataset": "hotpotqa", "answers": ["Ozalj"], "error": "timeout"},
        {"key": "hotpotqa#2", "dataset": "hotpotqa", "answers": ["Ozalj"], "answer": " ".join(["word"] * 50)},
    ]
    out = scoring.score_records(records)
    assert out[0]["score"] == pytest.approx(0.75) and out[0]["pred"] == "The case is Miller v. California."
    assert out[1]["score"] == 0.0
    assert len(out[2]["pred"].split()) == 32  # 官方 max_gen=32


def test_summarize_aggregates_and_extrapolates():
    usage = {"calls": 2, "metered_calls": 2, "prompt_tokens": 100, "completion_tokens": 20, "reasoning_tokens": 5,
             "callback_calls": 2}
    records = [_rec("a", 0.5, usage=usage, lat_ms=2000, answer_in_top5=True),
               _rec("b", 1.0, usage=usage, lat_ms=4000, answer_in_top5=False, source="fallback_unverified",
                    bucket="0-4k"),
               _rec("c", 0.0, error="timeout", answer_in_top5=None)]
    summary = scoring.summarize(records, {"hotpotqa": 200})
    st = summary["by_dataset"]["hotpotqa"]
    assert (st["n"], st["errors"], st["score"]) == (3, 1, 50.0)
    assert st["sources"] == {"kb_grounded": 2, "fallback_unverified": 1} and st["answer_in_top5"] == 0.5
    assert (st["prompt_tokens_per_q"], st["completion_tokens_per_q"]) == (67, 13)  # 两题有用量, 第三题出错无用量
    assert summary["overall_micro"] == 50.0 and summary["by_bucket"]["0-4k"]["n"] == 1
    ex = summary["extrapolation"]
    assert (ex["full_n"], ex["prompt_tokens"], ex["sampled_n"]) == (200, 13400, 3)
    assert scoring.summarize(records)["extrapolation"] is None  # 不知道全量题数就不外推
    # 入库秒只平均新入库的题: 续跑时块数数得出来但入库耗时不可知(记0), 不能把均值拉低
    records += [_rec("d", 1.0, chunks=40, ingest_ms=4000), _rec("e", 1.0, chunks=40, ingest_ms=0)]
    st = scoring.summarize(records, {"hotpotqa": 200})["by_dataset"]["hotpotqa"]
    assert st["chunks_per_doc"] == 22 and st["ingest_s_avg"] == 4.0
    meta = {"run_id": "t", "sampled": True, "price_in": 2, "price_out": 8, "elapsed_s": 60}
    report = scoring.render_report(summary, meta)
    assert "hotpotqa" in report and "外推到全量" in report and "诚实注记" in report
    assert "¥0.0007" in report and "LLM费用约 ¥0.05" in report  # 200入+40出tok; 全量13400入+2600出tok
    assert "LLM费用估算" not in scoring.render_report(summary, {"run_id": "t"})  # 没给单价只报token
    # 日志哨兵命中 → 报告开头就标"隔离失效"(首轮抽样实踩: 37次联网搜索)
    assert "隔离失效" not in scoring.render_report(summary, {"run_id": "t", "web_search_calls": 0})
    assert "37 次联网搜索" in scoring.render_report(summary, {"run_id": "t", "web_search_calls": 37})


def test_aggregate_usage_counts_unmetered_calls_without_estimating():
    usage = scoring.aggregate_usage([
        {"calls": 2, "metered_calls": 1, "prompt_tokens": 100, "completion_tokens": 20, "reasoning_tokens": 5,
         "callback_calls": 2}, None])
    assert (usage["prompt_tokens"], usage["completion_tokens"], usage["reasoning_tokens"]) == (100, 20, 5)
    assert (usage["unmetered_calls"], usage["unmetered_call_share"]) == (1, 0.5)  # 未回报usage的调用只计数不估算
    empty = scoring.aggregate_usage([])
    assert (empty["calls"], empty["unmetered_call_share"]) == (0, 0.0)


def test_load_records_tolerates_corrupt_tail(tmp_path):
    (tmp_path / scoring.RESULTS_FILE).write_text(
        '{"key": "a#0", "v": 1}\n{"key": "a#0", "v": 2}\n{"key": "b#0", "v": 1}\n{"key": "c#0", "v":', encoding="utf-8")
    records = scoring.load_records(tmp_path)
    assert [r["v"] for r in records.values()] == [2, 1]  # 同key留最后一条; 被杀时写了一半的行跳过


# ---------- 用量计量 ----------
class _Usage:
    """openai CompletionUsage 的替身。"""

    def __init__(self, completion=87, reasoning=49):
        self.prompt_tokens, self.completion_tokens = 38, completion
        self.completion_tokens_details = types.SimpleNamespace(reasoning_tokens=reasoning)


class _FakeChat:
    """LangChain 聊天模型的替身: 非流式响应经 _create_chat_result, 流式经 _astream 逐块给出端点的累计usage。"""
    model_name = "fake-model"

    def _create_chat_result(self, response, generation_info=None):
        return response

    async def _astream(self, messages, stop=None, run_manager=None, **kwargs):
        for cumulative in (5, 30, 87):
            yield types.SimpleNamespace(message=types.SimpleNamespace(usage_metadata={
                "input_tokens": 38, "output_tokens": cumulative,
                "output_token_details": {"reasoning": cumulative - 10}}))

    async def ask(self):  # 一次非流式 + 一次流式
        non_stream = self._create_chat_result(types.SimpleNamespace(usage=_Usage(27, 26)))
        async for _chunk in self._astream(None):
            pass
        return non_stream


@pytest.mark.asyncio
async def test_usage_tap_records_real_usage_and_attributes_per_task():
    from src.evaluation.longbench.usage import tap_chat_models

    model = _FakeChat()
    cls = type(model)
    original_astream, original_result = cls._astream, cls._create_chat_result

    async def one_question():
        meter = UsageMeter().activate()
        await model.ask()
        return meter

    with tap_chat_models([model, model]):  # 同类传两次只装一套探头; 并发两题各记各的
        first, second = await asyncio.gather(one_question(), one_question())
        outside = await model.ask()  # 没有activate任何meter: 探头静默放行
    assert outside is not None
    for meter in (first, second):
        assert [(c["model"], c["prompt_tokens"], c["completion_tokens"], c["reasoning_tokens"])
                for c in meter.calls] == [("fake-model", 38, 27, 26), ("fake-model", 38, 87, 77)]
        assert meter.totals()["calls"] == 2 and meter.totals()["reasoning_tokens"] == 103
    assert cls._astream is original_astream and cls._create_chat_result is original_result


# ---------- 跑批器纯逻辑 ----------
def test_collection_name_is_guarded():
    assert runner.collection_name_for(Path("w/2026-12-07 smoke")) == "eval_lb_2026-12-07_smoke"
    assert runner.collection_name_for(Path("w/x"), "eval_lb_custom") == "eval_lb_custom"
    with pytest.raises(ValueError, match="eval_lb_"):
        runner.collection_name_for(Path("w/x"), "chunks")
    assert runner.is_loopback("127.0.0.1") and runner.is_loopback("LOCALHOST") and not runner.is_loopback("10.0.0.1")


def test_build_points_matches_production_payload_layout():
    sample = Sample(dataset="qasper", idx=3, id="i", question="q", answers=["a"], length=10, context="c")
    chunk = {"id": "cid", "parent_id": "pid", "content": "text", "parent_content": "parent text",
             "dense_vector": [0.1], "sparse_text": "text", "locator": {"page": 2}}
    points, parents = runner.build_points([chunk], sample, "vid")
    assert set(points[0]["payload"]) == {"tenant_id", "kb_id", "document_id", "version_id", "parent_id", "page",
                                         "heading_path", "active_version_id", "acl_tags", "content"}
    assert points[0]["payload"]["kb_id"] == "lb:qasper:3" and points[0]["payload"]["tenant_id"] == "bench"
    assert parents == {"pid": "parent text"}


@pytest.mark.asyncio
async def test_recording_wrappers_are_pass_through():
    doc = types.SimpleNamespace(content="snippet", kb_id="lb:x:1", score=0.9, locator={"page": 1})
    seen = {}

    class Inner:
        async def retrieve(self, query, filters, top_k):
            seen["args"] = (query, filters.kb_ids, top_k)
            return [doc]

    retriever = runner.RecordingRetriever(Inner())
    filters = types.SimpleNamespace(kb_ids=["lb:x:1"])
    assert [d is doc for d in await retriever.retrieve("q", filters, 20)] == [True]
    assert seen["args"] == ("q", ["lb:x:1"], 20) and retriever.candidates == {"lb:x:1": ["snippet"]}

    import src.retrieval.reranker as rr
    original = rr.rerank
    calls = {}

    async def fake_rerank(query, docs, top_n=5):
        calls["n"] = len(docs)
        return [doc]

    rr.rerank = fake_rerank
    try:
        sink = {}
        with runner.record_rerank(sink):
            assert [d is doc for d in await rr.rerank("q", [doc], top_n=3)] == [True]
        assert calls["n"] == 1 and sink == {"lb:x:1": ["snippet"]}
    finally:
        rr.rerank = original
    assert rr.rerank is original


def test_prepare_refuses_remote_qdrant_unless_allowed(monkeypatch, tmp_path):
    settings = types.SimpleNamespace(qdrant_host="118.25.36.220", qdrant_port=6333)
    monkeypatch.setattr("src.core.config.get_settings", lambda: settings)
    monkeypatch.setattr("src.core.env.load_project_env", lambda: None)
    monkeypatch.delenv("TAVILY_API_KEY", raising=False)
    with pytest.raises(SystemExit, match="--allow-remote-qdrant"):
        runner.prepare(runner.BenchOptions(data_dir=tmp_path, qdrant_host="10.0.0.1"))


@pytest.mark.asyncio
async def test_without_web_search_removes_tool_and_stubs_every_path():
    import src.tools as tools
    import src.tools.search as search

    async def fake_search(query):  # 不发真实请求; 被桩替换后不应再被调到
        return "real search result"

    names = lambda: [getattr(t, "name", "") for t in tools.REACT_AGENT_TOOLS]  # noqa: E731
    full = names()
    originals = search.web_search, tools.web_search
    search.web_search = tools.web_search = fake_search
    try:
        with runner.without_web_search():
            assert names() == [n for n in full if n != "web_search_tool"]
            # 三条调用路径全部落桩: 工具(按模块全局名解析)、search 模块、包级再导出(plan agent 用)
            assert await tools.web_search_tool.ainvoke({"query": "latest news"}) == runner.WEB_SEARCH_DISABLED
            assert await search.web_search("q") == runner.WEB_SEARCH_DISABLED
            assert await tools.web_search("q") == runner.WEB_SEARCH_DISABLED
        assert names() == full and search.web_search is fake_search and tools.web_search is fake_search
        with pytest.raises(RuntimeError), runner.without_web_search():  # 中途抛错也恢复
            raise RuntimeError("boom")
        assert names() == full
    finally:
        search.web_search, tools.web_search = originals


def test_web_search_tripwire_counts_only_this_run(tmp_path):
    log = tmp_path / "logs.log"
    assert runner.web_search_calls(log) == 0  # 还没有日志
    first = "2026 tool=web_search_tool x\n"
    log.write_text(first + "2026 tool=search_kb_tool y\ntool=web_search_tool z\n", encoding="utf-8")
    assert runner.web_search_calls(log) == 2
    assert runner.web_search_calls(log, offset=len(first)) == 1  # 只看本轮(续跑不把上一轮的算进来)


@pytest.mark.asyncio
async def test_process_records_answer_usage_and_diagnostics():
    captured = {}

    class FakeGraph:
        async def ainvoke(self, state, config=None):
            captured["config"] = config
            captured["state"] = state
            meter = config["callbacks"][0]  # 模拟探头上报两次调用 + 回调看到两次调用
            meter.record(_Usage(completion=8, reasoning=2), "m")
            meter.record(_Usage(30, 12), "m")
            meter.callback_calls += 2
            return {"generation": "Miller v. California [1].", "source": "kb_grounded",
                    "verification": {"grounded": True}, "retry_count": 1,
                    "documents": [types.SimpleNamespace(content="brought in Miller v. California", locator={"page": 4},
                                                        score=0.91)]}

    sample = Sample(dataset="hotpotqa", idx=0, id="i", question="Which case came first?",
                    answers=["Miller v. California"], length=9000, context="c")
    counted = {}

    class FakeClient:  # 续跑: 文档已入库, 块数从评测集合按 kb_id 数出来(参数名同真实 QdrantClient.count)
        def count(self, collection_name, count_filter=None, exact=True, **kwargs):
            counted["args"] = (collection_name, exact, kwargs, count_filter.must[0].match.value)
            return types.SimpleNamespace(count=37)

    opts = runner.BenchOptions(data_dir=Path("d"), timeout=30)
    ctx = runner.BenchContext(opts=opts, settings=None, workspace=Path("w"), collection="eval_lb_t", host="", port=0,
                              samples=[sample], records={}, ingested={sample.key}, reranked={}, candidates={})
    ctx.graph = FakeGraph()
    ctx.writer = types.SimpleNamespace(client=FakeClient())
    rec = await runner._process(ctx, sample)
    assert rec["key"] == "hotpotqa#0" and rec["source"] == "kb_grounded" and rec["retries"] == 1
    assert rec["answer"] == "Miller v. California [1]." and rec["bucket"] == "8k+"
    assert (rec["chunks"], rec["ingest_ms"]) == (37, 0)
    assert counted["args"] == ("eval_lb_t", True, {}, sample.kb_id)  # 不允许多余关键字参数: 真实客户端会 AssertionError
    assert rec["answer_in_top5"] is True and rec["answer_in_candidates"] is None
    assert rec["usage"]["calls"] == 2 and rec["usage"]["callback_calls"] == 2
    assert rec["usage"]["prompt_tokens"] == 76 and rec["usage"]["reasoning_tokens"] == 14
    assert captured["config"]["configurable"]["thread_id"] == "lb-hotpotqa#0"
    # 入参与 MCP kb_ask 同构: mode=kb, 检索范围 = 本题独立知识库, 问题 = 官方指令(去文档段)+原问题
    state = captured["state"]
    assert state["mode"] == "kb" and state["kb_ids"] == ["lb:hotpotqa:0"] and state["tenant_id"] == "bench"
    assert state["question"].endswith("Question: Which case came first?\nAnswer:") and "{context}" not in state["question"]
    assert scoring.score_records([rec])[0]["score"] == pytest.approx(1.0)
    ctx.writer = None  # 数不出来(集合失联等): 记0继续, 不让已入库的题作废
    assert (await runner._process(ctx, sample))["chunks"] == 0


@pytest.mark.asyncio
async def test_run_pass_reports_failed_samples_so_they_can_be_retried(tmp_path):
    calls = {}

    class FlakyGraph:  # 第一题首次调用撞上端点繁忙(503), 再调即恢复
        async def ainvoke(self, state, config=None):
            key = state["kb_ids"][0]
            calls[key] = calls.get(key, 0) + 1
            if key.endswith(":0") and calls[key] == 1:
                raise RuntimeError("Error code: 503 - System is too busy now")
            return {"generation": "Miller v. California", "source": "kb_grounded",
                    "verification": {"grounded": True}, "documents": []}

    samples = [Sample(dataset="hotpotqa", idx=i, id=f"i{i}", question="Which case came first?",
                      answers=["Miller v. California"], length=9000, context="c") for i in range(2)]
    ctx = runner.BenchContext(opts=runner.BenchOptions(data_dir=Path("d"), concurrency=2, timeout=30), settings=None,
                              workspace=tmp_path, collection="eval_lb_t", host="", port=0, samples=samples, records={},
                              ingested={s.key for s in samples}, reranked={}, candidates={})
    ctx.graph = FlakyGraph()
    ctx.writer = types.SimpleNamespace(client=types.SimpleNamespace(
        count=lambda collection_name, count_filter=None, exact=True: types.SimpleNamespace(count=5)))
    failed = await runner._run_pass(ctx, samples)
    assert [s.key for s in failed] == [samples[0].key]
    assert scoring.load_records(tmp_path) == ctx.records  # 逐题落盘: 被杀也只损失在跑的题
    assert await runner._run_pass(ctx, failed) == []  # 重试轮: 同key新记录覆盖旧的错误记录
    assert "error" not in ctx.records[samples[0].key] and len(calls) == 2
