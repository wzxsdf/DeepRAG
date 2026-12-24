"""WP-07: 缓存降级/健康就绪探针/监控准确性 — Redis故障不拖垮问答, 失效失败不服务旧数据.

基线缺陷: 1) _get_generation在get()的try之外, Redis连接失败→查询500/长阻塞;
2) bump_generation失败只log返回0, 已删/已改内容的旧答案继续命中到TTL;
3) /health永远200; 4) monitor写死collection"chunks"且local后端无bucket属性必误报error.
离线测试: 假Redis(可注入异常)/假依赖资源, 不连真实服务."""

from types import SimpleNamespace

import pytest


class FlakyRedis:
    """可编程故障的假Redis: fail=True时所有读写抛连接异常(模拟Redis宕机/挂起超时)."""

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


def _cache(redis=None, ttl=3600):
    from src.cache.query_cache import QueryCache

    c = QueryCache(ttl=ttl)
    c._redis_client = redis or FlakyRedis()
    return c


@pytest.mark.asyncio
async def test_get_fails_open_when_redis_down():
    """Redis不可用→get一律miss(fail-open), 不抛异常不拖垮问答路径."""
    c = _cache()
    c._redis_client.fail = True
    assert await c.get("问题", {"tenant_id": "default", "kb_ids": []}, "kb") is None


@pytest.mark.asyncio
async def test_set_fails_open_when_redis_down():
    c = _cache()
    c._redis_client.fail = True
    assert await c.set("问题", {"answer": "x"}, {"tenant_id": "default"}, "kb") is False


@pytest.mark.asyncio
async def test_bump_failure_disables_cache_no_stale_hits():
    """失效失败→停用窗口内一律miss: 已删/已改内容的旧答案不得继续命中(基线只log返回0)."""
    c = _cache(ttl=3600)
    filters = {"tenant_id": "t1", "kb_ids": ["kb1"]}
    await c.set("项目检索技术", {"answer": "旧答案"}, filters, "kb")
    assert (await c.get("项目检索技术", filters, "kb"))["answer"] == "旧答案"  # 正常命中

    c._redis_client.fail = True  # 文档更新/删除时Redis恰好故障
    assert await c.bump_generation("t1") == 0
    # Redis恢复后, 停用窗口内仍不得命中旧答案(旧世代键还在Redis里)
    c._redis_client.fail = False
    assert await c.get("项目检索技术", filters, "kb") is None, "失效失败的TTL内必须停用缓存"
    # 停用窗口过后, 世代键已bump失败→仍是旧世代 — 但set在停用窗口内被跳过, 无新污染;
    # 恢复读取路径: 下一次成功bump解除停用
    assert await c.bump_generation("t1") == 1
    assert (await c.get("项目检索技术", filters, "kb")) is None  # 新世代键不存在→miss(正确)


@pytest.mark.asyncio
async def test_short_timeouts_configured():
    """Redis客户端必须带短连接/读写超时(挂起不得拖住事件循环)."""
    from src.cache.query_cache import QueryCache

    c = QueryCache()
    assert c._redis_client is None
    # 不真连: 只断言构造参数注入点存在(真实连接在CI外验证)
    import inspect
    code = inspect.getsource(QueryCache._get_redis)
    assert "socket_connect_timeout" in code and "socket_timeout" in code


# ---------- 健康探针 ----------


class FakePoolConn:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def __enter__(self):
        return self

    async def __exit__(self, *a):
        return False

    class _Cursor:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def execute(self, sql):
            return None

    def cursor(self):
        return self._Cursor()


