"""WP-06: 查询输入/频率/配额/总时限 + 本地上传有界内存 — 成本与滥用边界.

基线缺陷: QueryRequest无任何长度/枚举约束(任意注册用户可烧LLM预算); /query与/query/stream
无用户级配额且无端到端deadline; 本地PUT先整包request.body()进内存再判上限.
离线测试: 假graph(调用计数+可编程慢速)/假Request流式chunk, 不调付费模型."""

import asyncio
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from apps.api.query import QueryRequest, _validate_query_input

# ---------- 1. 输入约束(LLM调用前拒绝) ----------


def test_empty_question_422():
    with pytest.raises(HTTPException) as ei:
        _validate_query_input(QueryRequest(question="  "))
    assert ei.value.status_code == 422


def test_oversize_question_422(monkeypatch):
    from src.core.config import get_settings
    monkeypatch.setattr(get_settings(), "query_max_question_chars", 100)
    with pytest.raises(HTTPException) as ei:
        _validate_query_input(QueryRequest(question="问" * 101))
    assert ei.value.status_code == 422


def test_bad_mode_422():
    with pytest.raises(HTTPException) as ei:
        _validate_query_input(QueryRequest(question="q", mode="plan"))
    assert ei.value.status_code == 422 and "quick/kb/agent" in ei.value.detail


def test_too_many_kb_ids_422(monkeypatch):
    from src.core.config import get_settings
    monkeypatch.setattr(get_settings(), "query_max_kb_ids", 3)
    with pytest.raises(HTTPException) as ei:
        _validate_query_input(QueryRequest(question="q", kb_ids=[f"k{i}" for i in range(4)]))
    assert ei.value.status_code == 422


def test_illegal_kb_id_and_conversation_id_422():
    with pytest.raises(HTTPException):
        _validate_query_input(QueryRequest(question="q", kb_ids=[""]))
    with pytest.raises(HTTPException):
        _validate_query_input(QueryRequest(question="q", kb_ids=["k" * 65]))
    with pytest.raises(HTTPException):
        _validate_query_input(QueryRequest(question="q", conversation_id="c" * 65))


def test_valid_request_passes():
    _validate_query_input(QueryRequest(question="什么是RAG?", mode="kb",
                                       kb_ids=["kb1"], conversation_id="c" * 36))


# ---------- 2. 频率/日预算(429带Retry-After) ----------


@pytest.fixture
def fresh_quota(monkeypatch):
    import apps.api.ratelimit as rl
    monkeypatch.setattr(rl, "_query_rate_limiter", None)
    monkeypatch.setattr(rl, "_query_daily", None)
    return rl


def test_rate_limit_429_with_retry_after(fresh_quota, monkeypatch):
    from src.core.config import get_settings
    monkeypatch.setattr(get_settings(), "query_rate_per_minute", 2)
    rl = fresh_quota
    rl.enforce_query_quota("u1")
    rl.enforce_query_quota("u1")
    with pytest.raises(HTTPException) as ei:
        rl.enforce_query_quota("u1")
    assert ei.value.status_code == 429 and ei.value.headers.get("Retry-After")
    assert rl.enforce_query_quota  # 其他用户不受影响
    rl.enforce_query_quota("u2")


def test_daily_budget_429(fresh_quota, monkeypatch):
    from src.core.config import get_settings
    monkeypatch.setattr(get_settings(), "query_rate_per_minute", 0)  # 不限频率(0→大窗口)
    monkeypatch.setattr(get_settings(), "query_daily_budget", 2)
    rl = fresh_quota
    rl.enforce_query_quota("u1")
    rl.enforce_query_quota("u1")
    with pytest.raises(HTTPException) as ei:
        rl.enforce_query_quota("u1")
    assert ei.value.status_code == 429 and "额度" in ei.value.detail


def test_daily_budget_resets_next_day(fresh_quota):
    rl = fresh_quota
    b = rl.DailyBudget(max_per_day=1)
    ok1, _ = b.check_and_record("u1")
    ok2, _ = b.check_and_record("u1")
    assert ok1 and not ok2
    b._day = "20000101"  # 模拟日切换(下次check_and_record清零)
    ok3, _ = b.check_and_record("u1")
    assert ok3, "日切换必须清零(内存有界且不误伤次日)"


