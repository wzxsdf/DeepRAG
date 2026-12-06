# ponytail: LongBench 跑批器(20261207)。每题: 文档切块 → 生产切分/向量化 → 独占Qdrant集合(每题一个kb_id) →
# CRAG问答(mode=kb, 检索只落本题文档) → 逐题checkpoint → 官方指标打分/报告。
# 隔离: 基准默认只连本机Qdrant(用户.env常指向远程开发库), 父块落工作目录, 默认禁用联网搜索(答案须来自文档)。
# 断点续跑: 同一 --workspace 重跑即续(已完成的题/已入库的题跳过), 进程被杀只损失正在跑的那几题。

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import shutil
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from src.evaluation.longbench.data import (
    DATASETS,
    SUMMARY_DATASETS,
    Sample,
    assign_pages,
    build_question,
    dataset_sizes,
    split_into_blocks,
)
from src.evaluation.longbench.scoring import (
    RESULTS_FILE,
    RUN_FILE,
    answer_in_text,
    load_records,
    new_run_id,
    score_records,
    summarize,
    write_outputs,
)
from src.evaluation.longbench.usage import UsageMeter, tap_chat_models

BENCH_TENANT = "bench"
COLLECTION_PREFIX = "eval_lb_"
INGESTED_FILE = "ingested.txt"
EMBED_CONCURRENCY = 2  # 同时在向量化(每篇内部逐批串行)的文档数上限
RETRY_WAIT_S = 60  # 出错重试轮之间的等待: 端点"系统繁忙"(503)要给它缓一缓的时间, SDK自带的2次短重试不够
WEB_SEARCH_TOOL = "web_search_tool"  # src.tools 里的联网搜索工具名(摘除与日志哨兵共用)
LOG_FILE = "logs.log"
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1", "[::1]"}
DEFAULT_WORKSPACE_ROOT = Path("data") / "bench" / "longbench"


@dataclass
class BenchOptions:
    data_dir: Path
    datasets: list[str] | None = None
    per_dataset: int | None = None
    seed: int = 42
    workspace: Path | None = None
    collection: str | None = None
    concurrency: int = 3
    timeout: int = 300
    qdrant_host: str | None = None
    qdrant_port: int | None = None
    allow_remote_qdrant: bool = False
    allow_web: bool = False
    keep_collection: bool = False
    retry_rounds: int = 2  # 主轮跑完后, 出错/超时的题自动再试几轮(0=不自动重试, 重跑同一命令再试)
    price_in: float | None = None  # 元/百万token(仅LLM; 不填则报告只给token量)
    price_out: float | None = None


def is_loopback(host: str) -> bool:
    return (host or "").strip().lower() in LOOPBACK_HOSTS


def collection_name_for(workspace: Path, override: str | None = None) -> str:
    """评测集合名(固定 eval_lb_ 前缀: 清理时只删这个前缀的集合, 绝不碰生产集合)。"""
    if override:
        if not override.startswith(COLLECTION_PREFIX):
            raise ValueError(f"--collection 必须以 {COLLECTION_PREFIX} 开头(基准只创建/删除自己前缀的集合)")
        return override
    stem = re.sub(r"[^A-Za-z0-9_-]", "_", workspace.name)
    return f"{COLLECTION_PREFIX}{stem[:60]}"


def resolve_qdrant(opts: BenchOptions, settings) -> tuple[str, int]:
    """(host, port): 命令行覆盖 > .env。"""
    return opts.qdrant_host or settings.qdrant_host, int(opts.qdrant_port or settings.qdrant_port)


def list_datasets() -> str:
    lines = ["支持的数据集(语言 | 指标 | 类型):"]
    for name, (lang, metric) in DATASETS.items():
        lines.append(f"  {name:<16} {lang}  {metric:<10} {'摘要' if name in SUMMARY_DATASETS else '问答'}")
    return "\n".join(lines)


