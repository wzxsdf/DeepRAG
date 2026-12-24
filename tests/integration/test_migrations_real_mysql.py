"""FIX-02: 迁移在真实MySQL(aiomysql)上可运行且锁/升级正确 — 验收发现FakeMySQL掩盖了
GET_LOCK参数缺失(TypeError)与会话级锁跨连接散落; 本文件全部直连真实MySQL, 不用任何fake.

覆盖(交接§FIX-02验收): ①空库init-db三迁移全记录; ②重复init幂等;
③0.4.0旧结构升级(数据不丢+RUNNING无租约遗留任务回收); ④两独立池并发迁移(一个持锁另一个等待,
版本仅记录一次); ⑤锁被外部持有→等待后超时fail-fast; ⑥迁移内部异常后锁必须释放且可重试.

运行(本地): docker run -d --name deeprag-it-mysql -e MYSQL_ROOT_PASSWORD=root -p 13306:3306 mysql:8.0.46
  DEEPRAG_IT=1 MYSQL_HOST=127.0.0.1 MYSQL_PORT=13306 MYSQL_IT_ROOT_PASSWORD=root \\
  python -m pytest tests/integration/test_migrations_real_mysql.py -q
CI: integration-smoke job的mysql service(root/root, 3306)。每用例随机独立库, 结束DROP, 不碰共享库."""

import asyncio
import os
import uuid

import aiomysql
import pytest

pytestmark = pytest.mark.skipif(
    os.getenv("DEEPRAG_IT") != "1",
    reason="迁移验收需要真实MySQL 8.0(DEEPRAG_IT=1; 见文件头docker命令)")

_MYSQL_HOST = os.getenv("MYSQL_HOST", "127.0.0.1")
_MYSQL_PORT = int(os.getenv("MYSQL_PORT", "13306"))
_ROOT_USER = os.getenv("MYSQL_IT_ROOT_USER", "root")
_ROOT_PASSWORD = os.getenv("MYSQL_IT_ROOT_PASSWORD", "root")


async def _root_connect(db: str | None = None):
    return await aiomysql.connect(host=_MYSQL_HOST, port=_MYSQL_PORT, user=_ROOT_USER,
                                  password=_ROOT_PASSWORD, db=db, autocommit=True)


async def _downgrade_to_040(store):
    """构造0.4.0存量结构: 先按当前schema建全量, 再剥离三个迁移产物并清空迁移记录 —
    与真实升级路径同构(基础表已在, 缺upload_tickets/租约列/metadata, schema_migrations为空)."""
    from src.cli.db import init_db
    out = await init_db(store)
    assert not out["failed"], f"基础schema初始化失败: {out['failed']}"
    await store.execute("DROP TABLE IF EXISTS upload_tickets")
    await store.execute(
        "ALTER TABLE indexing_jobs "
        "DROP COLUMN attempts, DROP COLUMN worker_id, "
        "DROP COLUMN lease_expires_at, DROP COLUMN next_run_at")
    await store.execute("ALTER TABLE conversation_messages DROP COLUMN metadata")
    await store.execute("DELETE FROM schema_migrations")


@pytest.fixture
def mig_db(it_loop):
    """随机独立库工厂(建库→返回已连接MySQLStore→结束全部DROP): 迁移用例互不污染共享库."""
    stores: list = []
    dbs: list[str] = []

    async def _create(old_schema: bool = False):
        from src.storage.mysql import MySQLStore
        name = f"deeprag_mig_{uuid.uuid4().hex[:10]}"
        conn = await _root_connect()
        try:
            async with conn.cursor() as cur:
                await cur.execute(f"CREATE DATABASE {name} CHARACTER SET utf8mb4")
        finally:
            conn.close()
        dbs.append(name)
        store = MySQLStore(host=_MYSQL_HOST, port=_MYSQL_PORT, db=name,
                           user=_ROOT_USER, password=_ROOT_PASSWORD)
        await store.connect()
        stores.append(store)
        if old_schema:
            await _downgrade_to_040(store)
        return store

    yield _create

    async def _cleanup():
        for s in stores:
            try:
                await s.close()
            except Exception:
                pass
        conn = await _root_connect()
        try:
            async with conn.cursor() as cur:
                for name in dbs:
                    await cur.execute(f"DROP DATABASE IF EXISTS {name}")
        finally:
            conn.close()
    it_loop.run_until_complete(_cleanup())