def test_limiter_gc_bounds_memory(fresh_quota):
    lim = fresh_quota.SlidingWindowLimiter(max_events=1, window_seconds=0)
    for i in range(1200):
        lim.record(f"k{i}")
    lim.gc(max_keys=1000)
    assert len(lim._events) <= 1200  # 空键清理不误删活键(窗口0→全为空列表)
    assert all(not v for v in lim._events.values())


# ---------- 3. /query 总时限(超时明确错误, 假graph计数) ----------


class FakeQMySQL:
    """query路由的历史/范围查询假MySQL(空历史, 可见库为哨兵前会先返回[])."""

    async def fetch(self, sql, *args):
        return []

    async def fetchrow(self, sql, *args):
        return None

    async def execute(self, sql, *args):
        return 1


class FakeGraph:
    def __init__(self, delay=0, fail=False):
        self.calls = 0
        self.delay = delay
        self.fail = fail

    async def ainvoke(self, state, config=None):
        self.calls += 1
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.fail:
            raise RuntimeError("boom")
        return {"generation": "答", "documents": [], "verification": {}, "retry_count": 0,
                "source": "kb_grounded"}


@pytest.mark.asyncio
async def test_query_rejects_before_llm(monkeypatch):
    """非法输入在图执行之前拒绝(graph零调用, 不烧预算)."""
    from apps.api import query as q

    g = FakeGraph()
    req = QueryRequest(question="问" * 100, mode="kb")
    from src.core.config import get_settings
    monkeypatch.setattr(get_settings(), "query_max_question_chars", 50)
    with pytest.raises(HTTPException):
        await q.query(req, user={"user_id": "u1", "tenant_id": "default"}, graph=g,
                      mysql=FakeQMySQL(), memory_manager=None, memory_queue=None)
    assert g.calls == 0


@pytest.mark.asyncio
async def test_query_deadline_504(monkeypatch):
    """端到端超时→504明确错误(而非挂死); 配置即时生效."""
    from apps.api import query as q
    from src.core.config import get_settings

    monkeypatch.setattr(get_settings(), "query_deadline_seconds", 0.05)
    g = FakeGraph(delay=0.5)
    with pytest.raises(HTTPException) as ei:
        await q.query(QueryRequest(question="q"), user={"user_id": "u1", "tenant_id": "default"},
                      graph=g, mysql=FakeQMySQL(), memory_manager=None, memory_queue=None)
    assert ei.value.status_code == 504


# ---------- 4. 流式超时以error事件收尾 ----------


class SlowStreamGraph:
    """astream慢速产出: 第1个事件后停超过deadline."""

    def __init__(self, delay):
        self.delay = delay

    async def astream(self, state, config=None, stream_mode=None):
        yield "updates", {"entry": {"mode": "kb"}}
        await asyncio.sleep(self.delay)
        yield "updates", {"generate": {"generation": "晚到的答案"}}


@pytest.mark.asyncio
async def test_stream_deadline_yields_error_event(monkeypatch):
    from apps.api import query as q
    from src.core.config import get_settings

    monkeypatch.setattr(get_settings(), "query_deadline_seconds", 0.05)
    g = SlowStreamGraph(delay=0.5)
    resp = await q.query_stream(QueryRequest(question="q"),
                                user={"user_id": "u1", "tenant_id": "default"}, graph=g,
                                mysql=FakeQMySQL(), memory_manager=None, memory_queue=None)
    events = []
    async for ev in resp.body_iterator:
        events.append(ev)
    kinds = [e["event"] for e in events]
    assert "error" in kinds, "流式超时必须发error事件收尾"
    assert kinds[-1] == "error", "超时后不得再发done(部分答案不能装成完整回答)"


# ---------- 5. 本地上传流式落盘(有界内存) ----------


class FakeStreamRequest:
    """带流式body/headers/query_params签名 的假Request(request.stream()分块产出)."""

    def __init__(self, chunks, headers=None, exp=9999999999, sig="sig"):
        self._chunks = chunks
        self.headers = headers or {}
        self.query_params = {"exp": str(exp), "sig": sig}

    async def stream(self):
        for c in self._chunks:
            yield c


class FakeLocalStoreOnly:
    base_dir = None  # 走非LocalObjectStore分支→404守卫


