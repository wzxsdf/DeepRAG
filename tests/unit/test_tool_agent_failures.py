# 工具Agent模型调用上限回归(#10) — 全部离线(假模型/monkeypatch模块缝), 不调用模型服务:
# 模型持续请求工具时, 在配置的上限处停止并给出明确回答, 而不是跑到递归上限(~2,500次调用)后报错(HTTP 500)。
# A model that keeps asking for tools stops at the configured limit with an explicit answer,
# instead of running to the recursion limit (~2,500 model calls) and raising (HTTP 500).

import asyncio

import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from pydantic import ValidationError

# 默认上限, 与实现无关地写在这里 / The default limit, stated here independently of the fix.
DEFAULT_LIMIT = 20
# 修复前会一直调用下去; 超过这个次数就判定为没有上限 / Without a limit the agent would keep going.
NO_LIMIT_AFTER = 60


def _run(coro):
    return asyncio.run(coro)


class StuckModel(BaseChatModel):
    """每次都请求 time_tool(无外部依赖), 从不给出最终回答 / Always asks for time_tool, never answers."""

    calls: int = 0

    @property
    def _llm_type(self):
        return "stuck-model"

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        self.calls += 1
        if self.calls > NO_LIMIT_AFTER:
            raise AssertionError(f"still calling tools after {NO_LIMIT_AFTER} model calls")
        call = {"name": "time_tool", "args": {}, "id": f"call_{self.calls}", "type": "tool_call"}
        return ChatResult(
            generations=[ChatGeneration(message=AIMessage(content="", tool_calls=[call]))]
        )


@pytest.fixture
def stuck_agent(monkeypatch):
    import src.agents.builders as builders
    from src.agents.react_agent import run_react_agent

    model = StuckModel()

    class Gateway:
        def chat_model(self, purpose):
            return model

    monkeypatch.setattr(builders, "get_gateway", lambda: Gateway())
    builders.clear_agent_cache()

    def ask(question):
        return _run(run_react_agent(None, question))

    yield model, ask
    builders.clear_agent_cache()


def test_a_model_stuck_calling_tools_stops_at_the_default_limit(stuck_agent):
    model, ask = stuck_agent
    result = ask("现在几点?")
    assert model.calls == DEFAULT_LIMIT
    # 用户看到的是"超过上限"的说明 / The user is told the step limit was reached.
    assert "上限" in result["generation"]


def test_the_limit_comes_from_settings(stuck_agent, monkeypatch):
    import src.core.config as config

    monkeypatch.setattr(config, "_settings", config.Settings(react_agent_max_model_calls=3))
    model, ask = stuck_agent
    result = ask("现在几点?")
    assert model.calls == 3
    assert "上限" in result["generation"]


@pytest.mark.parametrize("limit", [0, -1])
def test_a_limit_below_one_is_rejected(limit):
    from src.core.config import Settings

    with pytest.raises(ValidationError):
        Settings(react_agent_max_model_calls=limit)
