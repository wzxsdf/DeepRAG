# ponytail: LongBench 打分与报告(20261207)。口径对齐官方 eval.py 的 scorer:
# 多参考答案取 max, 数据集得分 = 逐题均值 × 100; 出错/超时的题记 0 分(系统没答出来就是没答对)。
# 预测先去掉 DeepRAG 的 [n] 引用标记, 再按官方 max_gen 近似截断(官方在生成阶段封顶, 评测侧等价)。

from __future__ import annotations

import json
import math
import statistics
from collections import Counter
from datetime import datetime
from pathlib import Path

from src.evaluation.longbench.data import (
    DATASETS,
    LENGTH_BUCKETS,
    MAX_GEN,
    SUMMARY_DATASETS,
    strip_citations,
    truncate_approx,
)
from src.evaluation.longbench.metrics import METRICS, normalize_answer, normalize_zh_answer

RESULTS_FILE = "results.jsonl"
SUMMARY_FILE = "summary.json"
REPORT_FILE = "report.md"
RUN_FILE = "run.json"


def prepare_prediction(dataset: str, answer: str) -> str:
    return truncate_approx(strip_citations(answer or ""), MAX_GEN[dataset])


def score_answer(dataset: str, prediction: str, answers: list[str]) -> float:
    metric = METRICS[DATASETS[dataset][1]]
    return max((metric(prediction, a) for a in answers), default=0.0)


def answer_in_text(dataset: str, answers: list[str], texts: list[str]) -> bool | None:
    """诊断用: 任一参考答案原文是否出现在给定文本集合里(英文按词边界匹配, 避免 paris 命中 comparison)。
    归一化后不足4字符的参考答案(yes/no/是/单个数字)易假命中 → 不参与判定; 没有可判定的参考时返回None。
    摘要类数据集的参考答案是整段摘要, 不可能原文出现 → None(不适用)。"""
    if dataset in SUMMARY_DATASETS or not texts:
        return None
    zh = DATASETS[dataset][0] == "zh"
    norm = normalize_zh_answer if zh else normalize_answer
    haystack = "".join(norm(t) for t in texts) if zh else " " + " ".join(norm(t) for t in texts) + " "
    checked = False
    for answer in answers:
        needle = norm(answer)
        if len(needle) < 4:
            continue
        checked = True
        if (needle if zh else f" {needle} ") in haystack:
            return True
    return False if checked else None


def score_records(records: list[dict]) -> list[dict]:
    """给逐题记录补 score/pred(就地修改并返回)。出错/超时的记录(无answers字段)记0分。"""
    for rec in records:
        if rec.get("error") or "answers" not in rec:
            rec["score"], rec["pred"] = 0.0, ""
            continue
        pred = prepare_prediction(rec["dataset"], rec.get("answer", ""))
        rec["pred"] = pred
        rec["score"] = score_answer(rec["dataset"], pred, rec["answers"])
    return records


def load_records(workspace) -> dict[str, dict]:
    """读 results.jsonl → {key: record}; 损坏的半行(进程被杀时正在写)跳过, 同key保留最后一条。"""
    path = Path(workspace) / RESULTS_FILE
    out: dict[str, dict] = {}
    if not path.is_file():
        return out
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(rec, dict) and rec.get("key"):
                out[rec["key"]] = rec
    return out


def pct(sorted_vals: list[float], p: float) -> float:
    """最近秩百分位(与 src/evaluation/ablation._pct 同口径)。"""
    if not sorted_vals:
        return 0.0
    idx = max(0, min(len(sorted_vals) - 1, math.ceil(p / 100 * len(sorted_vals)) - 1))
    return sorted_vals[idx]


_USAGE_KEYS = ("calls", "metered_calls", "prompt_tokens", "completion_tokens", "reasoning_tokens",
               "callback_calls")


def merge_usage(usages: list[dict | None]) -> dict:
    """累加多条用量记录(字段见 usage.UsageMeter.totals)。"""
    total = dict.fromkeys(_USAGE_KEYS, 0)
    for u in usages:
        if u:
            for key in _USAGE_KEYS:
                total[key] += int(u.get(key) or 0)
    return total


