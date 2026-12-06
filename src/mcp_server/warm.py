# ponytail: kb_ask重依赖链预热(20261206) — 后台线程导入, kb_ask按需等待.
# 实测(e2e日志): src.agents.graph + LLM客户端构造若拖到事件循环线程里首次import, 首次kb_ask在
# 入口节点前空转56s+10s; 而全塞进启动阶段在Windows宿主机要17~20s(Linux容器约5s), 会把server启动
# 拖到MCP客户端超时边缘。折中: mcp.run()之前起一个普通线程(线程内无事件循环)预热, kb_ask未就绪就等它 —
# 等待发生在工作线程, 事件循环不被阻塞(kb_list/kb_search可并发)。失败/超时不致命: kb_ask返回结构化错误。

import threading

WARM_TIMEOUT_SECONDS = 180.0


def _default_steps() -> None:
    """kb_ask首次调用需要的全部重依赖: CRAG图(langgraph/langchain链) + 三purpose的LLM客户端(只构造, 无网络)."""
    import src.agents.graph  # noqa: F401
    from src.core.llm.gateway import get_gateway
    for purpose in ("fast", "generate", "reason"):
        get_gateway().chat_model(purpose)


class Warmer:
    """一次性的后台预热器: start()起线程, ensure()等待完成."""

    def __init__(self, steps=_default_steps, timeout: float = WARM_TIMEOUT_SECONDS):
        self._steps = steps
        self._timeout = timeout
        self._done = threading.Event()
        self.error: str | None = None
        self._started = False

    def _run(self) -> None:
        try:
            self._steps()
        except Exception as e:
            from src.core.logging import log
            self.error = f"{type(e).__name__}: {e}"
            log.warning("mcp_warm_failed", error=self.error)
        finally:
            self._done.set()

    def start(self) -> None:
        if not self._started:
            self._started = True
            threading.Thread(target=self._run, name="deeprag-mcp-warm", daemon=True).start()

    async def ensure(self) -> None:
        """等预热完成(阻塞发生在工作线程); 失败或超时抛RuntimeError, 由工具层转成结构化错误文本."""
        import anyio
        self.start()
        finished = await anyio.to_thread.run_sync(self._done.wait, self._timeout)
        if not finished:
            raise RuntimeError(f"CRAG依赖链预热超时(>{self._timeout:.0f}s): 检查LLM配置后重启MCP server")
        if self.error:
            raise RuntimeError(f"CRAG依赖链预热失败: {self.error}")


_warmer = Warmer()


def start_background_warm() -> None:
    _warmer.start()


async def ensure_warm() -> None:
    await _warmer.ensure()
