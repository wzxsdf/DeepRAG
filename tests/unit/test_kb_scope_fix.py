"""20261204 安全加固回归单测 — 每项对应一个已识别缺陷, 全部离线可跑.

覆盖:
1. 空kb_ids越权检索(修复: 未选知识库时检索层按tenant过滤, 而全体用户/入库payload的tenant都是
   "default", 等于把所有用户的私有库内容检索给别人) — 现空kb_ids在API层解析为可见库显式列表;
   无可见库时落哨兵id保证检索必空, 而不是放行全库。
2. 评测兼容: 状态里kb_ids=[]仍按"不限库"下推(None语义), golden消融评测路径不受影响。
3. 入库tenant贯通: index_chunks_to_qdrant接受tenant_id(原payload写死"default")。
4. 登录/注册限流: 滑动窗口语义(check不计数/失败record/成功reset/窗口滑出恢复)。
5. JWT_SECRET fail-fast: 未配置拒绝启动(不再静默回落公开默认密钥)。
6. Qdrant建集合维度接settings.embedding_dimensions(原写死1024)。
"""

from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from apps.api.query import NO_VISIBLE_KB_SENTINEL, _resolve_query_kb_ids
from src.core.config import QdrantCfg, Settings
from src.storage.repositories import KBRepository


class FakeMySQL:
    """记录SQL调用, 返回canned行(与test_p3_tenant同款最小fake)."""

    def __init__(self, rows=None, row=None):
        self.calls: list[tuple] = []
        self._rows = rows or []
        self._row = row

    async def execute(self, sql, *args):
        self.calls.append(("execute", sql, args))
        return 1

    async def fetch(self, sql, *args):
        self.calls.append(("fetch", sql, args))
        # ponytail: get_many走fetch — 只给了row=canned单行的旧用例(原走fetchrow/get)同样可复用
        return self._rows if self._rows else ([self._row] if self._row else [])

    async def fetchrow(self, sql, *args):
        self.calls.append(("fetchrow", sql, args))
        return self._row

    async def execute_transaction(self, statements):
        self.calls.append(("tx", statements, ()))
        return []


def _kb_row(owner_id):
    return {"id": "kb1", "tenant_id": "default", "name": "库", "status": "ACTIVE",
            "owner_id": owner_id, "deleted_at": None, "deleted_by": None, "created_at": None}


# ---------- 1. 检索范围解析(API层安全边界) ----------


@pytest.mark.asyncio
async def test_explicit_kb_ids_validated_and_kept():
    """显式kb_ids: 本人私有库→校验通过且原样下推(不扩大不缩小)."""
    m = FakeMySQL(row=_kb_row("user_a"))
    out = await _resolve_query_kb_ids(["kb1"], "user_a", m)
    assert out == ["kb1"]


@pytest.mark.asyncio
async def test_explicit_private_kb_of_other_user_403():
    """显式kb_ids: 他人私有库→403(防枚举越权, 原有语义保留)."""
    m = FakeMySQL(row=_kb_row("user_a"))
    with pytest.raises(HTTPException) as ei:
        await _resolve_query_kb_ids(["kb1"], "user_b", m)
    assert ei.value.status_code == 403


@pytest.mark.asyncio
async def test_empty_kb_ids_resolves_to_visible_only():
    """修复核心: 未传kb_ids(旧语义'不限')→服务端解析'公共库+本人私有库'显式列表.

    修复前空列表直通graph→检索层按tenant过滤, 而全体用户tenant都是'default',
    他人私有库内容可被检索回答(owner_id只在列表接口生效)。"""
    m = FakeMySQL(rows=[{"id": "kb_pub"}, {"id": "kb_a"}])
    out = await _resolve_query_kb_ids(None, "user_a", m)
    assert out == ["kb_pub", "kb_a"], "空kb_ids必须解析为可见库显式id列表"
    sql, args = m.calls[0][1], m.calls[0][2]
    assert "owner_id IS NULL OR owner_id=%s" in sql, "可见库SQL必须按归属过滤"
    assert "user_a" in args
    assert "deleted_at IS NULL" in sql, "软删库不得进入检索范围"


@pytest.mark.asyncio
async def test_empty_kb_ids_no_visible_falls_to_sentinel():
    """无任何可见库→哨兵id(检索必落空), 绝不能退化成'不限库检索全租户'."""
    m = FakeMySQL(rows=[])
    out = await _resolve_query_kb_ids([], "user_a", m)
    assert out == [NO_VISIBLE_KB_SENTINEL]


@pytest.mark.asyncio
async def test_list_visible_ids_owner_filter():
    m = FakeMySQL(rows=[])
    await KBRepository(m).list_visible_ids("user_a")
    sql, args = m.calls[0][1], m.calls[0][2]
    assert "owner_id IS NULL OR owner_id=%s" in sql and "user_a" in args