def aggregate_usage(usages: list[dict | None]) -> dict:
    """累加多条用量记录(字段见 usage.UsageMeter.totals)。token全部来自端点回报的真实usage, 不做估算;
    端点没回报usage的调用只计数(unmetered_calls), 占比如实带出, 报告里标注"用量偏低"。"""
    total = merge_usage(usages)
    unmetered = total["calls"] - total["metered_calls"]
    return total | {"unmetered_calls": unmetered,
                    "unmetered_call_share": round(unmetered / total["calls"], 3) if total["calls"] else 0.0}


def _rate(flags) -> float | None:
    vals = [f for f in flags if f is not None]
    return round(sum(1 for f in vals if f) / len(vals), 3) if vals else None


def summarize(records: list[dict], sizes: dict[str, int] | None = None) -> dict:
    """逐题记录 → 汇总(按数据集 / 按文档长度分桶 / 用量 / 全量外推)。"""
    by_dataset: dict[str, dict] = {}
    for name in DATASETS:
        recs = [r for r in records if r.get("dataset") == name]
        if not recs:
            continue
        n = len(recs)
        lats = sorted(float(r.get("lat_ms") or 0) for r in recs)
        tokens = aggregate_usage([r.get("usage") for r in recs])
        by_dataset[name] = {
            "n": n,
            "score": round(100 * statistics.fmean(float(r.get("score") or 0.0) for r in recs), 2),
            "errors": sum(1 for r in recs if r.get("error")),
            "p50_s": round(pct(lats, 50) / 1000, 1),
            "p95_s": round(pct(lats, 95) / 1000, 1),
            "sources": dict(Counter(r.get("source") or "(none)" for r in recs)),
            "retried": sum(1 for r in recs if r.get("retries")),
            "retries_total": sum(int(r.get("retries") or 0) for r in recs),
            "answer_in_top5": _rate([r.get("answer_in_top5") for r in recs]),
            "chunks_per_doc": round(statistics.fmean(float(r.get("chunks") or 0) for r in recs), 1),
            "ingest_s_avg": (round(statistics.fmean(float(r["ingest_ms"]) for r in recs if r.get("ingest_ms")) / 1000, 1)
                             if any(r.get("ingest_ms") for r in recs) else None),  # 只统计新入库的文档(续跑时入库耗时不可知)
            "prompt_tokens_per_q": round(tokens["prompt_tokens"] / n),
            "completion_tokens_per_q": round(tokens["completion_tokens"] / n),
            "full_size": (sizes or {}).get(name),
        }

    by_bucket: dict[str, dict] = {}
    for bucket in LENGTH_BUCKETS:
        recs = [r for r in records if r.get("bucket") == bucket]
        if recs:
            by_bucket[bucket] = {"n": len(recs),
                                 "score": round(100 * statistics.fmean(float(r.get("score") or 0.0)
                                                                       for r in recs), 2)}

    usage = aggregate_usage([r.get("usage") for r in records])
    ds_scores = [v["score"] for v in by_dataset.values()]
    return {
        "n": len(records),
        "n_errors": sum(1 for r in records if r.get("error")),
        "overall_micro": round(100 * statistics.fmean(float(r.get("score") or 0.0) for r in records), 2)
        if records else None,
        "overall_macro": round(statistics.fmean(ds_scores), 2) if ds_scores else None,
        "by_dataset": by_dataset,
        "by_bucket": by_bucket,
        "sources": dict(Counter(r.get("source") or "(none)" for r in records)),
        "usage": usage,
        "extrapolation": extrapolate(by_dataset, usage),
    }


