# ponytail: LongBench 公开长文档基准 — 数据层(20261207)。纯函数, 无外部服务依赖, 单测离线可跑。
# 数据: THUDM/LongBench(v1) test集, 每行一题 {input, context, answers, length, dataset, language, _id, all_classes}
# 官方提示词与生成长度逐字取自 LongBench/config/dataset2{prompt,maxlen}.json(MIT License, commit 2e00731f8d)。
from __future__ import annotations

import json
import random
import re
from dataclasses import dataclass
from pathlib import Path

# 本基准支持的数据集 = 文档问答 + 摘要, 共12个; 值为(语言, 指标)。
# 不纳入: few-shot集(trec/triviaqa/samsum/lsht — context是示例不是文档)、合成任务(passage_count/passage_retrieval_*)
# 与代码补全(lcc/repobench-p) — 与"知识库文档问答"的系统形态不符。
DATASETS = {
    "narrativeqa": ("en", "qa_f1"),
    "qasper": ("en", "qa_f1"),
    "multifieldqa_en": ("en", "qa_f1"),
    "multifieldqa_zh": ("zh", "qa_f1_zh"),
    "hotpotqa": ("en", "qa_f1"),
    "2wikimqa": ("en", "qa_f1"),
    "musique": ("en", "qa_f1"),
    "dureader": ("zh", "rouge_zh"),
    "gov_report": ("en", "rouge"),
    "qmsum": ("en", "rouge"),
    "multi_news": ("en", "rouge"),
    "vcsum": ("zh", "rouge_zh"),
}
SUMMARY_DATASETS = {"gov_report", "qmsum", "multi_news", "vcsum"}
LENGTH_BUCKETS = ("0-4k", "4-8k", "8k+")  # LongBench-E 官方分桶口径(按 length 字段)

# 官方提示词(逐字)。{context} = 文档全文, {input} = 问题/指令
PROMPTS = {
    "narrativeqa": (
        "You are given a story, which can be either a novel or a movie script, and a question. "
        "Answer the question asconcisely as you can, using a single phrase if possible. "
        "Do not provide any explanation.\n\nStory: {context}\n\nNow, answer the question based on the "
        "story asconcisely as you can, using a single phrase if possible. Do not provide any explanation."
        "\n\nQuestion: {input}\n\nAnswer:"),
    "qasper": (
        "You are given a scientific article and a question. Answer the question as concisely as you can, "
        "using a single phrase or sentence if possible. If the question cannot be answered based on the "
        "information in the article, write \"unanswerable\". If the question is a yes/no question, answer "
        "\"yes\", \"no\", or \"unanswerable\". Do not provide any explanation.\n\nArticle: {context}\n\n "
        "Answer the question based on the above article as concisely as you can, using a single phrase or "
        "sentence if possible. If the question cannot be answered based on the information in the article, "
        "write \"unanswerable\". If the question is a yes/no question, answer \"yes\", \"no\", or "
        "\"unanswerable\". Do not provide any explanation.\n\nQuestion: {input}\n\nAnswer:"),
    "multifieldqa_en": (
        "Read the following text and answer briefly.\n\n{context}\n\nNow, answer the following question "
        "based on the above text, only give me the answer and do not output any other words.\n\n"
        "Question: {input}\nAnswer:"),
    "multifieldqa_zh": (
        "阅读以下文字并用中文简短回答：\n\n{context}\n\n现在请基于上面的文章回答下面的问题，只告诉我答案，"
        "不要输出任何其他字词。\n\n问题：{input}\n回答："),
    "hotpotqa": (
        "Answer the question based on the given passages. Only give me the answer and do not output any "
        "other words.\n\nThe following are given passages.\n{context}\n\nAnswer the question based on the "
        "given passages. Only give me the answer and do not output any other words.\n\nQuestion: {input}\n"
        "Answer:"),
    "2wikimqa": (
        "Answer the question based on the given passages. Only give me the answer and do not output any "
        "other words.\n\nThe following are given passages.\n{context}\n\nAnswer the question based on the "
        "given passages. Only give me the answer and do not output any other words.\n\nQuestion: {input}\n"
        "Answer:"),
    "musique": (
        "Answer the question based on the given passages. Only give me the answer and do not output any "
        "other words.\n\nThe following are given passages.\n{context}\n\nAnswer the question based on the "
        "given passages. Only give me the answer and do not output any other words.\n\nQuestion: {input}\n"
        "Answer:"),
    "dureader": (
        "请基于给定的文章回答下述问题。\n\n文章：{context}\n\n请基于上述文章回答下面的问题。\n\n问题：{input}\n回答："),
    "gov_report": (
        "You are given a report by a government agency. Write a one-page summary of the report.\n\n"
        "Report:\n{context}\n\nNow, write a one-page summary of the report.\n\nSummary:"),
    "qmsum": (
        "You are given a meeting transcript and a query containing a question or instruction. Answer the "
        "query in one or more sentences.\n\nTranscript:\n{context}\n\nNow, answer the query based on the "
        "above meeting transcript in one or more sentences.\n\nQuery: {input}\nAnswer:"),
    "multi_news": (
        "You are given several news passages. Write a one-page summary of all news. \n\nNews:\n{context}\n\n"
        "Now, write a one-page summary of all the news.\n\nSummary:"),
    "vcsum": (
        "下面有一段会议记录，请你阅读后，写一段总结，总结会议的内容。\n会议记录：\n{context}\n\n会议总结："),
}
# 官方 max_gen(生成长度上限, tokens) — 评测侧按同值截断预测, 口径对齐
MAX_GEN = {
    "narrativeqa": 128, "qasper": 128, "multifieldqa_en": 64, "multifieldqa_zh": 64,
    "hotpotqa": 32, "2wikimqa": 32, "musique": 32, "dureader": 128,
    "gov_report": 512, "qmsum": 512, "multi_news": 512, "vcsum": 512,
}


