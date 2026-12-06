"""MCP工具纯逻辑层单测(20261206) — 只测src/mcp_server/core.py(不import mcp SDK, CI依赖闭包不变).

覆盖:
1. kb_ids解析与API层同一安全口径(显式逐个校验/空→可见库/无可见→哨兵)
2. 他人私有库→结构化auth_error(不泄露存在性细节的口径随ensure_kb_readable: 私有非owner→403语义)
3. search_kb返回结构(分数/预览/文档/页), 检索范围下推正确
4. list_visible_kbs只读口径
"""

import asyncio
import time

import pytest

from src.mcp_server.core import McpAuthError, McpDeps, NO_VISIBLE_KB_SENTINEL, search_kb


class FakeKBMySQL:
    """fetchrow: KB get按canned; fetch: list_visible_ids行. 记录SQL供断言."""

    def __init__(self, kb_row=None, visible_rows=None, count_rows=None):
        self.calls = []
        self._kb_row = kb_row
        self._visible_rows = visible_rows or []
        self._count_rows = count_rows or []

    async def execute(self, sql, *args):
        self.calls.append(sql)
        return 1

    async def fetch(self, sql, *args):
        self.calls.append(sql)
        if "doc_count" in sql:
            return self._count_rows
        return self._visible_rows

    async def fetchrow(self, sql, *args):
        self.calls.append(sql)
        return self._kb_row

    async def execute_transaction(self, statements):
        return []


class FakeRetriever:
    def __init__(self):
        self.filters = []

    async def retrieve(self, query, filters, top_k):
        from src.storage.protocol import RetrievedDocument
        self.filters.append(filters)
        return [RetrievedDocument(chunk_id=f"c{i}", document_id="doc1", version_id="v1",
                                  parent_id=None, content=f"片段{i}正文",
                                  locator={"page": i + 1}, score=0.9 - i * 0.1,
                                  retrieval_source="hybrid_rrf")
                for i in range(3)]

    async def close(self):
        return None


def _deps(user_id="user_a"):
    return McpDeps(mysql=FakeKBMySQL(), retriever=FakeRetriever(), user_id=user_id, tenant_id="default")


def test_resolve_token_rejects_bad_token(monkeypatch):
    monkeypatch.setenv("JWT_SECRET", "s3cret")
    from src.mcp_server.core import resolve_token_user_async
    with pytest.raises(McpAuthError):
        asyncio.run(resolve_token_user_async(None))          # 未配置
    with pytest.raises(McpAuthError):
        asyncio.run(resolve_token_user_async("not-a-jwt"))   # 无效


def test_resolve_token_maps_user_to_tenant(monkeypatch):
    monkeypatch.setenv("JWT_SECRET", "s3cret")
    from src.mcp_server.core import resolve_token_user_async
    from src.security.auth import create_access_token

    class M:
        async def connect(self):
            return None

        async def close(self):
            return None

        async def fetchrow(self, sql, *args):
            return {"tenant_id": "tenant_x"}

    monkeypatch.setattr("src.storage.mysql.MySQLStore", lambda **kw: M())
    uid, tid = asyncio.run(resolve_token_user_async(create_access_token("user_a")))
    assert (uid, tid) == ("user_a", "tenant_x")


def test_resolve_kb_ids_explicit_kept_and_empty_resolves_visible():
    from src.mcp_server.core import _resolve_kb_ids
    deps = McpDeps(mysql=FakeKBMySQL(kb_row={"id": "kb1", "tenant_id": "default", "name": "库",
                                             "status": "ACTIVE", "owner_id": "user_a",
                                             "deleted_at": None, "deleted_by": None, "created_at": None},
                                    visible_rows=[{"id": "kb_pub"}, {"id": "kb_a"}]),
                   retriever=FakeRetriever(), user_id="user_a", tenant_id="default")
    assert asyncio.run(_resolve_kb_ids(deps, ["kb1"])) == ["kb1"]
    assert asyncio.run(_resolve_kb_ids(deps, None)) == ["kb_pub", "kb_a"], "空kb_ids必须解析为可见库(与API同口径)"


def test_resolve_kb_ids_no_visible_falls_to_sentinel():
    """用户无任何可见库 → 哨兵id(检索必空), 与API层同一口径, 绝不放行全租户."""
    from src.mcp_server.core import _resolve_kb_ids
    deps = McpDeps(mysql=FakeKBMySQL(visible_rows=[]), retriever=FakeRetriever(),
                   user_id="user_a", tenant_id="default")
    assert asyncio.run(_resolve_kb_ids(deps, None)) == [NO_VISIBLE_KB_SENTINEL]


def test_resolve_kb_ids_private_of_other_user_raises_auth_error():
    from src.mcp_server.core import _resolve_kb_ids
    deps = McpDeps(mysql=FakeKBMySQL(kb_row={"id": "kb1", "tenant_id": "default", "name": "私有库",
                                             "status": "ACTIVE", "owner_id": "someone_else",
                                             "deleted_at": None, "deleted_by": None, "created_at": None}),
                   retriever=FakeRetriever(), user_id="user_a", tenant_id="default")
    with pytest.raises(McpAuthError):
        asyncio.run(_resolve_kb_ids(deps, ["kb1"]))


@pytest.mark.asyncio
async def test_search_kb_returns_ranked_results_and_scopes(monkeypatch):
    from src.retrieval.reranker import DEFAULT_RETRIEVAL_CANDIDATES
    from src.storage.protocol import RetrievedDocument

    async def fake_rerank(query, docs, top_n=5):
        docs[0].score = 0.997
        return docs[:top_n]

    monkeypatch.setattr("src.retrieval.reranker.rerank", fake_rerank)

    deps = _deps()
    out = await search_kb(deps, "DeepRAG状态机", kb_ids=None, top_k=3)
    assert out["total"] == 3
    assert out["results"][0]["score"] == 0.997
    assert "preview" in out["results"][0] and "page" in out["results"][0]
    f = deps.retriever.filters[0]
    assert f.tenant_id == "default"
    assert f.kb_ids == [NO_VISIBLE_KB_SENTINEL], "无可见库时必须落哨兵(检索必空), 不能放行全租户"
    assert DEFAULT_RETRIEVAL_CANDIDATES == 20  # 召回候选池口径与kb模式一致(扩大候选再精排)


def test_search_kb_result_contract(monkeypatch):
    """返回字段契约(20261206): kb_id/kb/parent_chars必须在 — kb_id原恒空(payload未映射), parent_chars让
    "对象存储不可达→父块静默丢失"对调用方可见(自检脚本据此判定部署方式)."""
    async def fake_rerank(query, docs, top_n=5):
        return docs[:top_n]
    monkeypatch.setattr("src.retrieval.reranker.rerank", fake_rerank)
    out = asyncio.run(search_kb(_deps(), "任意问题", top_k=2))
    assert out["total"] == 2
    assert set(out["results"][0]) == {"score", "preview", "page", "document_id", "kb_id", "kb", "parent_chars"}
    assert out["results"][0]["parent_chars"] == 0  # 假检索器不带父块 → 0而非缺字段


def test_search_kb_empty_corpus(monkeypatch):
    async def fake_rerank(query, docs, top_n=5):
        return []
    monkeypatch.setattr("src.retrieval.reranker.rerank", fake_rerank)
    out = asyncio.run(search_kb(_deps(), "任意问题", top_k=5))
    assert out == {"query": "任意问题", "total": 0, "results": []}