def extrapolate(by_dataset: dict[str, dict], usage: dict) -> dict | None:
    """按已跑数据集的每题平均用量外推到这些数据集的全量题数。
    只覆盖本次抽到样的数据集; 全量题数未知(没给data目录)时返回None。"""
    full_n = 0
    prompt = completion = 0.0
    covered = []
    for name, st in by_dataset.items():
        if not st["full_size"]:
            return None
        full_n += st["full_size"]
        prompt += st["prompt_tokens_per_q"] * st["full_size"]
        completion += st["completion_tokens_per_q"] * st["full_size"]
        covered.append(name)
    if not full_n:
        return None
    return {"full_n": full_n, "datasets": covered,
            "prompt_tokens": round(prompt), "completion_tokens": round(completion),
            "sampled_n": sum(st["n"] for st in by_dataset.values()),
            "sampled_tokens": usage["prompt_tokens"] + usage["completion_tokens"]}


def estimate_cost(prompt_tokens: float, completion_tokens: float, meta: dict) -> float | None:
    """LLM费用(元) = 输入tok×price_in + 输出tok×price_out(单价: 元/百万token, 来自 --price-in/--price-out)。
    没给单价返回None(报告只列token量)。embedding/rerank不计: 本项目默认的 bge-m3 与 bge-reranker-v2-m3 免费。"""
    price_in, price_out = meta.get("price_in"), meta.get("price_out")
    if price_in is None or price_out is None:
        return None
    return (prompt_tokens * float(price_in) + completion_tokens * float(price_out)) / 1e6


def _fmt_tokens(n: float | int | None) -> str:
    if n is None:
        return "-"
    return f"{n / 1e6:.2f}M" if n >= 1e6 else (f"{n / 1e3:.1f}k" if n >= 1e3 else str(int(n)))


def _pct_txt(rate) -> str:
    return "-" if rate is None else f"{rate:.0%}"


