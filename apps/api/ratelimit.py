# ponytail: 登录/注册限流(20261204) — 进程内滑动窗口, 单实例语义足够(API当前单进程部署);
# 多实例部署时需换Redis实现(接口不变, 换计数后端即可)。
# 口径: 登录只数"失败"(check不计数→失败record→成功reset), 注册按请求计数(每次都record)。

import threading
import time

from fastapi import HTTPException, Request

from src.core.config import get_settings


def _now() -> float:
    """时间源独立成函数(单测可注入假时钟)."""
    return time.monotonic()


class SlidingWindowLimiter:
    """滑动窗口计数器: 窗口内事件数达上限→check返回False. check不计数, record才计数."""

    def __init__(self, max_events: int, window_seconds: int):
        self.max_events = max_events
        self.window_seconds = window_seconds
        self._events: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    def _prune(self, key: str, now: float):
        cutoff = now - self.window_seconds
        self._events[key] = [t for t in self._events.get(key, []) if t > cutoff]

    def check(self, key: str) -> bool:
        """窗口内已达上限→False(调用方应拒绝)."""
        now = _now()
        with self._lock:
            self._prune(key, now)
            return len(self._events.get(key, [])) < self.max_events

    def record(self, key: str):
        with self._lock:
            self._events.setdefault(key, []).append(_now())

    def reset(self, key: str):
        """成功后清零(登录成功即重置失败计数)."""
        with self._lock:
            self._events.pop(key, None)


_login_limiter: SlidingWindowLimiter | None = None
_register_limiter: SlidingWindowLimiter | None = None


def get_login_limiter() -> SlidingWindowLimiter:
    """登录失败限流器(懒建, 阈值经Settings可配)."""
    global _login_limiter
    if _login_limiter is None:
        s = get_settings()
        _login_limiter = SlidingWindowLimiter(s.auth_login_max_fails, s.auth_login_window_seconds)
    return _login_limiter


def get_register_limiter() -> SlidingWindowLimiter:
    """注册请求限流器(懒建, 按IP计)."""
    global _register_limiter
    if _register_limiter is None:
        s = get_settings()
        _register_limiter = SlidingWindowLimiter(s.auth_register_max_per_hour, 3600)
    return _register_limiter


def client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def enforce_login_rate(request: Request, email: str) -> str:
    """登录前检查(邮箱,IP)失败计数, 超限429. 返回计数key供失败record/成功reset."""
    limiter = get_login_limiter()
    key = f"{email.strip().lower()}|{client_ip(request)}"
    if not limiter.check(key):
        raise HTTPException(429, "登录尝试过于频繁，请稍后再试")
    return key


def record_login_failure(key: str):
    get_login_limiter().record(key)


def reset_login(key: str):
    get_login_limiter().reset(key)


def enforce_register_rate(request: Request):
    """注册前检查该IP请求配额, 超限429(每次注册请求都计数)."""
    limiter = get_register_limiter()
    key = client_ip(request)
    if not limiter.check(key):
        raise HTTPException(429, "注册请求过于频繁，请稍后再试")
    limiter.record(key)