def test_fresh_db_init_db_records_all_migrations(it_loop_run, mig_db):
    """①空库 init_db: 三条迁移全部应用并记录; 三个迁移产物结构可查."""
    run = it_loop_run
    store = run(mig_db(old_schema=False))
    from src.cli.db import init_db
    out = run(init_db(store))
    assert out["failed"] == [], f"init_db不得有失败语句: {out['failed']}"
    assert out["migrated"] == ["001", "002", "003"], f"空库必须按序应用三迁移: {out['migrated']}"
    rows = run(store.fetch("SELECT version FROM schema_migrations ORDER BY version"))
    assert [r["version"] for r in rows] == ["001", "002", "003"]
    cols = {r["Field"] for r in run(store.fetch("SHOW COLUMNS FROM indexing_jobs"))}
    assert {"attempts", "worker_id", "lease_expires_at", "next_run_at"} <= cols, "迁移002租约列必须存在"
    assert run(store.fetchrow("SHOW TABLES LIKE %s", "upload_tickets")) is not None, "迁移001票表必须存在"
    msg_cols = {r["Field"] for r in run(store.fetch("SHOW COLUMNS FROM conversation_messages"))}
    assert "metadata" in msg_cols, "迁移003 metadata列必须存在"


def test_repeated_init_idempotent(it_loop_run, mig_db):
    """②重复init幂等: 迁移不重跑, 版本各记录一次."""
    run = it_loop_run
    store = run(mig_db(old_schema=False))
    from src.cli.db import init_db
    first = run(init_db(store))
    assert first["migrated"] == ["001", "002", "003"]
    again = run(init_db(store))
    assert again["migrated"] == [], "重复init不得重复应用迁移"
    rows = run(store.fetch("SELECT version, COUNT(*) AS c FROM schema_migrations GROUP BY version"))
    assert sorted(r["version"] for r in rows) == ["001", "002", "003"]
    assert all(r["c"] == 1 for r in rows), "每个版本只能记录一次"


def test_old_schema_upgrade_preserves_data_and_recovers_stuck_jobs(it_loop_run, mig_db):
    """③0.4.0存量库升级: 三迁移应用, 老数据不丢, 迁移前崩溃遗留的RUNNING无租约任务回收为PENDING."""
    run = it_loop_run
    store = run(mig_db(old_schema=True))
    # 存量数据: init_db已灌默认租户(default), 这里补kb→doc→version→遗留RUNNING(无租约)job→chunk
    run(store.execute(
        "INSERT INTO knowledge_bases (id, tenant_id, name) VALUES ('kb-1', 'default', '旧库')"))
    run(store.execute(
        "INSERT INTO documents (id, kb_id, title) VALUES ('doc-1', 'kb-1', '旧文档')"))
    run(store.execute(
        "INSERT INTO document_versions (id, document_id, oss_key, sha256, file_size, status) "
        "VALUES ('ver-1', 'doc-1', 'raw/x/x.pdf', %s, 123, 'UPLOADED')", "a" * 64))
    run(store.execute(
        "INSERT INTO indexing_jobs (id, version_id, stage, status) "
        "VALUES ('job-1', 'ver-1', 'PARSING', 'RUNNING')"))  # 无租约: 认领候选条件永远扫不到的卡死任务
    run(store.execute(
        "INSERT INTO chunks (id, version_id, page, content_hash) VALUES ('ck-1', 'ver-1', 1, 'h1')"))

    from src.storage.migrations import apply_pending_migrations
    done = run(apply_pending_migrations(store))
    assert done == ["001", "002", "003"], f"旧库升级必须补齐三迁移: {done}"

    assert run(store.fetchrow("SELECT title FROM documents WHERE id='doc-1'"))["title"] == "旧文档"
    assert run(store.fetchrow("SELECT COUNT(*) AS c FROM chunks"))["c"] == 1, "升级不得丢chunk数据"
    job = run(store.fetchrow(
        "SELECT status, worker_id, lease_expires_at FROM indexing_jobs WHERE id='job-1'"))
    assert job["status"] == "PENDING", "遗留RUNNING+NULL租约任务必须回收为可认领的PENDING"
    assert job["worker_id"] is None and job["lease_expires_at"] is None
    rows = run(store.fetch("SELECT version FROM schema_migrations ORDER BY version"))
    assert [r["version"] for r in rows] == ["001", "002", "003"]
    # 回收后立即可被真实认领条件扫到(与IndexingJobRepository.claim_next候选同条件)
    pending = run(store.fetchrow(
        "SELECT id FROM indexing_jobs WHERE status='PENDING' "
        "AND (next_run_at IS NULL OR next_run_at <= NOW())"))
    assert pending is not None and pending["id"] == "job-1"