def plan_lines(samples: list[Sample], sizes: dict[str, int]) -> list[str]:
    lines = ["抽样计划(种子抽样, 可复现)", "", "| 数据集 | 抽样 | 全量 | 平均length | 平均块数 |", "|---|---|---|---|---|"]
    by_dataset: dict[str, list[Sample]] = {}
    for sample in samples:
        by_dataset.setdefault(sample.dataset, []).append(sample)
    for name, items in by_dataset.items():
        chunks = [len(split_into_blocks(s.context)) for s in items]
        avg_len = sum(s.length for s in items) / len(items)
        lines.append(f"| {name} | {len(items)} | {sizes.get(name, '?')} | {avg_len:.0f} | {sum(chunks) / len(chunks):.0f} |")
    total_chunks = sum(len(split_into_blocks(s.context)) for s in samples)
    lines += ["", f"合计: 抽样 {len(samples)} 题 / 所涉数据集全量 {sum(sizes.get(n, 0) for n in by_dataset)} 题; "
              f"抽样文档约 {total_chunks} 个子块(每块一次embedding, 32块/批)。"]
    return lines


@dataclass
class BenchContext:
    opts: BenchOptions
    settings: object
    workspace: Path
    collection: str
    host: str
    port: int
    samples: list[Sample]
    records: dict[str, dict]
    ingested: set[str]
    reranked: dict[str, list[str]]
    candidates: dict[str, list[str]]
    embed_sem: object = None  # 限制并发embedding请求数(端点突发并发下试跑见过读超时)
    writer: object = None
    store: object = None
    graph: object = None


def prepare(opts: BenchOptions) -> BenchContext:
    """同步准备(在事件循环启动前): 载入配置/样本, 守卫远程库, 定位工作目录与断点。"""
    from src.core.config import get_settings
    from src.core.env import load_project_env
    from src.evaluation.longbench.data import load_samples

    load_project_env()
    # 与 calibrate-rerank 同口径: embedding/LLM端点在国内, 直连; 系统代理(如Clash)开着时httpx会绕代理, 长跑不稳
    os.environ.setdefault("NO_PROXY", "*")
    settings = get_settings()
    host, port = resolve_qdrant(opts, settings)
    if not is_loopback(host) and not opts.allow_remote_qdrant:
        raise SystemExit(
            f"拒绝连非本机 Qdrant({host}:{port}): 基准会往评测集合灌入大量向量。默认只允许本机实例 "
            f"(docker run -d --name deeprag-bench-qdrant -p 127.0.0.1:16333:6333 qdrant/qdrant:v1.15.5 "
            f"后加 --qdrant-host 127.0.0.1 --qdrant-port 16333); 确实要连远程请显式 --allow-remote-qdrant")
    samples = load_samples(opts.data_dir, opts.datasets, opts.per_dataset, opts.seed)
    workspace = Path(opts.workspace) if opts.workspace else DEFAULT_WORKSPACE_ROOT / new_run_id()
    workspace.mkdir(parents=True, exist_ok=True)
    _file_logging(workspace / LOG_FILE)
    return BenchContext(opts=opts, settings=settings, workspace=workspace,
                        collection=collection_name_for(workspace, opts.collection), host=host, port=port,
                        samples=samples, records=load_records(workspace), ingested=load_ingested(workspace),
                        reranked={}, candidates={})


def _file_logging(path: Path) -> None:
    """CRAG节点日志(structlog)写进工作目录 logs.log: 不混进进度输出, 排查失败题时再看。
    跑批器不绑定request_id(并发下交织), 看日志时用题目key附近的上下文对。"""
    import logging

    import structlog

    structlog.configure(
        processors=[structlog.contextvars.merge_contextvars, structlog.processors.add_log_level,
                    structlog.processors.TimeStamper(fmt="iso"), structlog.dev.ConsoleRenderer(colors=False)],
        wrapper_class=structlog.make_filtering_bound_logger(logging.INFO),
        logger_factory=structlog.WriteLoggerFactory(file=open(path, "a", encoding="utf-8")),
    )