@dataclass
class Sample:
    dataset: str
    idx: int  # 该数据集test集内的行号(0-based) — 结果可回溯到官方数据
    id: str
    question: str  # 原始 input
    answers: list[str]
    length: int  # 官方 length 字段(英文≈词数/中文≈字数; 分桶口径)
    context: str

    @property
    def key(self) -> str:
        return f"{self.dataset}#{self.idx}"

    @property
    def kb_id(self) -> str:
        """每题一个独立知识库: 检索只落本题文档(等价于官方"每题自带context"的设定)。"""
        return f"lb:{self.dataset}:{self.idx}"

    @property
    def bucket(self) -> str:
        return length_bucket(self.length)


def _dataset_file(data_dir, dataset: str) -> Path:
    path = Path(data_dir) / f"{dataset}.jsonl"
    if not path.is_file():
        raise FileNotFoundError(f"找不到数据文件: {path} (下载: huggingface.co/datasets/THUDM/LongBench 的 data.zip)")
    return path


def load_samples(data_dir, datasets=None, per_dataset: int | None = None, seed: int = 42) -> list[Sample]:
    """按数据集顺序装载; per_dataset 给定时用 per-dataset RNG 抽样(某数据集的样本不随其它数据集是否入选而变)。"""
    names = list(datasets) if datasets else list(DATASETS)
    unknown = [n for n in names if n not in DATASETS]
    if unknown:
        raise ValueError(f"不支持的数据集: {unknown} (支持: {', '.join(DATASETS)})")
    samples: list[Sample] = []
    for name in names:
        with open(_dataset_file(data_dir, name), encoding="utf-8") as f:
            rows = [json.loads(line) for line in f if line.strip()]
        if per_dataset and per_dataset < len(rows):
            picked = sorted(random.Random(f"{seed}:{name}").sample(range(len(rows)), per_dataset))
        else:
            picked = list(range(len(rows)))
        samples += [Sample(dataset=name, idx=i, id=str(rows[i]["_id"]), question=rows[i]["input"],
                           answers=list(rows[i]["answers"]), length=int(rows[i]["length"]),
                           context=rows[i]["context"])
                    for i in picked]
    return samples


def dataset_sizes(data_dir, datasets=None) -> dict[str, int]:
    """各数据集全量题数(成本外推用: 只数行, 不解析)."""
    sizes = {}
    for name in (datasets or DATASETS):
        if name not in DATASETS:
            continue
        with open(_dataset_file(data_dir, name), encoding="utf-8") as f:
            sizes[name] = sum(1 for line in f if line.strip())
    return sizes


def build_question(dataset: str, question: str) -> str:
    """官方提示词去掉 {context} 段: 文档不再内联在提示词里, 而是经DeepRAG入库→检索→作为证据给出。
    任务指令与输出格式要求(如"只回答答案, 不输出其他字词")原样保留 — 与官方数字可比的前提。"""
    _pre, sep, post = PROMPTS[dataset].partition("{context}")
    if not sep:
        raise ValueError(f"{dataset} 的提示词没有 {{context}} 占位符")
    return post.format(input=question).strip()