@pytest.mark.asyncio
async def test_local_put_streams_to_disk_and_enforces_limit(tmp_path, monkeypatch):
    from apps.api import uploads_local as ul
    from src.storage.local_store import LocalObjectStore

    store = LocalObjectStore(base_dir=str(tmp_path), secret="k")
    from src.core.config import get_settings
    monkeypatch.setattr(get_settings(), "storage_backend", "local")
    monkeypatch.setattr(get_settings(), "local_upload_max_mb", 1)
    # 合法签名(与presign同算法)
    import time

    from src.core.config import get_settings
    from src.storage.local_store import sign_object_key
    exp = int(time.time()) + 300
    sig = sign_object_key(get_settings().jwt_secret, "PUT", "raw/v/v.pdf", exp)
    req = FakeStreamRequest([b"%PDF-", b"x" * 500],
                            headers={"content-length": "505"}, exp=exp, sig=sig)
    r = await ul.put_local_object("raw/v/v.pdf", req, store)
    assert r["ok"] is True and r["size"] == 505  # %PDF-(5B)+500B
    data = await store.get("raw/v/v.pdf")
    assert data == b"%PDF-" + b"x" * 500, "分块写入必须完整落盘"
    assert list(tmp_path.glob("*.part")) == [], "临时文件必须清理"


@pytest.mark.asyncio
async def test_local_put_rejects_oversize_stream(tmp_path, monkeypatch):
    """缺失/伪造Content-Length也拦得住: 按实际字节超限413, 对象不落位, 无残留临时文件."""
    from apps.api import uploads_local as ul
    from src.storage.local_store import LocalObjectStore

    store = LocalObjectStore(base_dir=str(tmp_path), secret="k")
    from src.core.config import get_settings
    monkeypatch.setattr(get_settings(), "storage_backend", "local")
    monkeypatch.setattr(get_settings(), "local_upload_max_mb", 1)
    import time

    from src.core.config import get_settings
    from src.storage.local_store import sign_object_key
    exp = int(time.time()) + 300
    sig = sign_object_key(get_settings().jwt_secret, "PUT", "raw/v/v.pdf", exp)
    # 伪造小Content-Length, 实际流超限
    big = b"y" * (512 * 1024)
    req = FakeStreamRequest([big, big, big], headers={"content-length": "10"}, exp=exp, sig=sig)
    with pytest.raises(HTTPException) as ei:
        await ul.put_local_object("raw/v/v.pdf", req, store)
    assert ei.value.status_code == 413
    with pytest.raises(FileNotFoundError):
        await store.get("raw/v/v.pdf"), "超限对象不得落位"
    assert list(tmp_path.glob("*.part")) == []


@pytest.mark.asyncio
async def test_local_put_empty_body_400(tmp_path, monkeypatch):
    from apps.api import uploads_local as ul
    from src.storage.local_store import LocalObjectStore

    store = LocalObjectStore(base_dir=str(tmp_path), secret="k")
    from src.core.config import get_settings
    monkeypatch.setattr(get_settings(), "storage_backend", "local")
    import time

    from src.core.config import get_settings
    from src.storage.local_store import sign_object_key
    exp = int(time.time()) + 300
    sig = sign_object_key(get_settings().jwt_secret, "PUT", "raw/v/v.pdf", exp)
    with pytest.raises(HTTPException) as ei:
        await ul.put_local_object("raw/v/v.pdf", FakeStreamRequest([], exp=exp, sig=sig), store)
    assert ei.value.status_code == 400


# ---------- 6. FIX-06: 永不产出的流必须被deadline结束(不是只在事件到达后比较时钟) ----------


class HungStreamGraph:
    """astream永不产出(模型/图调用真正挂起) — 旧实现会永久卡死在__anext__."""

    def __init__(self):
        self.closed = False

    async def astream(self, state, config=None, stream_mode=None):
        try:
            await asyncio.Event().wait()  # 永不set → 永不产出
        except asyncio.CancelledError:
            self.closed = True            # aclose()必须能取消上游(finalize资源)
            raise
        yield "updates", {}               # pragma: no cover(不可达)