def _resources(mysql_ok=True, qdrant_ok=True, oss_ok=True):
    class _Pool:
        def __init__(self, ok):
            self.ok = ok

        def acquire(self):
            if not self.ok:
                raise ConnectionError("pool down")
            return FakePoolConn()

    class _Qdrant:
        def __init__(self, ok):
            self.ok = ok
            self.collection_name = "custom_collection"
            self.client = self  # FIX-08后main.py经qdrant.client.get_collections探测可达性(collection懒创建)

        def get_collections(self):
            if not self.ok:
                raise RuntimeError("qdrant down")
            return []

    class _Oss:
        def __init__(self, ok):
            self.ok = ok

        async def health(self):
            return self.ok

    return SimpleNamespace(
        mysql=SimpleNamespace(pool=_Pool(mysql_ok)),
        qdrant=_Qdrant(qdrant_ok),
        oss=_Oss(oss_ok),
    )


@pytest.mark.asyncio
async def test_health_live_ok():
    from apps.api.main import health_live

    assert (await health_live())["status"] == "ok"


@pytest.mark.asyncio
async def test_health_ready_all_ok():
    from apps.api.main import health_ready

    r = await health_ready(_resources())
    assert r == {"status": "ready"}


@pytest.mark.asyncio
async def test_health_ready_503_when_dependency_down():
    """必选依赖故障→503(只报组件名, 不泄露凭据/堆栈); Redis不参与(可选加速项)."""
    from fastapi import HTTPException

    from apps.api.main import health_ready

    with pytest.raises(HTTPException) as ei:
        await health_ready(_resources(mysql_ok=False))
    assert ei.value.status_code == 503
    assert ei.value.detail["unavailable"] == ["mysql"]

    with pytest.raises(HTTPException) as ei:
        await health_ready(_resources(qdrant_ok=False))
    assert ei.value.detail["unavailable"] == ["qdrant"]

    with pytest.raises(HTTPException) as ei:
        await health_ready(_resources(oss_ok=False))
    assert ei.value.detail["unavailable"] == ["object_storage"]


# ---------- 监控: 配置collection + local后端不误报 ----------


@pytest.mark.asyncio
async def test_monitor_uses_configured_collection_and_oss_health(monkeypatch):
    """QDRANT_COLLECTION_NAME非默认/后端为local时, dependencies不得误报error."""
    from apps.api import monitor as mon

    class FakeMySQL:
        async def fetch(self, sql, *args):
            return [{"1": 1}]

    class FakeQdrant:
        def __init__(self):
            self.collection_name = "custom_collection"
            self.asked = []
            self.client = self  # monitor经qdrant.client.get_collection探测

        def get_collection(self, name):
            self.asked.append(name)

    class FakeLocalOss:  # local后端: 没有bucket属性
        async def health(self):
            return True

    class FakeRepo:
        def __init__(self, m):
            pass

        async def count_by_status(self):
            return {}

    class FakeDocRepo(FakeRepo):
        async def count(self):
            return 0

    class FakeChunkRepo(FakeRepo):
        async def count(self):
            return 0

    class FakeConvRepo(FakeRepo):
        async def count_distinct_conversations(self):
            return 0

        async def count_messages(self):
            return 0

    monkeypatch.setattr(mon, "IndexingJobRepository", FakeRepo)
    monkeypatch.setattr(mon, "DocumentRepository", FakeDocRepo)
    monkeypatch.setattr(mon, "ChunkRepository", FakeChunkRepo)
    monkeypatch.setattr(mon, "ConversationRepository", FakeConvRepo)
    q = FakeQdrant()
    r = await mon.metrics(user={"user_id": "u"}, mysql=FakeMySQL(), qdrant=q,
                          oss=FakeLocalOss(), long_term_store=None, fact_store=None,
                          memory_queue=None)
    assert q.asked == ["custom_collection"], "必须探测配置的collection(基线写死chunks)"
    assert r["dependencies"] == {"mysql": "ok", "qdrant": "ok", "oss": "ok"}, \
        "local后端经health()探测不得误报error"


@pytest.mark.asyncio
async def test_local_store_health_writes_probe(tmp_path):
    from src.storage.local_store import LocalObjectStore

    store = LocalObjectStore(base_dir=str(tmp_path / "objects"), secret="k")
    assert await store.health() is True
    assert not (tmp_path / "objects" / ".health_probe").exists(), "探针文件必须清理"