def load_ingested(workspace: Path) -> set[str]:
    path = Path(workspace) / INGESTED_FILE
    return set(path.read_text(encoding="utf-8").split()) if path.is_file() else set()


def _append_line(path: Path, text: str) -> None:
    with open(path, "a", encoding="utf-8") as f:
        f.write(text + "\n")


def build_points(chunks: list[dict], sample: Sample, version_id: str) -> tuple[list[dict], dict[str, str]]:
    """切分结果 → (Qdrant点, 父块文本)。payload布局与生产 index_chunks_to_qdrant 逐字段一致。"""
    doc_id = f"doc_{sample.dataset}_{sample.idx}"
    points, parents = [], {}
    for chunk in chunks:
        payload = {
            "tenant_id": BENCH_TENANT, "kb_id": sample.kb_id, "document_id": doc_id,
            "version_id": version_id, "parent_id": chunk["parent_id"], "page": chunk["locator"]["page"],
            "heading_path": [], "active_version_id": version_id, "acl_tags": [BENCH_TENANT],
            "content": chunk["content"],
        }
        points.append({"id": chunk["id"], "dense_vector": chunk["dense_vector"],
                       "sparse_text": chunk["sparse_text"], "payload": payload})
        parents.setdefault(chunk["parent_id"], chunk["parent_content"])
    return points, parents


async def _embed_with_retry(chunks: list[dict], sem=None, attempts: int = 3) -> list[dict]:
    """生产 embed_chunks 没有重试(单次HTTP错误即抛)。长跑里端点偶发超时/5xx不应让整题作废 → 退避重试。
    重试安全: embed_chunks 每次对整批重算并就地回填 dense_vector, 不产生半截状态。"""
    import httpx

    from apps.worker.ingestion_core import embed_chunks

    for attempt in range(1, attempts + 1):
        try:
            if sem is None:
                return await embed_chunks(chunks)
            async with sem:  # 一篇文档的多批请求串行, 全局同时最多 EMBED_CONCURRENCY 篇在向量化
                return await embed_chunks(chunks)
        except (httpx.HTTPError, ValueError):
            if attempt == attempts:
                raise
            await asyncio.sleep(3 * attempt)


async def ingest_sample(writer, store, sample: Sample, embed_sem=None) -> int:
    """一篇文档入库: 段落块 → 生产父子切分 + 生产向量化 → 父块落对象存储 + 向量落评测集合。返回子块数。"""
    from apps.worker.ingestion_core import split_parent_child

    blocks = split_into_blocks(sample.context)
    if not blocks:
        raise ValueError("文档切不出任何文本块(空context)")
    parsed = json.dumps({"texts": [{"text": t, "page": p} for t, p in zip(blocks, assign_pages(blocks))]},
                        ensure_ascii=False)
    chunks = await _embed_with_retry(split_parent_child(parsed), embed_sem)
    version_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"deeprag-longbench/{sample.key}"))
    points, parents = build_points(chunks, sample, version_id)
    for parent_id, text in parents.items():
        await store.put(f"parent_chunks/{parent_id}.txt", text.encode())
    for i in range(0, len(points), 128):
        # insert_chunks 本身是 async def(内部同步 upsert) — 必须直接 await; 交给 to_thread 只会得到一个
        # 永不执行的协程, 向量一条都没写进去却不报错(试跑实踩)
        await writer.insert_chunks(points[i:i + 128])
    return len(points)


class RecordingRetriever:
    """透传包装: 按kb_id记录最近一次召回的候选文本(精排前), 供"证据是否含答案"诊断; 不改变任何行为。"""

    def __init__(self, inner):
        self._inner = inner
        self.candidates: dict[str, list[str]] = {}

    async def retrieve(self, query, filters, top_k):
        docs = await self._inner.retrieve(query, filters, top_k)
        for kb_id in filters.kb_ids or []:
            self.candidates[kb_id] = [d.content or "" for d in docs]
        return docs