def length_bucket(length: int) -> str:
    return "0-4k" if length < 4000 else ("4-8k" if length < 8000 else "8k+")


# ---- 文本 → 段落块(对齐生产入库: PyMuPDF按页取"文本块" → split_parent_child 子块=块/父块=连续块≤4000字符) ----
_SENT_END = re.compile(r"(?<=[。！？!?])|(?<=\.)\s+(?=[A-Z0-9\"“(\[])")
_ASCII_START = re.compile(r"[A-Z0-9\"“(\[]")
_TOKEN = re.compile(r"[A-Za-z0-9]+|[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]|[^\sA-Za-z0-9\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
_CITATION = re.compile(r"\s*\[\d+(?:\s*[,，、]\s*\d+)*\]")


def _sentence_pieces(line: str, limit: int) -> list[str]:
    """超长单行按句末标点切成 ≤limit 的片段(单句超limit则原样保留, 由硬上限兜底)。"""
    pieces: list[str] = []
    buf = ""
    for sent in (s for s in _SENT_END.split(line) if s.strip()):
        if buf and len(buf) + len(sent) > limit:
            pieces.append(buf.strip())
            buf = ""
        if buf and not buf[-1].isspace() and _ASCII_START.match(sent):
            buf += " "  # 英文句间空白被切分正则吃掉了, 补回一个空格(中文句末标点后不需要)
        buf += sent
    if buf.strip():
        pieces.append(buf.strip())
    return pieces


def _hard_cut(piece: str, limit: int) -> list[str]:
    """硬上限: 超长无标点串(表格/代码/超长单句)在靠后的空白处切; 找不到就从中间切(中文无空格)。"""
    out: list[str] = []
    while len(piece) > limit:
        cut = piece.rfind(" ", 0, limit)
        cut = cut + 1 if cut > limit // 2 else limit
        out.append(piece[:cut].strip())
        piece = piece[cut:].strip()
    if piece:
        out.append(piece)
    return out


def split_into_blocks(text: str, merge_target: int = 500, max_block: int = 1000,
                      min_block: int = 80) -> list[str]:
    """长文本 → 段落块, 粒度模拟生产入库的PDF文本块:
    空行分段(累计不足 min_block 的短段——标题行/剧本角色名——并入后段, 避免产生只有几个字的碎块);
    无空行的逐行排版(会议记录/中文逐行段落/硬换行的古腾堡文本)累计到 merge_target 即成块;
    超长单段(政府报告整篇一行)按句末标点切。块长上不超 max_block(子块是检索单元, 过长稀释向量)。"""
    blocks: list[str] = []
    buf: list[str] = []
    used = 0

    def flush() -> None:
        nonlocal used
        if buf:
            blocks.append("\n".join(buf).strip())
            buf.clear()
        used = 0

    for line in text.split("\n"):
        if not line.strip():
            if used >= min_block:
                flush()
            continue
        pieces = _sentence_pieces(line, merge_target) if len(line) > merge_target else [line.strip()]
        for piece in pieces:
            for part in _hard_cut(piece, max_block):
                if buf and (used >= merge_target or used + len(part) > max_block):
                    flush()
                buf.append(part)
                used += len(part)
    flush()
    return [b for b in blocks if b]


def assign_pages(blocks: list[str], chars_per_page: int = 3000) -> list[int]:
    """纯文本没有页码: 按累计字符数给伪页码(≈500英文词/页), 让引用定位与分桶口径保持一致。"""
    pages, page, used = [], 1, 0
    for block in blocks:
        pages.append(page)
        used += len(block)
        if used >= chars_per_page:
            page, used = page + 1, 0
    return pages


def strip_citations(text: str) -> str:
    """去掉DeepRAG答案里的 [n] / [1,2] 引用标记(界面功能, 不属于答案正文; 残留的数字会污染F1/ROUGE分词)。"""
    return _CITATION.sub("", text)


def approx_token_len(text: str) -> int:
    """近似token数(英文按词、中文按字、其余按单字符) — 仅用于按官方 max_gen 截断预测, 不计费用。"""
    return len(_TOKEN.findall(text))


def truncate_approx(text: str, max_tokens: int) -> str:
    """按近似token数截断到 max_tokens 以内(官方在生成阶段用 max_gen 封顶, 评测侧等价截断)。"""
    if approx_token_len(text) <= max_tokens:
        return text
    out: list[str] = []
    for match in _TOKEN.finditer(text):
        if len(out) >= max_tokens:
            break
        out.append(match.group(0))
    return " ".join(out).strip()