# ---------- 2. 评测兼容: 状态kb_ids=[]仍是"不限库"(None语义) ----------


@pytest.mark.asyncio
async def test_graph_state_empty_kb_ids_keeps_unfiltered_semantics(monkeypatch):
    """golden消融评测在状态里传kb_ids=[]依赖'不限库'语义 — 该契约必须保持(eval隔离集合靠它).

    API层修复只把'空'解析成显式列表, 不改graph/检索层的[]→None语义。"""
    import src.agents.graph as g
    import src.agents.react_agent as ra
    import src.retrieval.reranker as rr
    from src.storage.protocol import RetrievalFilter, RetrievedDocument

    captured: list[RetrievalFilter] = []

    class FakeRetriever:
        async def retrieve(self, query, filters, top_k):
            captured.append(filters)
            # 返回低分证据→grade阈值短路, 快速结束(本测试只关心下推的filter)
            return [RetrievedDocument(chunk_id="c1", document_id="d1", version_id="v1",
                                      parent_id=None, content="证据", locator={"page": 1},
                                      score=0.01, retrieval_source="hybrid_rrf")]

    async def fake_rerank(query, docs, top_n=5):
        return docs

    async def fake_react(retriever, question, tenant_id="default", kb_ids=None,
                         history=None, memory_context=""):
        # ponytail: 打桩tool_agent(阈值短路后的兜底路径) — 不构建真实create_agent,
        # 否则CI最小依赖闭包(无langchain-openai)在ChatOpenAI初始化即崩(20261204 CI实踩)
        return {"generation": "常识回答", "source": "fallback_unverified"}

    monkeypatch.setattr(rr, "rerank", fake_rerank)
    monkeypatch.setattr(ra, "run_react_agent", fake_react)
    graph = g.build_graph(FakeRetriever())

    base = {"question": "q", "query": "q", "tenant_id": "default", "retry_count": 0,
            "documents": [], "search_decision": "", "generation": "", "verification": None,
            "conversation_history": [], "intent": "", "source": "", "mode": "kb",
            "safety": "allow", "user_id": "default", "memory_context": ""}

    await graph.ainvoke({**base, "kb_ids": []}, config={"configurable": {"thread_id": "t1"}})
    assert captured[0].kb_ids is None, "状态kb_ids=[]必须仍按'不限库'(None)下推, 评测口径不变"

    await graph.ainvoke({**base, "kb_ids": ["kb1", "kb2"]},
                        config={"configurable": {"thread_id": "t2"}})
    assert captured[1].kb_ids == ["kb1", "kb2"], "显式列表必须原样下推(API解析后的可见库/哨兵)"


# ---------- 3. 入库tenant贯通 ----------


@pytest.mark.asyncio
async def test_ingest_document_passes_tenant_through(monkeypatch):
    """ingest_document收到的tenant_id必须传到index_chunks_to_qdrant(原payload写死'default').
    WP-03后ingest_document是脚本兼容入口(状态走Repository); 生产调度见runner.IngestionWorker."""
    import apps.worker.ingestion as w

    seen: dict = {}

    async def fake_parse(version_id, oss_key, oss_store=None):
        return {"version_id": version_id, "status": "parsed", "parsed_key": "parsed/x/document.json"}

    async def fake_index(version_id, parsed_key, kb_id="default", document_id="", tenant_id="default", **kw):
        seen["tenant_id"] = tenant_id
        seen["kb_id"] = kb_id
        return {"version_id": version_id, "indexed_count": 0, "status": "indexed"}

    class FakeDocRepo:
        def __init__(self, mysql):
            pass

        async def set_active_version(self, document_id, version_id):
            return 1

    class FakeMySQL:
        def __init__(self, *a, **k):
            pass

        async def connect(self):
            return None

        async def close(self):
            return None

        async def execute(self, sql, *args):
            return 1

        async def fetch(self, sql, *args):
            return []

        async def fetchrow(self, sql, *args):
            return None

    def fake_hybrid_cache():
        class C:
            async def invalidate_scope(self, tenant_id):
                return None
        return C()

    monkeypatch.setattr("apps.worker.ingestion_core.parse_document_from_oss", fake_parse)
    monkeypatch.setattr("apps.worker.ingestion_core.index_chunks_to_qdrant", fake_index)
    monkeypatch.setattr("src.storage.repositories.DocumentRepository", FakeDocRepo)
    monkeypatch.setattr("src.storage.mysql.MySQLStore", FakeMySQL)
    monkeypatch.setattr("src.storage.factory.build_object_store", lambda s: SimpleNamespace())
    monkeypatch.setattr("src.cache.get_hybrid_cache", fake_hybrid_cache)

    await w.ingest_document("v1", "raw/x.pdf", kb_id="kb1", document_id="d1", tenant_id="tenant_x")
    assert seen["tenant_id"] == "tenant_x", "tenant_id必须贯通到index_chunks_to_qdrant"
    assert seen["kb_id"] == "kb1"


