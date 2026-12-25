"""WP-02: 上传票据 — 归属绑定/对象校验(存在/实际大小/SHA-256/PDF魔数)/幂等确认/孤儿清理.

基线问题: /uploads/presign不记录归属, /documents/confirm直接信任请求里的oss_key/file_size/sha256 —
key泄露时B可把A的对象确认成自己的文档; 大小/哈希/类型只是客户端申报.
现confirm凭票据: 服务端流式inspect对象实况 + 原子claim保幂等(重放返回同一doc/version/job).
离线测试: 假ObjectStore(inspect返回罐头数据)/假MySQL(出队行+记录SQL), 不连真实云."""

import hashlib
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from apps.api.documents import (
    ConfirmUploadRequest,
    PresignRequest,
    cleanup_expired_uploads,
    confirm_upload,
    presign_upload,
)

PDF_MAGIC = b"%PDF-1.4 fake pdf content"
SHA = hashlib.sha256(PDF_MAGIC).hexdigest()


class FakeMySQL:
    """fetchrow/fetch按出队序列返回(一条路由多次查询), execute记录(sql,args), rowcount可控.
    FIX-04: 路由过期判定走is_expired(可配置); confirm_atomic经dedicated_conn跑真实事务代码,
    本假对象只验证编排与SQL形状(事务/并发真值由tests/integration真实MySQL用例证明)."""

    def __init__(self, rows=None, fetchrows=None, claim_rowcount=1, expired=False):
        self._fetchrows = list(fetchrows or [])
        self._rows = list(rows or [])
        self.claim_rowcount = claim_rowcount
        self.expired = expired
        self.executes: list[str] = []
        self.executed_args: list[tuple] = []
        self.commits = 0
        self.rollbacks = 0

    def dedicated_conn(self):
        import contextlib

        @contextlib.asynccontextmanager
        async def _session():
            yield self
        return _session()

    async def begin(self):
        pass

    async def commit(self):
        self.commits += 1

    async def rollback(self):
        self.rollbacks += 1

    async def fetchrow(self, sql, *args):
        return self._fetchrows.pop(0) if self._fetchrows else None

    async def fetch(self, sql, *args):
        return self._rows.pop(0) if self._rows else []

    async def execute(self, sql, *args):
        self.executes.append(sql)
        self.executed_args.append(args)
        return self.claim_rowcount

    def all_args(self) -> tuple:
        return tuple(a for args in self.executed_args for a in args)

    def find_args(self, sql_part: str) -> tuple:
        for s, a in zip(self.executes, self.executed_args):
            if sql_part in s:
                return a
        return ()


class FakeOss:
    """inspect返回罐头校验数据; delete记录key(孤儿清理断言); copy_object记录FIX-04确认区复制."""

    def __init__(self, data: bytes | None = PDF_MAGIC):
        self.data = data
        self.deleted: list[str] = []
        self.copies: list[tuple[str, str]] = []

    async def inspect(self, key):
        if self.data is None:
            return None
        return SimpleNamespace(size=len(self.data), sha256=hashlib.sha256(self.data).hexdigest(),
                               head=self.data[:16])

    async def put(self, key, data):
        self.data = data

    async def copy_object(self, src_key, dst_key):
        self.copies.append((src_key, dst_key))

    async def delete(self, key):
        self.deleted.append(key)


class FakeOssPresign:
    async def presign_upload(self, key, expires=3600):
        return SimpleNamespace(url="http://x", key=key, headers={})


class FakeQdrant:
    async def delete_by_version(self, vid):
        pass

    async def delete_by_kb(self, kb_id):
        pass


KB_ROW = {"id": "kb1", "tenant_id": "default", "name": "私有库", "status": "ACTIVE",
          "owner_id": "user_a", "deleted_at": None, "deleted_by": None, "created_at": "2026-01-01"}

TICKET = {"id": "up1", "user_id": "user_a", "kb_id": "kb1", "title": "报告", "oss_key": "raw/up1/up1.pdf",
          "file_size": len(PDF_MAGIC), "status": "PENDING", "document_id": None, "version_id": None,
          "job_id": None, "expires_at": "2099-01-01"}

USER_A = {"user_id": "user_a", "tenant_id": "default"}
USER_B = {"user_id": "user_b", "tenant_id": "default"}


