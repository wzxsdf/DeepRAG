"""v1.1 in-process runtime telemetry for admin observability (offline)."""

def test_telemetry_snapshot_counts_latency_models_and_sse():
    from src.ops import telemetry

    telemetry.reset()
    telemetry.record_http(200, 10)
    telemetry.record_http(503, 30)
    telemetry.record_http(404, 20)
    telemetry.record_sse(True)
    telemetry.record_sse(False)
    telemetry.model_call_start("r1", "generate")
    telemetry.model_call_end("r1", success=True)
    telemetry.model_call_start("r2", "fast")
    telemetry.model_call_end("r2", success=False, purpose="fast")

    snap = telemetry.snapshot()
    assert snap["http"]["requests_total"] == 3
    assert snap["http"]["by_status"] == {"2xx": 1, "3xx": 0, "4xx": 1, "5xx": 1, "other": 0}
    assert snap["http"]["latency"]["count"] == 3
    assert snap["http"]["latency"]["p50_ms"] == 20
    assert snap["http"]["latency"]["max_ms"] == 30
    assert snap["model"]["calls_total"] == 2 and snap["model"]["errors_total"] == 1
    assert snap["model"]["by_purpose"]["generate"] == {"calls": 1, "errors": 0}
    assert snap["model"]["by_purpose"]["fast"] == {"calls": 1, "errors": 1}
    assert snap["model"]["latency"]["count"] == 2
    assert snap["sse"] == {"completed": 1, "aborted_or_failed": 1}

    telemetry.reset()
    empty = telemetry.snapshot()
    assert empty["http"]["requests_total"] == 0 and empty["model"]["calls_total"] == 0
    assert empty["http"]["latency"]["p95_ms"] is None and empty["sse"]["completed"] == 0


def test_model_usage_callback_records_latency_without_a_quota_collector():
    from src.ops import telemetry
    from src.security.usage import ModelUsageCallback

    telemetry.reset()
    cb = ModelUsageCallback("generate", "m")
    cb.on_chat_model_start(None, [], run_id="run-1")
    cb.on_llm_end(None, run_id="run-1")
    cb.on_chat_model_start(None, [], run_id="run-2")
    cb.on_llm_error(RuntimeError("boom"), run_id="run-2")
    snap = telemetry.snapshot()
    assert snap["model"]["calls_total"] == 2 and snap["model"]["errors_total"] == 1
    assert snap["model"]["by_purpose"]["generate"]["calls"] == 2
    assert snap["model"]["in_flight"] == 0
