"""FIX-05: 缓存跨进程失效(世代以DB为权威)+set的generation CAS — 单测用共享假Redis/假世代仓,
真实Redis+MySQL的验收在 tests/integration/test_cache_real_redis.py.

基线缺陷(验收复现): ①世代存Redis且失效失败只置"本进程"_disabled_until — 独立worker执行
invalidate_scope失败时API进程毫无感知, 旧答案继续命中到TTL; ②set()在计算完成后重读世代,
把旧请求结果写进新世代key, 新查询命中被污染的旧答案."""


from src.cache.query_cache import QueryCache


class FlakyRedis:
    """可编程故障的假Redis(与test_wp07同构): fail=True时读写抛连接异常."""

    def __init__(self):
        self.values = {}
        self.fail = False

    def _boom(self):
        if self.fail:
            raise ConnectionError("redis down")

    async def get(self, key):
        self._boom()
        return self.values.get(key)

    async def setex(self, key, ttl, value):
        self._boom()
        self.values[key] = value

    async def incr(self, key):
        self._boom()
        value = int(self.values.get(key, 0)) + 1
        self.values[key] = str(value)
        return value

    async def delete(self, key):
        self._boom()
        self.values.pop(key, None)

    async def scan_iter(self, match=None, count=100):
        self._boom()
        prefix = match[:-1] if match and match.endswith("*") else match
        for key in list(self.values):
            if prefix is None or key.startswith(prefix):
                yield key


class FakeEpochStore:
    """DB世代仓的内存替身(与CacheEpochRepository同语义: bump=原子自增, 跨'进程'共享)."""

    def __init__(self):
        self.epochs: dict[str, int] = {}
        self.bump_fail = False

    async def get_epoch(self, tenant_id: str) -> str:
        return str(self.epochs.get(tenant_id, 0))

    async def bump(self, tenant_id: str) -> int:
        if self.bump_fail:
            raise RuntimeError("db write failed")
        self.epochs[tenant_id] = self.epochs.get(tenant_id, 0) + 1
        return self.epochs[tenant_id]


def _cache(redis_client, epoch_store):
    c = QueryCache(ttl=3600, epoch_store=epoch_store)
    c._redis_client = redis_client
    return c


FILTERS = {"tenant_id": "t1", "kb_ids": ["kb1"]}


def test_cross_instance_invalidation_via_db_epoch():
    """两'进程'(独立QueryCache, 共享DB世代+Redis): B失效后A必须miss —
    旧实现只置B本进程停用标志, A继续命中旧答案."""
    shared_redis = FlakyRedis()
    shared_db = FakeEpochStore()
    proc_a = _cache(shared_redis, shared_db)
    proc_b = _cache(shared_redis, shared_db)

    import asyncio

    async def _flow():
        await proc_a.set("项目检索技术", {"answer": "旧答案"}, FILTERS, "kb")
        hit = await proc_a.get("项目检索技术", FILTERS, "kb")
        assert hit and hit["answer"] == "旧答案"
        await proc_b.bump_generation("t1")     # worker/API另一进程: 上传/删除触发失效
        return await proc_a.get("项目检索技术", FILTERS, "kb")

    assert asyncio.run(_flow()) is None, "另一进程失效后, 本进程不得再命中旧答案(跨进程可感知)"


def test_invalidation_works_even_when_redis_down():
    """失效期间Redis宕机: bump走DB照样成功; Redis恢复后旧答案必须已不可达(旧实现此场景泄漏旧答案)."""
    shared_redis = FlakyRedis()
    shared_db = FakeEpochStore()
    proc_a = _cache(shared_redis, shared_db)
    proc_b = _cache(shared_redis, shared_db)

    import asyncio

    async def _flow():
        await proc_a.set("项目检索技术", {"answer": "旧答案"}, FILTERS, "kb")
        shared_redis.fail = True               # 失效时刻Redis恰好故障
        generation = await proc_b.bump_generation("t1")
        shared_redis.fail = False              # Redis恢复
        miss = await proc_a.get("项目检索技术", FILTERS, "kb")
        await proc_b.set("项目检索技术", {"answer": "新答案"}, FILTERS, "kb")
        fresh = await proc_a.get("项目检索技术", FILTERS, "kb")
        return generation, miss, fresh

    generation, miss, fresh = asyncio.run(_flow())
    assert generation == 1, "Redis宕机不得让失效失败(DB是权威)"
    assert miss is None, "失效成功后旧答案不可达"
    assert fresh and fresh["answer"] == "新答案"


def test_set_cas_skips_stale_generation():
    """FIX-05 CAS: query在gen=0开始计算; 失效推进到gen=1; 旧query完成set必须被跳过 —
    gen=1的查询不得命中被污染的旧答案."""
    shared_redis = FlakyRedis()
    shared_db = FakeEpochStore()
    proc_a = _cache(shared_redis, shared_db)
    proc_b = _cache(shared_redis, shared_db)

    import asyncio

    async def _flow():
        start_generation = await proc_a._get_generation("t1")   # query开始时读世代(=0)
        await proc_b.bump_generation("t1")                      # 计算期间上传/删除失效(→1)
        stale_written = await proc_a.set("旧问题", {"answer": "旧计算结果"}, FILTERS, "kb",
                                         generation=start_generation)  # 旧计算完成写回
        miss = await proc_a.get("旧问题", FILTERS, "kb")               # 新世代查询必须miss
        ok = await proc_a.set("新问题", {"answer": "新结果"}, FILTERS, "kb",
                              generation=await proc_a._get_generation("t1"))
        hit = await proc_a.get("新问题", FILTERS, "kb")
        return stale_written, miss, ok, hit

    stale_written, miss, ok, hit = asyncio.run(_flow())
    assert stale_written is False, "世代已推进的旧计算结果不得写入(CAS跳过)"
    assert miss is None, "gen=1查询必须miss(gen=0旧答不得污染)"
    assert ok is True and hit and hit["answer"] == "新结果", "世代一致的写入照常生效"


def test_fallback_without_epoch_store_keeps_disable_window():
    """未绑定DB的裸实例: 失效失败仍按WP-07停用窗口兜底(不声称跨进程, 但不再泄漏旧答案)."""
    redis_client = FlakyRedis()
    c = QueryCache(ttl=3600, epoch_store=None)
    c._redis_client = redis_client

    import asyncio

    async def _flow():
        await c.set("问题", {"answer": "旧"}, FILTERS, "kb")
        redis_client.fail = True
        failed = await c.bump_generation("t1")            # 失败→本实例停用一个TTL
        redis_client.fail = False
        miss = await c.get("问题", FILTERS, "kb")          # 停用窗口内一律miss
        return failed, miss

    failed, miss = asyncio.run(_flow())
    assert failed == 0 and miss is None
