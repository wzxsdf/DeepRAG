# ponytail: Agent中间件层 - 工具调用审计(结构化日志+敏感参数脱敏)
# 20261208清理: 删除从未挂载的StreamingLogMiddleware(死代码, 且其_events列表若挂载会无限增长);
# ToolAuditMiddleware去掉进程级累计计数器——实例挂在全局单例agent上, call_count是跨请求累计值,
# 日志语义误导(单次对话看到call_count=142), 审计价值在"调了什么工具+什么参数", 不在累计次数。

from typing import Any, Dict, Optional

from langchain.agents.middleware import AgentMiddleware

from src.core.logging import log


class ToolAuditMiddleware(AgentMiddleware):
    """工具调用审计中间件 - after_model hook。

    功能：
    - 记录每次工具调用的详细信息(工具名+脱敏参数)
    - 支持结构化日志输出
    - langfuse 调用级 trace 由 ModelGateway 的 callback 覆盖, 此处不重复接入

    Examples:
        >>> middleware = ToolAuditMiddleware()
        >>> agent = create_agent(..., middleware=[middleware])
    """

    def __init__(self, enable_detailed_logging: bool = True):
        """初始化工具审计中间件。

        Args:
            enable_detailed_logging: 是否启用详细参数记录
        """
        super().__init__()
        self.enable_detailed_logging = enable_detailed_logging

    def after_model(self, state: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """after_model hook: 审计LLM发起的每次工具调用。

        Args:
            state: 当前Agent状态，包含messages等信息

        Returns:
            Optional[Dict]: 修改后的状态(通常返回None不修改状态)
        """
        messages = state.get("messages") or []
        if not messages:
            return None

        last_message = messages[-1] if messages else None
        if not last_message:
            return None

        # 检查是否有工具调用
        tool_calls = getattr(last_message, "tool_calls", None) or []
        for tool_call in tool_calls:
            self._audit_tool_call(tool_call)

        return None

    def _audit_tool_call(self, tool_call: Dict[str, Any]) -> None:
        """审计单次工具调用。

        Args:
            tool_call: 工具调用信息，包含name、args等字段
        """
        tool_name = tool_call.get("name", "unknown")
        tool_args = tool_call.get("args", {})

        # 结构化日志记录
        log.info(
            "tool_call",
            tool=tool_name,
            args_count=len(tool_args),
            args=self._sanitize_args(tool_args) if self.enable_detailed_logging else {}
        )

    def _sanitize_args(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """清理敏感参数，避免记录敏感信息。

        Args:
            args: 原始参数字典

        Returns:
            dict: 脱敏后的参数字典
        """
        sensitive_keys = {"password", "token", "api_key", "secret"}
        sanitized = {}

        for key, value in args.items():
            if key.lower() in sensitive_keys:
                sanitized[key] = "***REDACTED***"
            elif isinstance(value, str) and len(value) > 100:
                sanitized[key] = f"{value[:100]}..."
            else:
                sanitized[key] = value

        return sanitized


__all__ = ["ToolAuditMiddleware"]
