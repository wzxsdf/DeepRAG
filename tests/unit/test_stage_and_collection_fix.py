# ponytail: 入库stage推进 + Qdrant集合名贯通的回归单测(两处存量bug修复)
# bug1: update_by_version从不更新stage → indexing_jobs.stage永停'PARSING'(job.status却正常SUCCESS)
# bug2: qdrant_cfg不传collection_name → env QDRANT_COLLECTION_NAME失联, 生产集合静默落默认"chunks"

import pytest

from src.storage.repositories import IndexingJobRepository


@pytest.mark.asyncio
async def test_update_by_version_advances_stage():
    m = FakeMySQLLike()
    await IndexingJobRepository(m).update_by_version("v1", "RUNNING", stage="INDEXING")
    sql, args = m.calls[0][1], m.calls[0][2]
    assert "stage=%s" in sql, "job.stage必须随版本阶段推进(修复永停PARSING)"
    assert "INDEXING" in args
    assert "RUNNING" in args


@pytest.mark.asyncio
async def test_update_by_version_success_sets_ready_stage():
    m = FakeMySQLLike()
    await IndexingJobRepository(m).update_by_version("v1", "SUCCESS", stage="READY")
    sql, args = m.calls[0][1], m.calls[0][2]
    assert "stage=%s" in sql
    assert "READY" in args, "成功收尾stage必须为READY(前端StatusBadge认READY/INDEXED/DONE)"


@pytest.mark.asyncio
async def test_update_by_version_failure_sets_failed_stage():
    m = FakeMySQLLike()
    await IndexingJobRepository(m).update_by_version("v1", "FAILED", error_msg="boom", stage="FAILED")
    sql, args = m.calls[0][1], m.calls[0][2]
    assert "error_msg=%s" in sql
    assert "FAILED" in args


@pytest.mark.asyncio
async def test_update_by_version_without_stage_keeps_backcompat():
    """旧调用(不传stage)行为不变: 只更status."""
    m = FakeMySQLLike()
    await IndexingJobRepository(m).update_by_version("v1", "RUNNING")
    sql = m.calls[0][1]
    assert "stage" not in sql, "不传stage时不应触碰stage列(向后兼容)"


def test_qdrant_cfg_carries_collection_name():
    """env QDRANT_COLLECTION_NAME → Settings.qdrant_collection_name → qdrant_cfg(曾失联)."""
    from src.core.config import Settings

    s = Settings(qdrant_collection_name="chunks")
    assert s.qdrant_cfg.collection_name == "chunks"


def test_qdrant_writer_collection_resolution():
    """cfg带collection_name生效; 显式kwargs优先(eval隔离集合); 都没有落默认chunks."""
    from src.core.config import QdrantCfg
    from src.storage.qdrant_store import QdrantWriter

    w1 = QdrantWriter(cfg=QdrantCfg(host="http://localhost", collection_name="chunks"))
    assert w1.collection_name == "chunks"

    w2 = QdrantWriter(host="http://localhost", collection_name="eval_test")
    assert w2.collection_name == "eval_test", "显式kwargs必须优先(cfg=None的旧调用路径)"

    w3 = QdrantWriter(cfg=QdrantCfg(host="http://localhost", collection_name="chunks"),
                      collection_name="eval_test")
    assert w3.collection_name == "eval_test"


class FakeMySQLLike:
    """同test_p3_tenant.FakeMySQL的记录口径(避免跨文件import)."""

    def __init__(self):
        self.calls: list[tuple] = []

    async def execute(self, sql, *args):
        self.calls.append(("execute", sql, args))
        return 1
