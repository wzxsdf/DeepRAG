# WP-01: 公共知识库只读 — 1.0边界决定: owner_id IS NULL 的公共库对任意登录用户只读.
# v1无管理员角色, 公共/seed数据的写入走Repository(不经HTTP路由); 所有HTTP写入口统一走 ensure_kb_writable.
# 后端是安全边界, 前端仅按 can_write 隐藏/禁用控件.

from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from apps.api.access import ensure_kb_readable, ensure_kb_writable
from src.domain.models import KnowledgeBase


def _kb(owner_id, kb_id="kb1", status="ACTIVE"):
    return KnowledgeBase(id=kb_id, tenant_id="default", name="测试库", status=status, owner_id=owner_id)


# ---------- 1. 纯函数: 可读口径不变, 可写口径收紧(公共库403) ----------


def test_public_kb_readable_by_any_user():
    assert ensure_kb_readable(_kb(None), "user_b").id == "kb1"  # 只读路径不受影响


def test_public_kb_not_writable():
    with pytest.raises(HTTPException) as ei:
        ensure_kb_writable(_kb(None), "user_b")
    assert ei.value.status_code == 403


def test_owner_still_writable():
    assert ensure_kb_writable(_kb("user_a"), "user_a").id == "kb1"


def test_private_other_user_not_writable():
    with pytest.raises(HTTPException) as ei:
        ensure_kb_writable(_kb("user_a"), "user_b")
    assert ei.value.status_code == 403


def test_missing_kb_404():
    with pytest.raises(HTTPException) as ei:
        ensure_kb_writable(None, "user_a")
    assert ei.value.status_code == 404


# ---------- 2. 路由级: 写入口对公共库全部拒绝, owner 对私有库放行 ----------


class FakeMySQL:
    """fetchrow→固定行或按row_queue逐次出队(一次路由调用多次查询), fetch→固定行列表, execute→记录SQL."""

    def __init__(self, row=None, rows=None, row_queue=None):
        self._row = row
        self._rows = rows or []
        self._row_queue = list(row_queue or [])
        self.executes: list[str] = []
        self.executed_args: list[tuple] = []

    async def fetchrow(self, sql, *args):
        if self._row_queue:
            return self._row_queue.pop(0)
        return self._row

    async def fetch(self, sql, *args):
        return self._rows

    async def execute(self, sql, *args):
        self.executes.append(sql)
        self.executed_args.append(args)
        return 1

    async def execute_transaction(self, statements):
        self.executes.extend(s for s, *_ in statements)
        self.executed_args.extend(tuple(a) for _, *a in statements)
        return []

    def all_args(self) -> tuple:
        """flatten所有execute参数(断言绑定值用)."""
        return tuple(a for args in self.executed_args for a in args)


def _kb_row(owner_id, kb_id="kb1"):
    return {"id": kb_id, "tenant_id": "default", "name": "测试库", "status": "ACTIVE",
            "owner_id": owner_id, "deleted_at": None, "deleted_by": None, "created_at": "2026-01-01"}


class FakeOss:
    async def delete(self, key):
        return None

    async def delete_by_prefix(self, prefix):
        return None


class FakeQdrant:
    def __init__(self):
        self.deleted_versions = []
        self.deleted_kbs = []

    async def delete_by_version(self, vid):
        self.deleted_versions.append(vid)

    async def delete_by_kb(self, kb_id):
        self.deleted_kbs.append(kb_id)


@pytest.fixture
def no_cache(monkeypatch):
    """路由直调时绕过真实Redis(purge_document的缓存失效用假对象)."""
    class FakeHybrid:
        async def invalidate_scope(self, tenant_id):
            return 0
    monkeypatch.setattr("src.cache.get_hybrid_cache", lambda **kw: FakeHybrid())


@pytest.mark.asyncio
async def test_rename_public_kb_403():
    from apps.api.kb import rename_kb

    user_b = {"user_id": "user_b", "tenant_id": "default"}
    with pytest.raises(HTTPException) as ei:
        await rename_kb("public_kb", type("R", (), {"name": "新名"})(), user_b, FakeMySQL(row=_kb_row(None, "public_kb")))
    assert ei.value.status_code == 403


@pytest.mark.asyncio
async def test_rename_private_kb_owner_ok():
    from apps.api.kb import rename_kb

    user_a = {"user_id": "user_a", "tenant_id": "default"}
    m = FakeMySQL(row=_kb_row("user_a"))
    r = await rename_kb("kb1", type("R", (), {"name": "新名"})(), user_a, m)
    assert r == {"id": "kb1", "name": "新名"}
    assert any("UPDATE knowledge_bases" in s for s in m.executes)


@pytest.mark.asyncio
async def test_delete_public_kb_403():
    from apps.api.kb import delete_kb

    user_b = {"user_id": "user_b", "tenant_id": "default"}
    m = FakeMySQL(row=_kb_row(None, "public_kb"))  # find_including_deleted/get 都命中同一行
    with pytest.raises(HTTPException) as ei:
        await delete_kb("public_kb", user_b, m, FakeOss(), FakeQdrant())
    assert ei.value.status_code == 403


