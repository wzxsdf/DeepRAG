# ponytail: LongBench 官方指标逐字移植(20261207) — 来源 THUDM/LongBench 的 LongBench/metrics.py
# (MIT License, commit 2e00731f8d)。只移植本基准用得到的问答/摘要指标; 算法请勿"优化" —
# 与官方及他人数字可比的前提是同一算法。rouge 依赖走可选 extra: pip install -e ".[bench]"。

import re
import string
from collections import Counter

import jieba


def normalize_answer(s):
    """Lower text and remove punctuation, articles and extra whitespace."""

    def remove_articles(text):
        return re.sub(r"\b(a|an|the)\b", " ", text)

    def white_space_fix(text):
        return " ".join(text.split())

    def remove_punc(text):
        exclude = set(string.punctuation)
        return "".join(ch for ch in text if ch not in exclude)

    def lower(text):
        return text.lower()

    return white_space_fix(remove_articles(remove_punc(lower(s))))


def normalize_zh_answer(s):
    """Lower text and remove punctuation, extra whitespace."""

    def white_space_fix(text):
        return "".join(text.split())

    def remove_punc(text):
        cn_punctuation = "！？｡。＂＃＄％＆＇（）＊＋，－／：；＜＝＞＠［＼］＾＿｀｛｜｝～｟｠｢｣､、〃》「」『』【】〔〕〖〗〘〙〚〛〜〝〞〟〰〾〿–—‘’‛“”„‟…‧﹏."
        all_punctuation = set(string.punctuation + cn_punctuation)
        return "".join(ch for ch in text if ch not in all_punctuation)

    def lower(text):
        return text.lower()

    return white_space_fix(remove_punc(lower(s)))


def f1_score(prediction, ground_truth, **kwargs):
    common = Counter(prediction) & Counter(ground_truth)
    num_same = sum(common.values())
    if num_same == 0:
        return 0
    precision = 1.0 * num_same / len(prediction)
    recall = 1.0 * num_same / len(ground_truth)
    f1 = (2 * precision * recall) / (precision + recall)
    return f1


def qa_f1_score(prediction, ground_truth, **kwargs):
    normalized_prediction = normalize_answer(prediction)
    normalized_ground_truth = normalize_answer(ground_truth)

    prediction_tokens = normalized_prediction.split()
    ground_truth_tokens = normalized_ground_truth.split()
    return f1_score(prediction_tokens, ground_truth_tokens)


def qa_f1_zh_score(prediction, ground_truth, **kwargs):
    prediction_tokens = list(jieba.cut(prediction, cut_all=False))
    ground_truth_tokens = list(jieba.cut(ground_truth, cut_all=False))
    prediction_tokens = [normalize_zh_answer(token) for token in prediction_tokens]
    ground_truth_tokens = [normalize_zh_answer(token) for token in ground_truth_tokens]
    prediction_tokens = [token for token in prediction_tokens if len(token) > 0]
    ground_truth_tokens = [token for token in ground_truth_tokens if len(token) > 0]
    return f1_score(prediction_tokens, ground_truth_tokens)


def _rouge():
    """官方 rouge_score 每次新建 Rouge(); 这里复用同一实例(get_scores无状态, 结果逐位一致)。
    rouge 是可选依赖, 缺失时给出装法而不是裸 ImportError。"""
    global _ROUGE
    if _ROUGE is None:
        try:
            from rouge import Rouge
        except ImportError as e:
            raise ImportError(
                "缺少 rouge 依赖(ROUGE-L 指标需要): pip install -e \".[bench]\" 或 pip install rouge") from e
        _ROUGE = Rouge()
    return _ROUGE


_ROUGE = None


def rouge_score(prediction, ground_truth, **kwargs):
    try:
        scores = _rouge().get_scores([prediction], [ground_truth], avg=True)
    except Exception:  # 官方为裸except: 空预测等输入会让库抛错, 记0分
        return 0.0
    return scores["rouge-l"]["f"]


def rouge_zh_score(prediction, ground_truth, **kwargs):
    prediction = " ".join(list(jieba.cut(prediction, cut_all=False)))
    ground_truth = " ".join(list(jieba.cut(ground_truth, cut_all=False)))
    score = rouge_score(prediction, ground_truth)
    return score


# 数据集 → 指标(与官方 eval.py 的 dataset2metric 一致, 仅含本基准支持的数据集)
METRICS = {
    "qa_f1": qa_f1_score,
    "qa_f1_zh": qa_f1_zh_score,
    "rouge": rouge_score,
    "rouge_zh": rouge_zh_score,
}
