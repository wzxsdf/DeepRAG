# FIX-03: worker域错误独立模块 — ingestion_core与runner都要用, 放runner里会循环import.

class LeaseLostError(Exception):
    """租约已被其他worker接管(心跳续租0行/发布权校验失败/写中途abort检查命中) — 当前处理必须立即中止,
    且绝不能清理/覆盖数据(新owner可能已在同一任务上工作)."""