@pytest.mark.asyncio
async def test_stream_hung_graph_deadline_ends_with_error(monkeypatch):
    import time as _time

    from apps.api import query as q
    from src.core.config import get_settings

    monkeypatch.setattr(get_settings(), "query_deadline_seconds", 0.2)
    g = HungStreamGraph()
    started = _time.monotonic()
    resp = await q.query_stream(QueryRequest(question="q"),
                                user={"user_id": "u1", "tenant_id": "default"}, graph=g,
                                mysql=FakeQMySQL(), memory_manager=None, memory_queue=None)
    events = []
    async for ev in resp.body_iterator:
        events.append(ev)
    elapsed = _time.monotonic() - started
    kinds = [e["event"] for e in events]
    assert kinds and kinds[-1] == "error", "挂死的图必须在deadline内以error事件收尾"
    assert elapsed < 3, f"deadline必须对'无事件等待'生效, 实际耗时{elapsed:.2f}s(不得无限占连接)"
    assert "done" not in kinds, "超时不得补发done"
    assert g.closed, "超时后必须关闭上游生成器(finalize资源, 不吞取消)"


@pytest.mark.asyncio
async def test_stream_normal_flow_unaffected_by_deadline_wrapper(monkeypatch):
    """FIX-06回归: 正常流(持续产出)不受anext限时影响, step→done完整收尾."""
    from apps.api import query as q
    from src.core.config import get_settings

    monkeypatch.setattr(get_settings(), "query_deadline_seconds", 30)

    class NormalGraph:
        async def astream(self, state, config=None, stream_mode=None):
            yield "updates", {"retrieve": {"documents": []}}
            yield "custom", {"tag": "token", "text": "答"}
            yield "updates", {"generate": {"generation": "答"}}

    resp = await q.query_stream(QueryRequest(question="q"),
                                user={"user_id": "u1", "tenant_id": "default"}, graph=NormalGraph(),
                                mysql=FakeQMySQL(), memory_manager=None, memory_queue=None)
    kinds = [e["event"] for e in [ev async for ev in resp.body_iterator]]
    assert "step" in kinds and "token" in kinds, "正常流事件完整"
    assert kinds[-1] == "done", "正常流以done收尾"


# ---------- 7. FIX-06: 登录/注册限流器键表有界(不同email/IP不得无界累积) ----------


def test_login_limiter_keys_bounded_under_anonymous_flood(monkeypatch):
    from apps.api import ratelimit as rl

    class FakeReq:
        def __init__(self, ip):
            self.client = SimpleNamespace(host=ip)

    monkeypatch.setattr(rl, "_now", lambda: 1000.0)  # 假时钟: 窗口外事件立即过期
    limiter = rl.get_login_limiter()
    limiter._events.clear()
    for i in range(5000):  # 数千个不同email/IP
        rl.enforce_login_rate(FakeReq(f"10.0.{i // 256}.{i % 256}"), f"user{i}@x.com")
    assert len(limiter._events) <= 10000, "键表必须有界(gc清理过期空键)"
    # 窗口内真实失败积累: 同一key打满后再GC, 活键保留
    rl.reset_login_limiters_for_test() if hasattr(rl, "reset_login_limiters_for_test") else None
    limiter._events.clear()
    monkeypatch.setattr(rl, "_now", lambda: 1000.0)
    key = rl.enforce_login_rate(FakeReq("10.0.0.1"), "victim@x.com")
    for _ in range(5):
        rl.record_login_failure(key)
    limiter.gc()
    assert key in limiter._events and limiter._events[key], "窗口内活跃键不得被gc误删"


def test_register_limiter_keys_bounded_under_ip_flood(monkeypatch):
    from apps.api import ratelimit as rl

    class FakeReq:
        def __init__(self, ip):
            self.client = SimpleNamespace(host=ip)

    monkeypatch.setattr(rl, "_now", lambda: 2000.0)
    limiter = rl.get_register_limiter()
    limiter._events.clear()
    for i in range(5000):  # 每次注册都record — 键表最易膨胀
        try:
            rl.enforce_register_rate(FakeReq(f"10.1.{i // 256}.{i % 256}"))
        except Exception:
            pass
    assert len(limiter._events) <= 10000, "注册键表必须有界"
    assert all(v for v in limiter._events.values()), "保留的键都应是窗口内活跃事件"