@pytest.mark.asyncio
async def test_delete_default_kb_403_unchanged():
    from apps.api.kb import delete_kb

    user_a = {"user_id": "user_a", "tenant_id": "default"}
    with pytest.raises(HTTPException) as ei:
        await delete_kb("default", user_a, FakeMySQL(), FakeOss(), FakeQdrant())
    assert ei.value.status_code == 403


@pytest.mark.asyncio
async def test_presign_to_public_kb_403():
    """WP-02: presign即绑定目标库 — 公共库在上传起点就被拒(不再等到confirm)."""
    from apps.api.documents import PresignRequest, presign_upload

    class FakeOssPresign:
        async def presign_upload(self, key, expires=3600):
            return SimpleNamespace(url="http://x", key=key, headers={})

    user_b = {"user_id": "user_b", "tenant_id": "default"}
    req = PresignRequest(filename="a.pdf", file_size=10, kb_id="public_kb")
    with pytest.raises(HTTPException) as ei:
        await presign_upload(req, user_b, FakeOssPresign(), FakeMySQL(row=_kb_row(None, "public_kb")))
    assert ei.value.status_code == 403


@pytest.mark.asyncio
async def test_presign_private_kb_owner_ok_binds_ticket():
    from apps.api.documents import PresignRequest, presign_upload

    class FakeOssPresign:
        async def presign_upload(self, key, expires=3600):
            return SimpleNamespace(url="http://x", key=key, headers={})

    user_a = {"user_id": "user_a", "tenant_id": "default"}
    m = FakeMySQL(row=_kb_row("user_a"))
    r = await presign_upload(PresignRequest(filename="报告.pdf", file_size=10, kb_id="kb1"),
                             user_a, FakeOssPresign(), m)
    assert r.upload_id and r.upload_url and r.oss_key.endswith(".pdf")
    assert any("INSERT INTO upload_tickets" in s for s in m.executes)
    assert "user_a" in m.all_args() and 10 in m.all_args(), "票据必须绑定user与申报大小"


@pytest.mark.asyncio
async def test_delete_doc_in_public_kb_403(no_cache):
    from apps.api.documents import delete_document

    user_b = {"user_id": "user_b", "tenant_id": "default"}
    # fetchrow依次: find_for_delete→文档行, KBRepository.get→公共库行; 可写校验应403
    with pytest.raises(HTTPException) as ei:
        await delete_document("doc1", user_b,
                              FakeMySQL(row_queue=[{"id": "doc1", "kb_id": "public_kb", "deleted_at": None},
                                                   _kb_row(None, "public_kb")]),
                              FakeOss(), FakeQdrant())
    assert ei.value.status_code == 403


@pytest.mark.asyncio
async def test_delete_doc_in_private_kb_owner_ok(no_cache):
    from apps.api.documents import delete_document

    user_a = {"user_id": "user_a", "tenant_id": "default"}
    m = FakeMySQL(row_queue=[{"id": "doc1", "kb_id": "kb1", "deleted_at": None}, _kb_row("user_a")],
                  rows=[])  # purge的get_ids/get_oss_keys/get_parent_ids均空
    r = await delete_document("doc1", user_a, m, FakeOss(), FakeQdrant())
    assert r == {"document_id": "doc1", "status": "DELETED"}


# ---------- 3. KB列表返回 can_write(前端据此隐藏写控件) ----------


@pytest.mark.asyncio
async def test_kb_list_exposes_can_write():
    from src.storage.repositories import KBRepository

    rows = [{"id": "public_kb", "name": "公共库", "created_at": "2026-01-01", "doc_count": 3, "owner_id": None},
            {"id": "kb1", "name": "私有库", "created_at": "2026-01-02", "doc_count": 1, "owner_id": "user_a"}]
    kbs = await KBRepository(FakeMySQL(rows=rows)).list_with_doc_count(user_id="user_a")
    assert {k.id: k.owner_id for k in kbs} == {"public_kb": None, "kb1": "user_a"}, \
        "列表必须带出owner_id供路由计算can_write"


@pytest.mark.asyncio
async def test_list_kbs_route_marks_can_write():
    from apps.api.kb import list_kbs

    rows = [{"id": "public_kb", "name": "公共库", "created_at": "2026-01-01", "doc_count": 3, "owner_id": None},
            {"id": "kb1", "name": "私有库", "created_at": "2026-01-02", "doc_count": 1, "owner_id": "user_a"}]
    r = await list_kbs({"user_id": "user_a", "tenant_id": "default"}, FakeMySQL(rows=rows))
    by_id = {k["id"]: k for k in r}
    assert by_id["public_kb"]["can_write"] is False
    assert by_id["kb1"]["can_write"] is True