# ---------- presign ----------


@pytest.mark.asyncio
async def test_presign_rejects_non_pdf():
    with pytest.raises(HTTPException) as ei:
        await presign_upload(PresignRequest(filename="a.txt", file_size=10, kb_id="kb1"),
                             USER_A, FakeOss(), FakeMySQL(fetchrows=[KB_ROW]))
    assert ei.value.status_code == 400


@pytest.mark.asyncio
async def test_presign_rejects_zero_and_oversize(monkeypatch):
    from src.core.config import get_settings
    monkeypatch.setattr(get_settings(), "upload_max_mb", 1)
    for size in (0, -5, 2 * 1024 * 1024 + 1):
        with pytest.raises(HTTPException):
            await presign_upload(PresignRequest(filename="a.pdf", file_size=size, kb_id="kb1"),
                                 USER_A, FakeOss(), FakeMySQL(fetchrows=[KB_ROW]))


@pytest.mark.asyncio
async def test_presign_rejects_deleting_kb():
    kb = dict(KB_ROW, status="DELETING")
    with pytest.raises(HTTPException) as ei:
        await presign_upload(PresignRequest(filename="a.pdf", file_size=10, kb_id="kb1"),
                             USER_A, FakeOss(), FakeMySQL(fetchrows=[kb]))
    assert ei.value.status_code == 409


# ---------- confirm: 归属/过期/对象校验 ----------


def _confirm_req(sha=SHA):
    return ConfirmUploadRequest(upload_id="up1", sha256=sha)


@pytest.mark.asyncio
async def test_confirm_ticket_of_other_user_404():
    """A的票据B用 → 404(与不存在同文案, 不泄露存在性); B的对象不被B确认."""
    ticket = dict(TICKET)
    with pytest.raises(HTTPException) as ei:
        await confirm_upload(_confirm_req(), USER_B,
                             FakeMySQL(fetchrows=[ticket]), FakeOss())
    assert ei.value.status_code == 404


@pytest.mark.asyncio
async def test_confirm_missing_ticket_404():
    with pytest.raises(HTTPException) as ei:
        await confirm_upload(_confirm_req(), USER_A, FakeMySQL(fetchrows=[None]), FakeOss())
    assert ei.value.status_code == 404


@pytest.mark.asyncio
async def test_confirm_expired_ticket_410():
    """FIX-04: 过期判定与DB同钟(is_expired: expires_at<=NOW()), 不再用应用机本地时钟对比."""
    ticket = dict(TICKET, expires_at="2000-01-01")
    with pytest.raises(HTTPException) as ei:
        await confirm_upload(_confirm_req(), USER_A,
                             FakeMySQL(fetchrows=[ticket, {"expired": True}]), FakeOss())
    assert ei.value.status_code == 410


@pytest.mark.asyncio
async def test_confirm_object_missing_400():
    with pytest.raises(HTTPException) as ei:
        await confirm_upload(_confirm_req(), USER_A,
                             FakeMySQL(fetchrows=[dict(TICKET), {"expired": False}, KB_ROW]),
                             FakeOss(data=None))
    assert ei.value.status_code == 400


@pytest.mark.asyncio
async def test_confirm_size_mismatch_400():
    with pytest.raises(HTTPException) as ei:
        await confirm_upload(_confirm_req(), USER_A,
                             FakeMySQL(fetchrows=[dict(TICKET, file_size=999), {"expired": False},
                                                  KB_ROW]), FakeOss())
    assert ei.value.status_code == 400


@pytest.mark.asyncio
async def test_confirm_sha_mismatch_400():
    with pytest.raises(HTTPException) as ei:
        await confirm_upload(_confirm_req(sha="0" * 64), USER_A,
                             FakeMySQL(fetchrows=[dict(TICKET), {"expired": False}, KB_ROW]), FakeOss())
    assert ei.value.status_code == 400


@pytest.mark.asyncio
async def test_confirm_non_pdf_magic_400(monkeypatch):
    """只信内容不信申报: 伪造的.pdf对象(实为文本)按魔数拒绝."""
    m = FakeMySQL(fetchrows=[dict(TICKET), {"expired": False}, KB_ROW])
    with pytest.raises(HTTPException) as ei:
        await confirm_upload(_confirm_req(), USER_A, m, FakeOss(data=b"not pdf at all......"))
    assert ei.value.status_code == 400


