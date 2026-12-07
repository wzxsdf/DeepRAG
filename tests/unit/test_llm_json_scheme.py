# chat_json 方案探测缓存(20261208)回归 — 首次成功后固定方案, 避免每次调用串行探测
# structured→json_object→plain 三套方案(旧实现每层失败都是一次新API调用, 叠max_retries
# 端点不支持时最坏3×3=9次端点往返; grader/verifier/plan每问都走chat_json)。
# 全部离线: FakeGateway/FakeModel 注入, 不触真实端点。

import asyncio
import importlib

import pytest

# 注意: 不能 `from src.core.llm import chat` — 包 __init__ 把 chat 重导出为函数, 遮蔽了子模块名;
# importlib.import_module 才能拿到真正的 chat.py 模块(方案缓存 _json_scheme_cache 挂在它上面)。
llm_chat_mod = importlib.import_module("src.core.llm.chat")


def _run(coro):
    return asyncio.run(coro)


class FakeMsg:
    def __init__(self, content):
        self.content = content


class FakeModel:
    """计数打桩: bind支持/不支持可切, structured恒不支持; ainvoke计数覆盖两条路径。"""

    def __init__(self, bind_supported=True, content='{"ok": true}'):
        self.bind_supported = bind_supported
        self.content = content
        self.bind_calls = 0
        self.ainvoke_calls = 0
        self.structured_calls = 0

    def bind(self, **kw):
        self.bind_calls += 1
        if not self.bind_supported:
            raise RuntimeError("response_format unsupported")
        return self

    async def ainvoke(self, messages, **kw):
        self.ainvoke_calls += 1
        return FakeMsg(self.content)

    def with_structured_output(self, schema):
        self.structured_calls += 1
        raise RuntimeError("structured output unsupported")


class FakeGateway:
    def __init__(self, model):
        self._model = model

    def chat_model(self, purpose):
        return self._model


@pytest.fixture(autouse=True)
def _reset_scheme_cache():
    llm_chat_mod._reset_json_scheme_cache()
    yield
    llm_chat_mod._reset_json_scheme_cache()


def _patch_gateway(monkeypatch, model):
    # 用对象形式打桩: 字符串形式 "src.core.llm.chat.get_gateway" 会被包级重导出遮蔽
    # (pytest 从包根逐级 getattr, 拿到的是 chat 函数而非模块)。
    monkeypatch.setattr(llm_chat_mod, "get_gateway", lambda: FakeGateway(model))


def test_json_object_success_is_cached(monkeypatch):
    """json_object可用: 两次调用各一次API, 不重复探测。"""
    m = FakeModel(bind_supported=True)
    _patch_gateway(monkeypatch, m)
    assert _run(llm_chat_mod.chat_json([{"role": "user", "content": "x"}])) == {"ok": True}
    assert _run(llm_chat_mod.chat_json([{"role": "user", "content": "x"}])) == {"ok": True}
    assert m.ainvoke_calls == 2
    assert llm_chat_mod._json_scheme_cache.get("fast") == "json_object"


def test_unsupported_bind_probes_once_then_caches_plain(monkeypatch):
    """bind不支持(端点无json_object): 首次探测后缓存plain, 后续不再碰bind —
    旧实现每次调用都会重新试bind(每次1次异常+2次model级重试)。"""
    m = FakeModel(bind_supported=False)
    _patch_gateway(monkeypatch, m)
    assert _run(llm_chat_mod.chat_json([{"role": "user", "content": "x"}])) == {"ok": True}
    assert m.bind_calls == 1
    assert _run(llm_chat_mod.chat_json([{"role": "user", "content": "x"}])) == {"ok": True}
    assert m.bind_calls == 1
    assert m.ainvoke_calls == 2
    assert llm_chat_mod._json_scheme_cache.get("fast") == "plain"


def test_cached_scheme_failure_falls_back_and_recaches(monkeypatch):
    """端点行为变化(bind开始抛错): 缓存的json_object失效→回落plain并重缓存。"""
    m = FakeModel(bind_supported=True)
    _patch_gateway(monkeypatch, m)
    _run(llm_chat_mod.chat_json([{"role": "user", "content": "x"}]))
    assert llm_chat_mod._json_scheme_cache.get("fast") == "json_object"
    m.bind_supported = False
    assert _run(llm_chat_mod.chat_json([{"role": "user", "content": "x"}])) == {"ok": True}
    assert llm_chat_mod._json_scheme_cache.get("fast") == "plain"


def test_schema_path_prefers_structured_but_falls_back(monkeypatch):
    """带schema: structured不可用→json_object; 缓存按purpose记, 后续无schema调用也受益。"""
    m = FakeModel(bind_supported=True)
    _patch_gateway(monkeypatch, m)
    schema = {"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"]}
    assert _run(llm_chat_mod.chat_json([{"role": "user", "content": "x"}], schema=schema)) == {"ok": True}
    assert m.structured_calls == 1          # structured探测失败不缓存
    assert llm_chat_mod._json_scheme_cache.get("fast") == "json_object"
    # 无schema调用直接命中缓存
    assert _run(llm_chat_mod.chat_json([{"role": "user", "content": "x"}])) == {"ok": True}
    assert m.structured_calls == 1


def test_all_schemes_fail_returns_error_dict(monkeypatch):
    class BoomModel(FakeModel):
        async def ainvoke(self, messages, **kw):
            raise RuntimeError("endpoint down")

    m = BoomModel(bind_supported=False)
    _patch_gateway(monkeypatch, m)
    r = _run(llm_chat_mod.chat_json([{"role": "user", "content": "x"}]))
    assert "error" in r  # error-as-data契约保持(调用方嗅探"error"键的现行为不变)