# ---------- 4. 登录/注册限流 ----------


@pytest.fixture
def fake_clock(monkeypatch):
    t = {"now": 1000.0}
    monkeypatch.setattr("apps.api.ratelimit._now", lambda: t["now"])
    return t


def test_login_limiter_blocks_after_max_fails(fake_clock):
    from apps.api.ratelimit import SlidingWindowLimiter

    lim = SlidingWindowLimiter(max_events=2, window_seconds=60)
    assert lim.check("a|ip1")
    lim.record("a|ip1")
    lim.record("a|ip1")
    assert not lim.check("a|ip1"), "窗口内失败达上限必须拒绝"
    assert lim.check("b|ip1"), "不同邮箱互不影响"
    assert lim.check("a|ip2"), "不同IP互不影响"


def test_login_limiter_window_slides_back_open(fake_clock):
    from apps.api.ratelimit import SlidingWindowLimiter

    lim = SlidingWindowLimiter(max_events=2, window_seconds=60)
    lim.record("a|ip1")
    lim.record("a|ip1")
    assert not lim.check("a|ip1")
    fake_clock["now"] += 61  # 滑出窗口
    assert lim.check("a|ip1"), "窗口滑出后必须恢复可尝试"


def test_login_success_resets_counter(fake_clock):
    from apps.api.ratelimit import SlidingWindowLimiter

    lim = SlidingWindowLimiter(max_events=2, window_seconds=60)
    lim.record("a|ip1")
    lim.reset("a|ip1")
    assert lim.check("a|ip1")


def test_enforce_login_rate_429(fake_clock, monkeypatch):
    import apps.api.ratelimit as rl
    from apps.api.ratelimit import SlidingWindowLimiter

    lim = SlidingWindowLimiter(max_events=1, window_seconds=60)
    monkeypatch.setattr(rl, "get_login_limiter", lambda: lim)

    class Req:
        class client:  # noqa: N801 — 模拟 starlette Request.client 的属性名, 必须小写
            host = "1.2.3.4"

    req = Req()
    rl.enforce_login_rate(req, "A@B.c")  # 第一次放行并记key
    lim.record("a@b.c|1.2.3.4")  # 模拟一次已记录失败
    with pytest.raises(HTTPException) as ei:
        rl.enforce_login_rate(req, "a@b.c")
    assert ei.value.status_code == 429


def test_enforce_register_rate_counts_each_request(fake_clock, monkeypatch):
    import apps.api.ratelimit as rl
    from apps.api.ratelimit import SlidingWindowLimiter

    lim = SlidingWindowLimiter(max_events=2, window_seconds=3600)
    monkeypatch.setattr(rl, "get_register_limiter", lambda: lim)

    class Req:
        class client:  # noqa: N801 — 模拟 starlette Request.client 的属性名, 必须小写
            host = "1.2.3.4"

    req = Req()
    rl.enforce_register_rate(req)
    rl.enforce_register_rate(req)
    with pytest.raises(HTTPException) as ei:
        rl.enforce_register_rate(req)
    assert ei.value.status_code == 429


# ---------- 5. JWT_SECRET fail-fast ----------


def test_jwt_secret_missing_refuses_to_start(monkeypatch):
    from src.core.lifespan import _ensure_jwt_secret

    with pytest.raises(RuntimeError) as ei:
        _ensure_jwt_secret(Settings(jwt_secret=""))
    assert "JWT_SECRET" in str(ei.value)


def test_jwt_secret_set_passes():
    from src.core.lifespan import _ensure_jwt_secret

    _ensure_jwt_secret(Settings(jwt_secret="some-random-secret"))  # 不抛即通过


# ---------- 6. Qdrant建集合维度接settings ----------


def test_qdrant_cfg_vector_size_from_settings():
    s = Settings(embedding_dimensions=768)
    assert s.qdrant_cfg.vector_size == 768, "QdrantCfg.vector_size必须接embedding_dimensions"


def test_qdrant_writer_uses_cfg_vector_size():
    from src.storage.qdrant_store import QdrantWriter

    w = QdrantWriter(cfg=QdrantCfg(vector_size=768))
    assert w.vector_size == 768
    w2 = QdrantWriter(host="http://localhost", port=6333)  # kwargs旧路径默认1024(向后兼容)
    assert w2.vector_size == 1024