# ---------- confirm: 成功/幂等 ----------


@pytest.mark.asyncio
async def test_confirm_success_creates_rows_and_binds(monkeypatch):
    import datetime as _dt
    atomic_row = dict(TICKET, expires_at=_dt.datetime(2099, 1, 1), db_now=_dt.datetime(2026, 1, 1))
    m = FakeMySQL(fetchrows=[dict(TICKET), {"expired": False}, KB_ROW, atomic_row])
    oss = FakeOss()
    r = await confirm_upload(_confirm_req(), USER_A, m, oss)
    assert r.status == "PENDING" and r.document_id and r.version_id
    ticket_sql = next(s for s in m.executes if "UPDATE upload_tickets" in s)
    assert "status='CONFIRMED'" in ticket_sql, "票据在同一事务内置CONFIRMED并绑定id"
    assert any("INSERT INTO documents" in s for s in m.executes)
    assert any("INSERT INTO document_versions" in s for s in m.executes)
    assert any("INSERT INTO indexing_jobs" in s for s in m.executes)
    doc_args = m.find_args("INSERT INTO documents")
    assert doc_args[1] == "kb1", "document落票据绑定的kb(不是请求可篡改的kb_id)"
    assert doc_args[2] == "报告", "title取票据(presign时确定)"
    ver_args = m.find_args("INSERT INTO document_versions")
    assert ver_args[2].startswith("confirmed/"), "FIX-04: version必须指向确认区副本key"
    assert m.commits >= 1, "确认事务必须提交"
    assert oss.copies and oss.copies[0][0] == "raw/up1/up1.pdf", "确认前必须复制到确认区"
    assert oss.deleted == ["raw/up1/up1.pdf"], "确认后raw对象删除(覆盖窗口关闭)"


@pytest.mark.asyncio
async def test_confirm_replay_returns_same_ids():
    """重放同一票据: 不再建档, 返回首次绑定的doc/version(幂等)."""
    ticket = dict(TICKET, status="CONFIRMED", document_id="doc-fixed", version_id="ver-fixed")
    detail = {"id": "doc-fixed", "title": "报告", "version_id": "ver-fixed", "version_status": "PENDING"}
    m = FakeMySQL(fetchrows=[ticket, detail])  # 第1次fetchrow=票据, 第2次=get_detail
    r = await confirm_upload(_confirm_req(), USER_A, m, FakeOss())
    assert (r.document_id, r.version_id) == ("doc-fixed", "ver-fixed")
    assert not any("INSERT INTO documents" in s for s in m.executes), "重放不得重复建档"


@pytest.mark.asyncio
async def test_confirm_replay_missing_detail_404():
    """FIX-04: CONFIRMED但记录缺失(文档已删) → 如实404, 不再把缺失当PENDING假成功."""
    ticket = dict(TICKET, status="CONFIRMED", document_id="doc-gone", version_id="ver-gone")
    m = FakeMySQL(fetchrows=[ticket, None])
    with pytest.raises(HTTPException) as ei:
        await confirm_upload(_confirm_req(), USER_A, m, FakeOss())
    assert ei.value.status_code == 404


@pytest.mark.asyncio
async def test_confirm_concurrent_race_returns_winner_ids():
    """并发两confirm: 输家的事务内FOR UPDATE判定失败(对手已CONFIRMED) → 重读票据取赢家id, 不产生第二份文档."""
    import datetime as _dt
    ticket_pending = dict(TICKET)
    atomic_row = dict(TICKET, status="CONFIRMED", document_id="doc-winner", version_id="ver-winner",
                      expires_at=_dt.datetime(2099, 1, 1), db_now=_dt.datetime(2026, 1, 1))
    ticket_winner = dict(TICKET, status="CONFIRMED", document_id="doc-winner", version_id="ver-winner")
    detail = {"id": "doc-winner", "title": "报告", "version_id": "ver-winner", "version_status": "PENDING"}
    m = FakeMySQL(fetchrows=[ticket_pending, {"expired": False}, KB_ROW, atomic_row, ticket_winner,
                             detail])
    r = await confirm_upload(_confirm_req(), USER_A, m, FakeOss())
    assert (r.document_id, r.version_id) == ("doc-winner", "ver-winner")
    assert not any("INSERT INTO documents" in s for s in m.executes), "输家不得写自己的三行"