@contextlib.contextmanager
def record_rerank(sink: dict[str, list[str]]):
    """临时包装 rerank(节点里是调用时才解析的函数内import, 可拦截): 按kb_id记录精排后结果。
    只观测、原样返回; with 结束即恢复原函数。"""
    import src.retrieval.reranker as reranker_module

    original = reranker_module.rerank

    async def wrapped(query, docs, top_n=5):
        ranked = await original(query, docs, top_n)
        for doc in ranked:
            if getattr(doc, "kb_id", ""):
                sink[doc.kb_id] = [d.content or "" for d in ranked]
                break
        return ranked

    reranker_module.rerank = wrapped
    try:
        yield sink
    finally:
        reranker_module.rerank = original


def _state(sample: Sample, question: str) -> dict:
    """CRAG入参, 与 MCP kb_ask 同构(mode=kb + kb_ids 限定本题文档; 不注入记忆存储)。"""
    return {"question": question, "query": question, "tenant_id": BENCH_TENANT, "retry_count": 0,
            "documents": [], "search_decision": "", "generation": "", "verification": None,
            "conversation_history": [], "kb_ids": [sample.kb_id], "intent": "", "source": "",
            "mode": "kb", "safety": "allow", "user_id": f"{BENCH_TENANT}-{sample.key}", "memory_context": ""}


def _base(sample: Sample) -> dict:
    return {"key": sample.key, "dataset": sample.dataset, "idx": sample.idx, "bucket": sample.bucket,
            "length": sample.length, "question": sample.question, "answers": sample.answers}


def _error_record(sample: Sample, error: str, exc: BaseException | None = None, lat_ms: int = 0) -> dict:
    rec = _base(sample)
    rec.update({"error": error, "detail": f"{type(exc).__name__}: {str(exc)[:200]}" if exc else "",
                "lat_ms": lat_ms, "usage": None})
    return rec


async def _count_chunks(ctx: BenchContext, sample: Sample) -> int:
    """续跑时文档已在评测集合里: 按 kb_id 精确计数, 报告的「块/文档」不因续跑偏低(入库耗时已不可知, 记0)。"""
    from qdrant_client.models import FieldCondition, Filter, MatchValue

    try:
        # 参数名是 count_filter(不是检索接口的 query_filter): 写错会落到 **kwargs, 运行时才 AssertionError
        result = await asyncio.to_thread(
            ctx.writer.client.count, ctx.collection, exact=True,
            count_filter=Filter(must=[FieldCondition(key="kb_id", match=MatchValue(value=sample.kb_id))]))
    except Exception as e:  # 只是报告里的参考列: 数不出来记0并告警, 不影响问答与得分
        print(f"! 数不出 {sample.key} 已入库的块数({type(e).__name__}): 报告的块/文档偏低")
        return 0
    return int(result.count)


