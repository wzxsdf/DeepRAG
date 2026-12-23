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

    def gc(self, max_keys: int = 10000):
        """WP-06: 键总量防护 — 空键清理, 超过max_keys时激进收缩(防内存无界增长)."""
        now = _now()
        with self._lock:
            if len(self._events) > max_keys:
                for k in list(self._events.keys()):
                    self._prune(k, now)
                    if not self._events[k]:
                        self._events.pop(k, None)
            # 即便未超限, 也顺手清空键(窗口滚过后空列表不留)
            if len(self._events) > 0 and len(self._events) % 1000 == 0:
                for k in list(self._events.keys()):
                    if not self._events[k]:
                        self._events.pop(k, None)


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


# ---------- WP-06: 查询频率/日预算(每用户, 进程内; 1.0单实例语义) ----------

_query_rate_limiter: SlidingWindowLimiter | None = None
_query_daily: "DailyBudget | None" = None


class DailyBudget:
    """按自然日(UTC)计数的用户配额: 超限拒绝; 日切换整体清零(内存有界=活跃用户数)."""

    def __init__(self, max_per_day: int):
        self.max_per_day = max_per_day
        self._counts: dict[str, int] = {}
        self._day: str = ""
        self._lock = threading.Lock()

    def _today(self) -> str:
        import time as _t
        return _t.strftime("%Y%m%d", _t.gmtime())

    def check_and_record(self, key: str) -> tuple[bool, int]:
        """返回(是否放行, 已用次数). 放行即计数; 拒绝不计数."""
        with self._lock:
            today = self._today()
            if today != self._day:  # 日切换: 全量清零(旧日计数不再有意义)
                self._counts.clear()
                self._day = today
            used = self._counts.get(key, 0)
            if self.max_per_day > 0 and used >= self.max_per_day:
                return False, used
            self._counts[key] = used + 1
            return True, used + 1

    def used(self, key: str) -> int:
        with self._lock:
            if self._today() != self._day:
                return 0
            return self._counts.get(key, 0)


def get_query_rate_limiter() -> SlidingWindowLimiter:
    global _query_rate_limiter
    if _query_rate_limiter is None:
        s = get_settings()
        _query_rate_limiter = SlidingWindowLimiter(s.query_rate_per_minute or 10**9, 60)
    return _query_rate_limiter


def get_query_daily_budget() -> "DailyBudget":
    global _query_daily
    if _query_daily is None:
        s = get_settings()
        _query_daily = DailyBudget(s.query_daily_budget)
    return _query_daily


def enforce_query_quota(user_id: str) -> None:
    """每用户查询频率+日预算(每次完整查询计一次, 流式/非流式同口径). 超限429带Retry-After."""

    limiter = get_query_rate_limiter()
    if not limiter.check(user_id):
        raise HTTPException(429, "查询过于频繁，请稍后再试",
                            headers={"Retry-After": "60"})
    limiter.record(user_id)
    limiter.gc()
    ok, used = get_query_daily_budget().check_and_record(user_id)
    if not ok:
        # 日预算耗尽: 撤回本次频率计数不必要(次日清零), 明确提示即可
        raise HTTPException(429, "今日查询额度已用完，请明天再来",
                            headers={"Retry-After": str(max(60, 86400))})
