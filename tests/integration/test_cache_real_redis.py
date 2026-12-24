"""FIX-05集成验收: 缓存跨进程失效+generation CAS — 真实Redis 7 + 真实MySQL(cache_epochs表).
两个独立QueryCache实例模拟两进程(共享同一Redis与同一DB世代).

运行(本地): docker run -d --name deeprag-it-redis -p 16379:6379 redis:7
  DEEPRAG_IT=1 MYSQL_HOST=127.0.0.1 MYSQL_PORT=13306 MYSQL_IT_ROOT_PASSWORD=root MYSQL_DB=deeprag_it \\
  REDIS_IT_URL=redis://127.0.0.1:16379/5 \\
  python -m pytest tests/integration/test_cache_real_redis.py -q
CI: integration-smoke可加redis service(REDIS_IT_URL=redis://127.0.0.1:6379/5)."""

import os

import pytest

pytestmark = pytest.mark.skipif(
    os.getenv("DEEPRAG_IT") != "1",
    reason="缓存失效验收需要真实Redis+MySQL(DEEPRAG_IT=1; 见文件头docker命令)")

REDIS_URL = os.getenv("REDIS_IT_URL", "redis://127.0.0.1:16379/5")
FILTERS = {"tenant_id": "default", "kb_ids": ["kb-it"]}


def _cache(mysql, url=REDIS_URL):
    """独立QueryCache('进程'): 真实Redis + DB权威世代(共享同一MySQL)."""
    from src.cache.query_cache import QueryCache
    from src.storage.repositories import CacheEpochRepository
    c = QueryCache(redis_url=url, ttl=3600, epoch_store=CacheEpochRepository(mysql))
    c._redis_client = None  # 惰性建连
    return c


async def _flush():
    import redis.asyncio as redis
    client = redis.from_url(REDIS_URL, decode_responses=True)
    await client.flushdb()
    await client.aclose()


@pytest.fixture(autouse=True)
def _clean_redis(it_loop):
    it_loop.run_until_complete(_flush())
    yield
    it_loop.run_until_complete(_flush())


def test_cross_process_invalidation_real_redis(it_mysql, it_loop_run):
    """真实Redis+MySQL: 进程A缓存答案 → 进程B(DB世代)失效 → A必须miss, 旧答案不可达."""
    run = it_loop_run
    from src.cache.query_cache import QueryCache
    from src.storage.repositories import CacheEpochRepository
    a = QueryCache(redis_url=REDIS_URL, ttl=3600, epoch_store=CacheEpochRepository(it_mysql))
    b = QueryCache(redis_url=REDIS_URL, ttl=3600, epoch_store=CacheEpochRepository(it_mysql))

    async def _flow():
        await a.set("项目检索技术", {"answer": "旧答案"}, FILTERS, "kb")
        hit = await a.get("项目检索技术", FILTERS, "kb")
        assert hit and hit["answer"] == "旧答案", "前置: 正常命中"
        generation = await b.bump_generation("default")   # 另一进程(worker)失效
        miss = await a.get("项目检索技术", FILTERS, "kb")
        return generation, miss

    generation, miss = run(_flow())
    assert generation >= 1
    assert miss is None, "跨进程失效后旧答案必须不可达(真实Redis+DB世代)"


def test_invalidation_succeeds_while_redis_down(it_mysql, it_loop_run):
    """Redis宕机(连不上): bump仍成功(DB权威); 期间get一律miss不挂起(2s超时), 恢复后无旧答案."""
    run = it_loop_run
    from src.cache.query_cache import QueryCache
    from src.storage.repositories import CacheEpochRepository
    a = QueryCache(redis_url=REDIS_URL, ttl=3600, epoch_store=CacheEpochRepository(it_mysql))
    # '故障进程'指向一个必然拒绝连接的端口(模拟Redis不可达)
    b_down = QueryCache(redis_url="redis://127.0.0.1:1/5", ttl=3600,
                        epoch_store=CacheEpochRepository(it_mysql))

    async def _flow():
        await a.set("项目检索技术", {"answer": "旧答案"}, FILTERS, "kb")
        import time as _time
        started = _time.monotonic()
        generation = await b_down.bump_generation("default")  # Redis挂→DB路径照样推进世代
        bump_elapsed = _time.monotonic() - started
        miss_during_down = await b_down.get("项目检索技术", FILTERS, "kb")  # Redis挂→miss不抛不挂
        set_skip = await b_down.set("新问题", {"answer": "x"}, FILTERS, "kb")  # Redis挂→写失败不抛
        miss_after = await a.get("项目检索技术", FILTERS, "kb")              # A(Redis正常)读新世代
        return generation, bump_elapsed, miss_during_down, set_skip, miss_after

    generation, bump_elapsed, miss_during_down, set_skip, miss_after = run(_flow())
    assert generation >= 1, "Redis宕机时失效必须照样成功(DB权威世代)"
    assert bump_elapsed < 5, "失效不得被Redis挂起拖死(短超时)"
    assert miss_during_down is None and set_skip is False, "Redis不可达→读写fail-open"
    assert miss_after is None, "Redis正常的进程也必须看到新世代(旧答案不可达)"


def test_generation_cas_on_real_redis(it_mysql, it_loop_run):
    """真实Redis世代竞态: gen=0开始计算 → 失效→gen=1 → 旧计算set(CAS)被跳过; gen=1查询miss旧答."""
    run = it_loop_run
    from src.cache.query_cache import QueryCache
    from src.storage.repositories import CacheEpochRepository
    a = QueryCache(redis_url=REDIS_URL, ttl=3600, epoch_store=CacheEpochRepository(it_mysql))
    b = QueryCache(redis_url=REDIS_URL, ttl=3600, epoch_store=CacheEpochRepository(it_mysql))

    async def _flow():
        start_generation = await a.current_generation(FILTERS)
        await b.bump_generation("default")                       # 计算期间失效
        stale = await a.set("旧问题", {"answer": "旧计算"}, FILTERS, "kb",
                            generation=start_generation)          # CAS必须跳过
        miss = await a.get("旧问题", FILTERS, "kb")
        ok = await a.set("新问题", {"answer": "新结果"}, FILTERS, "kb",
                         generation=await a.current_generation(FILTERS))
        hit = await a.get("新问题", FILTERS, "kb")
        return stale, miss, ok, hit

    stale, miss, ok, hit = run(_flow())
    assert stale is False, "旧世代计算结果不得写入新世代(真实Redis)"
    assert miss is None
    assert ok is True and hit and hit["answer"] == "新结果"
