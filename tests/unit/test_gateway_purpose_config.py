# ModelGateway purpose 级配置贯通(20261208)回归 — 温度按 purpose 可配, 默认全 0 = 旧全局固定 0 行为。
# 离线: init_chat_model 打桩只捕获构造 kwargs, 不实际调用端点。

from src.core.config import Settings
from src.core.llm.gateway import ModelGateway


def _capture_init_kwargs(monkeypatch):
    captured = []

    def fake_init_chat_model(model_str, **kwargs):
        captured.append((model_str, kwargs))
        return object()  # 仅验证构造参数, 不产生真实连接

    monkeypatch.setattr("src.core.llm.gateway.init_chat_model", fake_init_chat_model)
    return captured


def test_purpose_temperatures_default_all_zero(monkeypatch):
    """默认全 0: 与旧全局固定 temperature=0 行为完全一致(零行为变化)。"""
    captured = _capture_init_kwargs(monkeypatch)
    gw = ModelGateway(Settings(_env_file=None))
    for p in ("generate", "fast", "reason", "judge"):
        gw.chat_model(p)
    assert len(captured) == 4
    assert all(kw["temperature"] == 0.0 for _, kw in captured), "默认必须保持全 0"
    assert all(kw["max_retries"] == 2 and kw["request_timeout"] == 120 for _, kw in captured)


def test_purpose_temperature_configurable(monkeypatch):
    """env 可配: generate/fast 按 purpose 生效, judge 不接温度(评测必须确定性, 恒 0)。"""
    captured = _capture_init_kwargs(monkeypatch)
    s = Settings(_env_file=None, chat_temperature_generate=0.3, chat_temperature_fast=0.5)
    gw = ModelGateway(s)
    for p in ("generate", "fast", "judge"):
        gw.chat_model(p)
    by_order = {p: kw for (p, (m, kw)) in zip(("generate", "fast", "judge"), captured)}
    assert by_order["generate"]["temperature"] == 0.3
    assert by_order["fast"]["temperature"] == 0.5
    assert by_order["judge"]["temperature"] == 0.0, "judge 链路必须保持确定性"


def test_purpose_temperature_reason_wired(monkeypatch):
    """reason(plan 规划)同样贯通。"""
    captured = _capture_init_kwargs(monkeypatch)
    gw = ModelGateway(Settings(_env_file=None, chat_temperature_reason=0.7))
    gw.chat_model("reason")
    assert captured[0][1]["temperature"] == 0.7