async def _process(ctx: BenchContext, sample: Sample) -> dict:
    chunks, ingest_ms = 0, 0  # 续跑时入库耗时不可知(记0, 报告的入库秒只统计新入库的文档)
    if sample.key in ctx.ingested:
        chunks = await _count_chunks(ctx, sample)
    else:
        started = time.perf_counter()
        try:
            chunks = await ingest_sample(ctx.writer, ctx.store, sample, ctx.embed_sem)
        except Exception as e:
            return _error_record(sample, "ingest_failed", e, round((time.perf_counter() - started) * 1000))
        ingest_ms = round((time.perf_counter() - started) * 1000)
        ctx.ingested.add(sample.key)
        _append_line(ctx.workspace / INGESTED_FILE, sample.key)

    meter = UsageMeter().activate()  # 绑定到本题任务: 探头据此归属用量
    question = build_question(sample.dataset, sample.question)
    started = time.perf_counter()
    try:
        values = await asyncio.wait_for(
            ctx.graph.ainvoke(_state(sample, question),
                              config={"configurable": {"thread_id": f"lb-{sample.key}"}, "callbacks": [meter]}),
            timeout=ctx.opts.timeout)
    except asyncio.TimeoutError:
        rec = _error_record(sample, "timeout", lat_ms=ctx.opts.timeout * 1000)
    except Exception as e:
        rec = _error_record(sample, "invoke_failed", e, round((time.perf_counter() - started) * 1000))
    else:
        docs = values.get("documents", []) or []
        verification = values.get("verification") or {}
        rec = _base(sample)
        rec.update({
            "answer": values.get("generation", ""), "source": values.get("source", ""),
            "grounded": bool(verification.get("grounded")), "retries": int(values.get("retry_count") or 0),
            "lat_ms": round((time.perf_counter() - started) * 1000),  # 问答耗时(不含入库)
            "ingest_ms": ingest_ms, "chunks": chunks,
            "evidence": [{"page": d.locator.get("page"), "content": (d.content or "")[:600],
                          "score": round(d.score or 0.0, 4)} for d in docs[:5]],
            # 诊断: 精排后top5 / 精排前候选里是否出现过参考答案原文(区分"没检索到"与"没答好")
            "answer_in_top5": answer_in_text(sample.dataset, sample.answers,
                                             ctx.reranked.get(sample.kb_id) or [d.content or "" for d in docs]),
            "answer_in_candidates": answer_in_text(sample.dataset, sample.answers,
                                                   ctx.candidates.get(sample.kb_id) or []),
        })
    rec["usage"] = meter.totals()
    return rec


def _progress(rec: dict, done: int, total: int) -> str:
    usage = rec.get("usage") or {}
    if rec.get("error"):
        body = f"ERROR {rec['error']} {rec.get('detail', '')}"
    else:
        body = (f"src={rec['source']} retries={rec['retries']} "
                f"tok=+{usage.get('prompt_tokens', 0)}/-{usage.get('completion_tokens', 0)}"
                f"{'' if usage.get('calls') == usage.get('metered_calls') else '(含未计量调用)'}")
    return f"[{done}/{total}] {rec['key']} {rec['lat_ms'] / 1000:.1f}s {body}"


def _delete_collection(ctx: BenchContext) -> None:
    if not ctx.collection.startswith(COLLECTION_PREFIX):
        raise ValueError(f"拒绝删除非基准集合: {ctx.collection}")
    try:
        if ctx.writer.client.collection_exists(ctx.collection):
            ctx.writer.client.delete_collection(ctx.collection)
    except Exception as e:  # 清理失败只告警: 结果已落盘, 孤儿集合可按 eval_lb_ 前缀巡检清理
        print(f"! 清理评测集合失败(可手动删除 {ctx.collection}): {type(e).__name__}: {e}")


def build_meta(ctx: BenchContext, run: dict) -> dict:
    s = ctx.settings
    return {
        "run_id": run.get("run_id", ctx.workspace.name),
        "llm_model": (s.chat_generate_model or f"openai:{s.litellm_model}").split(":", 1)[-1],
        "fast_model": (s.chat_fast_model or f"openai:{s.litellm_model}").split(":", 1)[-1],
        "embedding_model": s.embedding_model, "rerank_model": s.rerank_model,
        "concurrency": ctx.opts.concurrency, "sampled": bool(ctx.opts.per_dataset), "seed": ctx.opts.seed,
        "datasets": [d for d in DATASETS if any(x.dataset == d for x in ctx.samples)],
        "retrieval": {"candidates": 20, "top_n": 5, "sparse_weight": s.retrieval_sparse_weight,
                      "min_score": s.retrieval_min_score},
        "collection": ctx.collection, "data_dir": str(ctx.opts.data_dir),
        "started_at": run.get("started_at"), "finished_at": run.get("finished_at"),
        "elapsed_s": run.get("elapsed_s"),
        "price_in": ctx.opts.price_in, "price_out": ctx.opts.price_out,
        "allow_web": ctx.opts.allow_web, "web_search_calls": run.get("web_search_calls"),
        "partial": run.get("partial", False),
    }