@pytest.mark.asyncio
async def test_confirm_kb_conflict_409():
    kb = dict(KB_ROW, status="DELETING")
    with pytest.raises(HTTPException) as ei:
        await confirm_upload(_confirm_req(), USER_A,
                             FakeMySQL(fetchrows=[dict(TICKET), {"expired": False}, kb]), FakeOss())
    assert ei.value.status_code == 409


# ---------- 孤儿清理 ----------


@pytest.mark.asyncio
async def test_cleanup_deletes_expired_ticket_objects():
    m = FakeMySQL(rows=[[{"id": "up9", "oss_key": "raw/up9/up9.pdf"}]])
    oss = FakeOss()
    n = await cleanup_expired_uploads(m, oss)
    assert n == 1
    assert oss.deleted == ["raw/up9/up9.pdf"]
    assert any("status='EXPIRED'" in s for s in m.executes)


# ---------- 迁移: 幂等 + 已应用跳过 ----------


class FakeMigrationMySQL:
    def __init__(self, tables_exist=False):
        self.tables_exist = tables_exist
        self.executes = []
        self._applied = []

    # FIX-02: 迁移全程在一条专用连接上; 假对象自任连接(仅验证编排顺序, SQL正确性由真实MySQL集成测试证明)
    def dedicated_conn(self):
        import contextlib

        @contextlib.asynccontextmanager
        async def _session():
            yield self
        return _session()

    async def fetch(self, sql, *args):
        if "SHOW TABLES" in sql:
            return [{"x": 1}] if self.tables_exist else []
        if "SELECT version FROM schema_migrations" in sql:
            return [{"version": v} for v in self._applied]
        if "SHOW COLUMNS FROM indexing_jobs" in sql:
            return []  # 迁移002: 无租约列 → 全部ALTER(记录进executes)
        return []

    async def fetchrow(self, sql, *args):
        if "GET_LOCK" in sql:
            return {"ok": 1}
        return None

    async def execute(self, sql, *args):
        self.executes.append(sql)
        if "INSERT INTO schema_migrations" in sql:
            self._applied.append(args[0])
        return 1


@pytest.mark.asyncio
async def test_migration_001_applies_and_records():
    from src.storage.migrations import apply_pending_migrations

    m = FakeMigrationMySQL(tables_exist=False)
    done = await apply_pending_migrations(m)
    assert done == ["001", "002", "003", "004", "005", "006"], "迁移按序应用(含v1.1身份/审计/配额/运维开关表)"
    assert any("CREATE TABLE upload_tickets" in s for s in m.executes)
    assert any("ALTER TABLE indexing_jobs ADD COLUMN lease_expires_at" in s for s in m.executes)
    # 幂等: 第二次跳过(已记录)
    done2 = await apply_pending_migrations(m)
    assert done2 == []


@pytest.mark.asyncio
async def test_migration_001_skips_existing_table():
    """全新部署schema.sql已建表 → 迁移只记录不重复DDL."""
    from src.storage.migrations import apply_pending_migrations

    m = FakeMigrationMySQL(tables_exist=True)
    done = await apply_pending_migrations(m)
    assert done == ["001", "002", "003", "004", "005", "006"]
    assert not any("CREATE TABLE upload_tickets" in s for s in m.executes)


# ---------- LocalObjectStore.inspect: 分块流式(落盘真文件) ----------


@pytest.mark.asyncio
async def test_local_store_inspect_streams_and_hashes(tmp_path):
    from src.storage.local_store import LocalObjectStore

    store = LocalObjectStore(base_dir=str(tmp_path), secret="k")
    big = b"%PDF-" + b"x" * (2 * 1024 * 1024)
    await store.put("raw/v1/v1.pdf", big)
    info = await store.inspect("raw/v1/v1.pdf")
    assert info is not None
    assert info.size == len(big)
    assert info.sha256 == hashlib.sha256(big).hexdigest()
    assert info.head == b"%PDF-"[:16] + b"x" * 11
    assert await store.inspect("raw/v1/missing.pdf") is None