def render_report(summary: dict, meta: dict) -> str:
    """Markdown报告: 数字全部来自 summary, 口径与诚实注记随报告落盘。"""
    ds = summary["by_dataset"]
    total = summary["usage"]
    scope = ("**子集试跑(抽样): 只用于估成本与排查流程, 不作为对外数字**" if meta.get("sampled")
             else "全量(所列数据集全部测试题)")
    lines = [
        f"# DeepRAG × LongBench — {meta.get('run_id', '')}",
        "",
        f"> {scope}",
        *([f"> ⚠ **隔离失效**: 本轮日志里出现 {meta['web_search_calls']} 次联网搜索调用, 部分答案可能来自互联网 — "
           "本报告不可用于对外数字"] if meta.get("web_search_calls") else []),
        f"> 模型: LLM=`{meta.get('llm_model')}` · embed=`{meta.get('embedding_model')}` · "
        f"rerank=`{meta.get('rerank_model')}` · 并发={meta.get('concurrency')} · "
        f"联网搜索={'保留' if meta.get('allow_web') else '禁用'}",
        "> 口径: LongBench(v1) test集, 官方指标(多参考答案取max, 均值×100); 提示词=官方提示词去掉 {context} 段, "
        "文档经DeepRAG入库(段落块→父子分块→混合检索+精排→CRAG); 预测去 [n] 引用标记并按官方 max_gen 近似截断。",
        "",
        "## 按数据集",
        "",
        "| 数据集 | 指标 | n | 得分 | 出错 | p50秒 | p95秒 | kb_grounded | 重试问 | 证据含答案 | 块/文档 | "
        "入库秒 | 入tok/题 | 出tok/题 |",
        "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for name, st in ds.items():
        lines.append(
            f"| {name} | {DATASETS[name][1]} | {st['n']} | **{st['score']:.2f}** | {st['errors']} | "
            f"{st['p50_s']} | {st['p95_s']} "
            f"| {st['sources'].get('kb_grounded', 0)}/{st['n']} | {st['retried']} | {_pct_txt(st['answer_in_top5'])} "
            f"| {st['chunks_per_doc']} | {st['ingest_s_avg'] if st['ingest_s_avg'] is not None else '-'} | "
            f"{_fmt_tokens(st['prompt_tokens_per_q'])} | "
            f"{_fmt_tokens(st['completion_tokens_per_q'])} |")
    if summary["overall_macro"] is not None:
        lines.append(f"\n宏平均(各数据集等权): **{summary['overall_macro']:.2f}** · "
                     f"微平均(逐题): **{summary['overall_micro']:.2f}** · 题数 {summary['n']} · "
                     f"出错/超时 {summary['n_errors']}")

    lines += ["", "## 按文档长度分桶(官方 length 字段)", "", "| 桶 | n | 得分 |", "|---|---|---|"]
    for bucket in LENGTH_BUCKETS:
        st = summary["by_bucket"].get(bucket)
        if st:
            lines.append(f"| {bucket} | {st['n']} | **{st['score']:.2f}** |")

    sources = summary["sources"]
    lines += ["", "## 成本与用量", ""]
    lines.append(
        f"- LLM调用 {total['calls']} 次; 输入 {_fmt_tokens(total['prompt_tokens'])} tok, "
        f"输出 {_fmt_tokens(total['completion_tokens'])} tok"
        + (f"(其中 {total['unmetered_calls']} 次调用端点未回报usage, 未计入 → 用量偏低)"
           if total["unmetered_calls"] else "(全部为端点回报的真实usage)"))
    lines.append("- 答案来源分布: " + ", ".join(f"{k}={v}" for k, v in sorted(sources.items(), key=lambda kv: -kv[1])))
    if total.get("reasoning_tokens"):
        lines.append(f"- 输出tok中 {total['reasoning_tokens'] / total['completion_tokens']:.0%} 是推理模型的隐藏思考token"
                     "(不进答案正文, 但计入生成延迟与费用)")
    elapsed = meta.get("elapsed_s")
    if elapsed:
        lines.append(f"- 用时 {elapsed / 60:.1f} 分钟({summary['n']} 题)")
    cost = estimate_cost(total["prompt_tokens"], total["completion_tokens"], meta)
    if cost is not None:
        lines.append(f"- LLM费用估算: ¥{cost:.4f}(输入¥{meta['price_in']}/M + 输出¥{meta['price_out']}/M tok; "
                     f"embedding/rerank未计)")
    ex = summary.get("extrapolation")
    if ex:
        money = ""
        full_cost = estimate_cost(ex["prompt_tokens"], ex["completion_tokens"], meta)
        if full_cost is not None:
            money = f", LLM费用约 ¥{full_cost:.2f}"
        lines.append(
            f"- **外推到全量**(只覆盖本次抽到样的 {len(ex['datasets'])} 个数据集, 共 {ex['full_n']} 题; "
            f"抽样 {ex['sampled_n']} 题): 输入 {_fmt_tokens(ex['prompt_tokens'])} tok + "
            f"输出 {_fmt_tokens(ex['completion_tokens'])} tok{money}")

    lines += [
        "",
        "## 诚实注记",
        "",
        "- 得分同时受 LLM / embedding / rerank 三个模型影响, 只代表本报告写明的模型组合; 与他人数字对比时需注明模型。",
        "- 「证据含答案」= 精排后 top-5 片段中出现任一参考答案原文的比例(参考答案过短的不计), "
        "用于区分「检索没找到」与「找到了没答好」; 只对问答类数据集有意义。",
        "- 出错/超时的题(入库失败、超时、异常)按 0 分计入均值, 数量见「出错」列。",
        "- kb_grounded = 通过CRAG校验、答案有文档证据支撑; 其余来源为检索证据不足时的降级路径(kb 检索工具 + 模型常识兜底)。",
        "- p50/p95秒 为问答耗时(不含文档入库); 「入库秒」为本轮新入库文档的平均入库耗时(切块 + 向量化 + 写库)。",
        "",
    ]
    return "\n".join(lines)


def write_outputs(workspace, summary: dict, meta: dict) -> Path:
    ws = Path(workspace)
    ws.mkdir(parents=True, exist_ok=True)
    (ws / SUMMARY_FILE).write_text(
        json.dumps({"meta": meta, "summary": summary}, ensure_ascii=False, indent=2), encoding="utf-8")
    report = ws / REPORT_FILE
    report.write_text(render_report(summary, meta), encoding="utf-8")
    return report


def new_run_id() -> str:
    return datetime.now().strftime("%Y%m%d_%H%M%S")