def _save_run(ctx: BenchContext, run: dict) -> None:
    (ctx.workspace / RUN_FILE).write_text(json.dumps(run, ensure_ascii=False, indent=2), encoding="utf-8")


def prewarm() -> None:
    """在事件循环启动前同步导入重依赖: 已经跑起来的事件循环里首次import在Windows上慢数倍(MCP server踩过)。"""
    import src.agents.builders  # noqa: F401
    import src.agents.graph  # noqa: F401
    import src.retrieval.hybrid  # noqa: F401
    import src.storage.local_store  # noqa: F401
    import src.storage.qdrant_store  # noqa: F401


async def run(ctx: BenchContext) -> dict:
    """跑批主体(已在事件循环内)。返回 {summary, meta}。"""
    from src.evaluation.trial import keep_system_awake

    keep_system_awake(True)  # Windows待机会静默杀死长跑(golden评测实踩)
    try:
        return await _run(ctx)
    finally:
        keep_system_awake(False)


WEB_SEARCH_DISABLED = "(基准跑批已禁用联网搜索: 答案须来自文档)"


@contextlib.contextmanager
def without_web_search():
    """跑批期间禁用联网搜索(结束时全部恢复) — 答案必须来自文档。三处一起动:
    ① 从 ReAct 工具表摘掉工具(模型根本看不到它, 不浪费一轮工具调用);
    ②③ 把 web_search 函数本体换成桩 — 工具与 plan agent 都是调用时才按名字解析它, 留着就是后门。
    只摘环境变量不够: get_settings() 会重新 load .env, 把 TAVILY_API_KEY 补回环境变量(首轮抽样实踩:
    摘过之后仍发生 37 次联网搜索)。必须包在 get_react_agent() 首次构建之外侧 — agent 全局缓存, 构建时读工具表。"""
    import src.tools as tools
    import src.tools.search as search

    async def disabled(query: str) -> str:
        return WEB_SEARCH_DISABLED

    originals = search.web_search, tools.web_search, list(tools.REACT_AGENT_TOOLS)
    search.web_search = tools.web_search = disabled
    tools.REACT_AGENT_TOOLS[:] = [t for t in originals[2] if getattr(t, "name", "") != WEB_SEARCH_TOOL]
    try:
        yield
    finally:
        search.web_search, tools.web_search = originals[0], originals[1]
        tools.REACT_AGENT_TOOLS[:] = originals[2]


def web_search_calls(log_path: Path, offset: int = 0) -> int:
    """日志哨兵: 统计 offset 之后出现过几次联网搜索工具调用(ToolAuditMiddleware 的 tool_call 事件)。
    工具已从工具表摘除, 正常恒为0; 不为0说明隔离被绕过(工具改名/换了调用路径), 结果不能用于对外数字。"""
    if not log_path.is_file():
        return 0
    with open(log_path, "rb") as f:
        f.seek(offset)
        return f.read().decode("utf-8", errors="replace").count(f"tool={WEB_SEARCH_TOOL}")


async def _run_pass(ctx: BenchContext, samples: list[Sample]) -> list[Sample]:
    """按并发上限跑一批题(逐题落盘、打印进度), 返回这批里仍出错的题。"""
    sem = asyncio.Semaphore(ctx.opts.concurrency)

    async def guarded(sample: Sample) -> dict:
        async with sem:
            try:
                return await _process(ctx, sample)
            except Exception as e:  # 跑批器自身的bug也不能让整轮崩掉: 落一条错误记录继续
                return _error_record(sample, "runner_error", e)

    tasks = [asyncio.create_task(guarded(s)) for s in samples]
    for done, fut in enumerate(asyncio.as_completed(tasks), 1):
        rec = await fut
        ctx.records[rec["key"]] = rec
        _append_line(ctx.workspace / RESULTS_FILE, json.dumps(rec, ensure_ascii=False))
        print(_progress(rec, done, len(samples)), flush=True)
    return [s for s in samples if ctx.records[s.key].get("error")]


