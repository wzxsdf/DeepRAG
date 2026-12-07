# 短期记忆治理(默认开启的线上路径, src/core/lifespan.py 装配) — 离线回归
# 用例搬运自 src/memory/short_term.py 尾部 __main__ 自检(窗口/摘要/降级三路径),
# 补单例注入/摘要截断/None历史; 不依赖外部服务(假摘要器注入)。

import asyncio

from src.memory.short_term import (
    MemoryConfig,
    ShortTermMemoryManager,
    get_short_term_manager,
    set_short_term_manager,
)


def _run(coro):
    return asyncio.run(coro)


async def _noop_summarizer(text: str) -> str:
    return "【测试摘要】用户偏好Python简洁风格"


def _hist(n=10, answer_chars=100):
    return [{"question": f"问题{i}", "answer": "答" * answer_chars} for i in range(n)]


def test_passthrough_within_budget():
    """未超预算直通: 不压缩, 近期=全部。"""
    m = ShortTermMemoryManager(MemoryConfig(max_context_tokens=99999), _noop_summarizer)
    r = _run(m.manage(_hist(10)))
    assert not r.compressed
    assert len(r.recent_turns) == 10
    assert r.summary is None
    assert r.original_count == 10


def test_summary_plus_window_over_budget():
    """超预算: 旧历史摘要置首 + 近期 keep_recent_turns 轮原文。"""
    m = ShortTermMemoryManager(MemoryConfig(max_context_tokens=200, keep_recent_turns=3), _noop_summarizer)
    r = _run(m.manage(_hist(10)))
    assert r.compressed and r.summary and len(r.recent_turns) == 3
    out = r.to_history_list()
    assert out[0]["question"] == "(历史摘要)"
    # 摘要在首条, 其后是最近3轮原文(轮次顺序不乱)
    assert out[1:] == _hist(10)[-3:]


def test_window_only_when_summary_disabled():
    """禁摘要: 超预算时纯窗口硬截断, summary=None。"""
    m = ShortTermMemoryManager(
        MemoryConfig(max_context_tokens=200, keep_recent_turns=3, enable_summary=False), _noop_summarizer
    )
    r = _run(m.manage(_hist(10)))
    assert r.compressed and r.summary is None and len(r.recent_turns) == 3


def test_summarizer_failure_degrades_to_window():
    """摘要器抛异常: 降级纯窗口, 不崩不阻塞。"""
    async def _bad_summarizer(text: str) -> str:
        raise RuntimeError("模拟失败")

    m = ShortTermMemoryManager(MemoryConfig(max_context_tokens=200, keep_recent_turns=3), _bad_summarizer)
    r = _run(m.manage(_hist(10)))
    assert r.compressed and r.summary is None and len(r.recent_turns) == 3


def test_empty_and_none_history():
    """空历史/None 直通且不报错。"""
    m = ShortTermMemoryManager(MemoryConfig(max_context_tokens=10), _noop_summarizer)
    for empty in ([], None):
        r = _run(m.manage(empty))
        assert r.recent_turns == [] and not r.compressed


def test_disabled_config_passes_everything_through():
    """总开关关闭: 即使超预算也直通(兼容旧行为)。"""
    m = ShortTermMemoryManager(
        MemoryConfig(enabled=False, max_context_tokens=10, keep_recent_turns=1), _noop_summarizer
    )
    r = _run(m.manage(_hist(10)))
    assert not r.compressed and len(r.recent_turns) == 10


def test_summary_truncated_to_configured_max_chars():
    """超长摘要按 summary_max_chars 截断, token 估算受控。"""
    async def _long_summarizer(text: str) -> str:
        return "长" * 1000

    m = ShortTermMemoryManager(
        MemoryConfig(max_context_tokens=100, keep_recent_turns=2, summary_max_chars=50), _long_summarizer
    )
    r = _run(m.manage(_hist(6)))
    assert r.summary is not None and len(r.summary) == 50


def test_singleton_get_and_set():
    """lifespan 注入覆盖单例; get 无参复用已注入实例。"""
    injected = ShortTermMemoryManager(MemoryConfig(max_context_tokens=1), _noop_summarizer)
    set_short_term_manager(injected)
    assert get_short_term_manager() is injected
    # 显式传 config 时重建
    rebuilt = get_short_term_manager(MemoryConfig(max_context_tokens=2), _noop_summarizer)
    assert rebuilt is not injected and rebuilt.config.max_context_tokens == 2
    # 还原为未注入状态, 不影响其他用例/生产(lifespan 启动时会再次注入)
    set_short_term_manager(ShortTermMemoryManager())
