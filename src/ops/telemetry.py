"""Minimal in-process runtime telemetry for the admin observability endpoint.

Single API process only (v1.1 runs one uvicorn worker): request counts by status
class, HTTP and chat-model latency percentiles, model errors per purpose, and
SSE stream completion/abort counts.  No per-user data is stored here.
"""

from __future__ import annotations

import threading
import time
from collections import deque

_MAX_SAMPLES = 2000

_lock = threading.Lock()
_started_at = time.time()
_http_total = 0
_http_status: dict[str, int] = {"2xx": 0, "3xx": 0, "4xx": 0, "5xx": 0, "other": 0}
_http_ms: deque[float] = deque(maxlen=_MAX_SAMPLES)
_model_total = 0
_model_errors = 0
_model_ms: deque[float] = deque(maxlen=_MAX_SAMPLES)
_model_by_purpose: dict[str, dict[str, int]] = {}
_model_inflight: dict[str, tuple[str, float]] = {}
_sse_completed = 0
_sse_aborted = 0


def reset() -> None:
    """Testing helper: clear counters and in-flight timers."""
    global _started_at, _http_total, _model_total, _model_errors, _sse_completed, _sse_aborted
    with _lock:
        _started_at = time.time()
        _http_total = 0
        _http_ms.clear()
        for k in _http_status:
            _http_status[k] = 0
        _model_total = 0
        _model_errors = 0
        _model_ms.clear()
        _model_by_purpose.clear()
        _model_inflight.clear()
        _sse_completed = 0
        _sse_aborted = 0


def _status_bucket(code: int) -> str:
    if 200 <= code < 300:
        return "2xx"
    if 300 <= code < 400:
        return "3xx"
    if 400 <= code < 500:
        return "4xx"
    if 500 <= code < 600:
        return "5xx"
    return "other"


def record_http(status_code: int, duration_ms: float) -> None:
    global _http_total
    bucket = _status_bucket(int(status_code))
    with _lock:
        _http_total += 1
        _http_status[bucket] += 1
        _http_ms.append(max(0.0, float(duration_ms)))


def model_call_start(run_id: str, purpose: str) -> None:
    with _lock:
        _model_inflight[str(run_id)] = (purpose, time.monotonic())


def model_call_end(run_id: str, *, success: bool, purpose: str | None = None) -> None:
    global _model_total, _model_errors
    key = str(run_id)
    with _lock:
        entry = _model_inflight.pop(key, None)
        elapsed = (time.monotonic() - entry[1]) * 1000 if entry else 0.0
        p = purpose or (entry[0] if entry else "unknown")
        _model_total += 1
        if not success:
            _model_errors += 1
        _model_ms.append(max(0.0, elapsed))
        slot = _model_by_purpose.setdefault(p, {"calls": 0, "errors": 0})
        slot["calls"] += 1
        if not success:
            slot["errors"] += 1


def record_sse(completed: bool) -> None:
    global _sse_completed, _sse_aborted
    with _lock:
        if completed:
            _sse_completed += 1
        else:
            _sse_aborted += 1


def _percentile(values: list[float], p: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round((p / 100.0) * (len(ordered) - 1)))))
    return round(ordered[idx], 2)


def _latency(values: list[float]) -> dict:
    return {
        "count": len(values),
        "p50_ms": _percentile(values, 50),
        "p95_ms": _percentile(values, 95),
        "p99_ms": _percentile(values, 99),
        "max_ms": round(max(values), 2) if values else None,
    }


def snapshot() -> dict:
    with _lock:
        http_ms = list(_http_ms)
        model_ms = list(_model_ms)
        return {
            "process_started_at": _started_at,
            "http": {
                "requests_total": _http_total,
                "by_status": dict(_http_status),
                "latency": _latency(http_ms),
            },
            "model": {
                "calls_total": _model_total,
                "errors_total": _model_errors,
                "in_flight": len(_model_inflight),
                "by_purpose": {k: dict(v) for k, v in _model_by_purpose.items()},
                "latency": _latency(model_ms),
            },
            "sse": {"completed": _sse_completed, "aborted_or_failed": _sse_aborted},
            "note": "in-process counters since API start; reset on restart; no per-user data",
        }