async def _run(ctx: BenchContext) -> dict:
    from src.agents.builders import get_react_agent
    from src.agents.graph import build_graph
    from src.core.llm.gateway import get_gateway
    from src.retrieval.hybrid import HybridRetriever
    from src.storage.local_store import LocalObjectStore
    from src.storage.qdrant_store import QdrantWriter

    opts = ctx.opts
    run_path = ctx.workspace / RUN_FILE
    run = json.loads(run_path.read_text(encoding="utf-8")) if run_path.is_file() else {}
    resumed = bool(run)
    if not resumed:
        run = {"run_id": ctx.workspace.name, "started_at": time.strftime("%Y-%m-%d %H:%M:%S")}
        _save_run(ctx, run)

    ctx.embed_sem = ctx.embed_sem or asyncio.Semaphore(EMBED_CONCURRENCY)
    ctx.writer = QdrantWriter(host=ctx.host, port=ctx.port,
                              api_key="" if is_loopback(ctx.host) else ctx.settings.qdrant_api_key,
                              collection_name=ctx.collection, vector_size=ctx.settings.embedding_dimensions)
    try:
        exists = ctx.writer.client.collection_exists(ctx.collection)
    except Exception as e:
        raise SystemExit(f"连不上 Qdrant {ctx.host}:{ctx.port} — {type(e).__name__}: {e}\n"
                         "本机起一个: docker run -d --name deeprag-bench-qdrant -p 127.0.0.1:16333:6333 "
                         "qdrant/qdrant:v1.15.5  然后加 --qdrant-host 127.0.0.1 --qdrant-port 16333") from e
    if not exists:
        if resumed and ctx.ingested:
            print(f"! 评测集合 {ctx.collection} 已不存在但工作目录记着已入库 — 这些文档重新入库")
            ctx.ingested = set()
        ctx.writer.ensure_collection()
    ctx.store = LocalObjectStore(base_dir=str(ctx.workspace / "objects"))

    retriever = RecordingRetriever(HybridRetriever(qdrant=ctx.writer, oss=ctx.store, resolve_active_versions=False))
    ctx.candidates = retriever.candidates
    # 重依赖在事件循环启动后、首题之前主动建好: 循环内首次import在Windows上慢数倍(MCP server踩过, 见 warm.py)
    ctx.graph = build_graph(retriever)
    gateway = get_gateway()
    models = [gateway.chat_model("fast"), gateway.chat_model("generate")]

    # 出错/超时的题在重跑时重试(旧错误记录留在jsonl里, 新记录按key覆盖)
    pending = [s for s in ctx.samples
               if s.key not in ctx.records or ctx.records[s.key].get("error")]
    print(f"LongBench 跑批: 集合={ctx.collection} 工作目录={ctx.workspace}")
    print(f"题目 {len(ctx.samples)} · 已完成 {len(ctx.records) - len([s for s in pending if s.key in ctx.records])}"
          f"{'(续跑)' if resumed else ''} · 待跑 {len(pending)} · 并发 {opts.concurrency} · "
          f"联网搜索 {'保留' if opts.allow_web else '禁用'}")
    started = time.perf_counter()
    log_path, log_offset = ctx.workspace / LOG_FILE, 0
    if log_path.is_file():
        log_offset = log_path.stat().st_size
    web_guard = contextlib.nullcontext() if opts.allow_web else without_web_search()
    with web_guard, tap_chat_models(models), record_rerank(ctx.reranked):
        get_react_agent()  # agent 全局缓存: 必须在禁用联网搜索之后再构建(构建时读工具表)
        for round_no in range(opts.retry_rounds + 1):
            if round_no:
                if not pending:
                    break
                print(f"\n重试上一轮出错的 {len(pending)} 题(第 {round_no}/{opts.retry_rounds} 轮; 先等 {RETRY_WAIT_S}s 让端点缓一缓)")
                await asyncio.sleep(RETRY_WAIT_S)
            pending = await _run_pass(ctx, pending)
    elapsed = time.perf_counter() - started
    if pending:
        print(f"\n! 仍有 {len(pending)} 题出错(自动重试 {opts.retry_rounds} 轮后), 按0分计; 重跑同一命令会再试: "
              + ", ".join(s.key for s in pending[:10]) + (" …" if len(pending) > 10 else ""))
    if not opts.allow_web:  # 日志哨兵: 工具已摘, 出现调用即隔离被绕过
        run["web_search_calls"] = web_search_calls(log_path, log_offset)
        if run["web_search_calls"]:
            print(f"! 隔离失效: 本轮日志里有 {run['web_search_calls']} 次联网搜索调用 — 结果不能用于对外数字, 请提 issue")

    complete = all(s.key in ctx.records for s in ctx.samples)
    run.update({"finished_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                "elapsed_s": round((run.get("elapsed_s") or 0) + elapsed, 1), "partial": not complete})
    if complete and not opts.keep_collection:
        await asyncio.to_thread(_delete_collection, ctx)
        shutil.rmtree(ctx.workspace / "objects", ignore_errors=True)
        (ctx.workspace / INGESTED_FILE).unlink(missing_ok=True)
        ctx.ingested = set()
    run["meta"] = build_meta(ctx, run)
    _save_run(ctx, run)

    summary = finalize(ctx, run["meta"])
    return {"summary": summary, "meta": run["meta"]}


def finalize(ctx: BenchContext, meta: dict | None = None) -> dict:
    """打分 + 写 summary.json / report.md, 并在控制台打印摘要。"""
    records = score_records(list(ctx.records.values()))
    summary = summarize(records, dataset_sizes(ctx.opts.data_dir, ctx.opts.datasets))
    if meta is None:  # 续跑/重打分: meta 持久化在 run.json
        path = ctx.workspace / RUN_FILE
        run = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
        meta = run.get("meta") or build_meta(ctx, run)
    report = write_outputs(ctx.workspace, summary, meta)
    print(f"\n✓ 报告: {report}")
    for name, st in summary["by_dataset"].items():
        print(f"  {name:<16} n={st['n']:<4} 得分={st['score']:<6} 出错={st['errors']} "
              f"kb_grounded={st['sources'].get('kb_grounded', 0)} 证据含答案={st['answer_in_top5']}")
    if summary["overall_macro"] is not None:
        print(f"  宏平均={summary['overall_macro']} 微平均={summary['overall_micro']}")
    usage = summary["usage"]
    if usage["callback_calls"] > usage["calls"]:
        print(f"! 有 {usage['callback_calls'] - usage['calls']} 次LLM调用未被计量探头捕获, 用量偏低")
    print(f"  用量: LLM调用 {usage['calls']} 次, 入 {usage['prompt_tokens']} tok, 出 {usage['completion_tokens']} tok"
          + (f" (其中 {usage['unmetered_calls']} 次调用未计量, 用量偏低)" if usage["unmetered_calls"] else ""))
    return summary


def rescore(workspace) -> dict:
    """对已有工作目录重新打分/出报告(不调模型、不连Qdrant)。"""
    workspace = Path(workspace)
    path = workspace / RUN_FILE
    if not path.is_file():
        raise SystemExit(f"{workspace} 下没有 {RUN_FILE}(不是 deeprag bench longbench 的工作目录)")
    run = json.loads(path.read_text(encoding="utf-8"))
    data_dir = Path(run["meta"]["data_dir"]) if (run.get("meta") or {}).get("data_dir") else Path(".")
    opts = BenchOptions(data_dir=data_dir, datasets=run["meta"].get("datasets"))
    ctx = BenchContext(opts=opts, settings=None, workspace=workspace, collection="", host="", port=0,
                       samples=[], records=load_records(workspace), ingested=set(), reranked={}, candidates={})
    return {"summary": finalize(ctx, dict(run["meta"])), "meta": run["meta"]}