def test_concurrent_migrations_serialize_and_record_once(it_loop_run, mig_db):
    """④两独立池并发迁移: 一个持锁另一个等待; 全部迁移成功且各版本仅记录一次."""
    run = it_loop_run
    store_a = run(mig_db(old_schema=False))  # 随机空库
    from src.storage.migrations import apply_pending_migrations
    from src.storage.mysql import MySQLStore
    store_b = MySQLStore(host=_MYSQL_HOST, port=_MYSQL_PORT, db=store_a.db,
                         user=_ROOT_USER, password=_ROOT_PASSWORD)
    run(store_b.connect())

    async def _both():
        # gather必须在运行中的循环里调用(futures绑定it_loop)
        return await asyncio.gather(
            apply_pending_migrations(store_a, lock_timeout=30),
            apply_pending_migrations(store_b, lock_timeout=30),
        )
    results = run(_both())
    merged = sorted(set(results[0]) | set(results[1]))
    assert merged == ["001", "002", "003"], f"两实例合计必须完成全部迁移: {results}"
    rows = run(store_a.fetch("SELECT version, COUNT(*) AS c FROM schema_migrations GROUP BY version"))
    assert sorted(r["version"] for r in rows) == ["001", "002", "003"]
    assert all(r["c"] == 1 for r in rows), "并发迁移每个版本只能记录一次"


def test_lock_held_elsewhere_times_out_fail_fast(it_loop_run, mig_db):
    """⑤锁被外部持有时: 等待到超时抛MigrationLockError(fail-fast), 不再'跳过后带旧schema服务';
    超时路径不得把锁留在池连接上 — 外部释放后另一连接立即可获锁."""
    run = it_loop_run
    store = run(mig_db(old_schema=False))
    from src.cli.db import init_db
    run(init_db(store))  # 结构与迁移记录齐备: 只验证锁行为

    from src.storage.migrations import LOCK_NAME, MigrationLockError, apply_pending_migrations

    async def _scenario():
        holder = await _root_connect()
        try:
            async with holder.cursor() as cur:
                await cur.execute("SELECT GET_LOCK(%s, 0)", (LOCK_NAME,))
                assert (await cur.fetchone())[0] == 1, "测试前置: 外部持锁"
            with pytest.raises(MigrationLockError):
                await apply_pending_migrations(store, lock_timeout=1)
            # 外部释放; 之后另一连接必须立即可获锁(证明超时路径没把锁留在池连接上)
            async with holder.cursor() as cur:
                await cur.execute("DO RELEASE_LOCK(%s)", (LOCK_NAME,))
        finally:
            holder.close()
        probe = await _root_connect()
        try:
            async with probe.cursor() as cur:
                await cur.execute("SELECT GET_LOCK(%s, 0)", (LOCK_NAME,))
                got = (await cur.fetchone())[0]
                await cur.execute("DO RELEASE_LOCK(%s)", (LOCK_NAME,))
            return got
        finally:
            probe.close()

    assert run(_scenario()) == 1, "超时返回后锁必须可被其他连接立即获取"


def test_migration_failure_releases_lock_and_record_absent(it_loop_run, mig_db):
    """⑥迁移中途异常: 异常如实抛出; 命名锁已释放(新连接立即可获); 失败迁移不写版本记录(可安全重跑)."""
    run = it_loop_run
    store = run(mig_db(old_schema=False))
    import src.storage.migrations as mig_mod

    async def _boom(_conn):
        raise RuntimeError("模拟迁移中途失败")

    original = mig_mod.MIGRATIONS
    mig_mod.MIGRATIONS = [mig_mod.Migration("099", "boom迁移(测试注入)", _boom)]
    try:
        with pytest.raises(RuntimeError, match="模拟迁移中途失败"):
            run(mig_mod.apply_pending_migrations(store))

        async def _probe():
            conn = await _root_connect()
            try:
                async with conn.cursor() as cur:
                    await cur.execute("SELECT GET_LOCK(%s, 0)", (mig_mod.LOCK_NAME,))
                    got = (await cur.fetchone())[0]
                    await cur.execute("DO RELEASE_LOCK(%s)", (mig_mod.LOCK_NAME,))
                return got
            finally:
                conn.close()
        assert run(_probe()) == 1, "迁移失败后命名锁必须已释放(不能留在池连接上)"
        assert not run(store.fetch(
            "SELECT version FROM schema_migrations WHERE version='099'")), \
            "失败的迁移不得写入版本记录"
    finally:
        mig_mod.MIGRATIONS = original
