# Redis缓存系统 - 查询+文档混合策略

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, List, Optional

import redis.asyncio as redis

from src.core.logging import log


@dataclass
class CacheStats:
    """缓存统计信息"""
    hits: int = 0  # 缓存命中次数
    misses: int = 0  # 缓存未命中次数
    evictions: int = 0  # 缓存驱逐次数
    size: int = 0  # 当前缓存大小
    hit_rate: float = 0.0  # 命中率


class QueryCache:
    """查询结果缓存 - 智能缓存策略

    策略：
    - 问题级别缓存：相同问题直接返回结果
    - 语义相似度缓存：语义相似的问题共享缓存
    - 时间窗口：近期查询优先
    - LRU淘汰：最少使用优先淘汰
    """

    def __init__(
        self,
        redis_url: str = "redis://localhost:6379/1",
        ttl: int = 3600,  # 1小时过期
        max_size: int = 1000,  # 最大缓存数量
        enable_semantic: bool = False,  # ponytail: 评审修复(20261126)默认关闭 — 词袋重叠方案词序/否定词盲,
        semantic_threshold: float = 0.85,  # 实测"Redis支持持久化吗"与"不支持"相似度0.95误命中; 置true回旧行为
        epoch_store: Any = None,  # FIX-05: CacheEpochRepository(DB权威世代); None→回落Redis世代(旧语义)
    ):
        self.redis_url = redis_url
        self.ttl = ttl
        self.max_size = max_size
        self.enable_semantic = enable_semantic
        self.semantic_threshold = semantic_threshold
        self.epoch_store = epoch_store
        self._redis_client = None
        self._stats = CacheStats()
        # WP-07遗留(仅epoch_store=None的回落路径生效): 失效失败→停用缓存至该时刻(读miss写跳过).
        # FIX-05: 生产路径绑定DB世代后失效不可能部分失败, 此兜底只防"无DB上下文"的裸实例.
        self._disabled_until = 0.0

    async def _get_redis(self) -> redis.Redis:
        """获取Redis客户端(WP-07: 短连接/读写超时 — Redis挂起不得拖住查询路径)."""
        if self._redis_client is None:
            self._redis_client = await redis.from_url(
                self.redis_url,
                encoding="utf-8",
                decode_responses=True,
                socket_connect_timeout=2,
                socket_timeout=2,
            )
        return self._redis_client

    def _generate_cache_key(
        self,
        question: str,
        filters: Dict[str, Any],
        mode: str = "query",
        generation: str = "0",
    ) -> str:
        """生成带租户世代的缓存键."""
        cache_content = {
            "question": question.strip().lower(),
            "filters": self._normalize_value(filters),
            "mode": mode,
            "generation": str(generation),
        }
        content_str = json.dumps(cache_content, sort_keys=True, ensure_ascii=False)
        return f"query_cache:{hashlib.md5(content_str.encode()).hexdigest()}"

    @staticmethod
    def _normalize_value(value: Any) -> Any:
        """规范化过滤条件，避免列表顺序造成不同作用域."""
        if isinstance(value, dict):
            return {str(k): QueryCache._normalize_value(v) for k, v in sorted(value.items())}
        if isinstance(value, (list, tuple, set)):
            values = [QueryCache._normalize_value(v) for v in value]
            return sorted(values, key=lambda item: json.dumps(item, sort_keys=True, ensure_ascii=False))
        return value

    @staticmethod
    def _tenant_id(filters: Dict[str, Any]) -> str:
        return str(filters.get("tenant_id") or "default")

    async def _get_generation(self, tenant_id: str) -> str:
        """当前世代(FIX-05): 绑定DB世代时以cache_epochs表为准(跨进程权威);
        否则回落Redis世代键(无DB上下文的裸实例, 旧语义)."""
        if self.epoch_store is not None:
            return await self.epoch_store.get_epoch(tenant_id)
        redis_client = await self._get_redis()
        value = await redis_client.get(f"query_cache_epoch:{tenant_id}")
        return str(value or "0")

    async def current_generation(self, filters: Dict[str, Any] = None) -> str:
        """FIX-05: 读取当前世代(查询开始前调用, 结果带入set做CAS, 防旧答案污染新世代)."""
        return await self._get_generation(self._tenant_id(filters or {}))

    async def bump_generation(self, tenant_id: str = "default") -> int:
        """提升租户查询缓存世代，旧世代结果自然失效.
        FIX-05: 绑定DB世代时bump=单行原子UPDATE — 跨进程失效点, 与Redis可用性解耦:
        Redis宕机时失效依然生效(读路径Redis异常→miss, 旧答案不可能被继续命中).
        未绑定DB(裸实例回落)时沿用WP-07停用窗口语义."""
        import time as _time
        if self.epoch_store is not None:
            try:
                generation = await self.epoch_store.bump(tenant_id)
                self._disabled_until = 0.0
                log.info("query_cache_generation_bumped", tenant_id=tenant_id, generation=generation,
                         source="db")
                return int(generation)
            except Exception as e:
                # DB世代写失败属于存储故障(查询路径本身也不可用), 停用兜底防旧答案
                log.warning("query_cache_generation_bump_failed", tenant_id=tenant_id,
                            error=type(e).__name__, msg=str(e))
                self._disabled_until = _time.time() + self.ttl
                return 0
        try:
            redis_client = await self._get_redis()
            generation = await redis_client.incr(f"query_cache_epoch:{tenant_id}")
            self._disabled_until = 0.0  # 恢复: 失效成功解除停用
            log.info("query_cache_generation_bumped", tenant_id=tenant_id, generation=generation,
                     source="redis")
            return int(generation)
        except Exception as e:
            log.warning("query_cache_generation_bump_failed", tenant_id=tenant_id,
                        error=type(e).__name__, msg=str(e))
            self._disabled_until = _time.time() + self.ttl  # 被污染的TTL内停用(旧答案不得再命中)
            return 0

    def _is_disabled(self) -> bool:
        """停用窗口(仅epoch_store=None回落路径会进入): 失效失败后的TTL内一律miss/不写."""
        import time as _time
        return _time.time() < self._disabled_until

    def _same_scope(self, cached_filters: Dict[str, Any], request_filters: Dict[str, Any]) -> bool:
        return self._normalize_value(cached_filters) == self._normalize_value(request_filters)

    async def get(
        self,
        question: str,
        filters: Dict[str, Any] = None,
        mode: str = "query"
    ) -> Optional[Dict[str, Any]]:
        """获取缓存结果

        Args:
            question: 查询问题
            filters: 过滤条件
            mode: 查询模式

        Returns:
            Dict: 缓存结果，未命中返回None
        """
        filters = filters or {}
        if self._is_disabled():
            self._stats.misses += 1
            return None  # WP-07: 失效失败后的停用窗口内一律miss, 不服务可能过期的旧结果
        cache_key = None
        redis_client = None
        try:
            generation = await self._get_generation(self._tenant_id(filters))
            cache_key = self._generate_cache_key(question, filters, mode, generation)
            redis_client = await self._get_redis()

            # 1. 精确匹配
            result = await redis_client.get(cache_key)
            if result:
                cache_data = json.loads(result)
                if (cache_data.get("generation") == generation
                        and cache_data.get("mode") == mode
                        and self._same_scope(cache_data.get("filters", {}), filters)):
                    self._stats.hits += 1
                    self._update_stats()
                    log.info("cache_hit", key=cache_key[:16] + "...", type="exact")
                    return cache_data.get("result")

            # 2. 语义相似度匹配（如果启用）
            if self.enable_semantic:
                semantic_result = await self._semantic_cache_lookup(question, filters, mode, generation)
                if semantic_result:
                    self._stats.hits += 1
                    self._update_stats()
                    log.info("cache_hit", type="semantic", similarity=semantic_result.get("similarity"))
                    return semantic_result["result"]

            # 3. 未命中
            self._stats.misses += 1
            self._update_stats()
            log.info("cache_miss", key=cache_key[:16] + "...")
            return None

        except Exception as e:
            log.warning("cache_get_failed", error=str(e))
            self._stats.misses += 1
            return None

    async def set(
        self,
        question: str,
        result: Dict[str, Any],
        filters: Dict[str, Any] = None,
        mode: str = "query",
        ttl: Optional[int] = None,
        generation: Optional[str] = None,
    ) -> bool:
        """设置缓存结果

        Args:
            question: 查询问题
            result: 查询结果
            filters: 过滤条件
            mode: 查询模式
            ttl: 过期时间（可选）
            generation: 开始计算时的世代(FIX-05 CAS) — 调用方在计算前用current_generation()取值带入;
                写入前重读当前世代, 不一致(计算期间发生过上传/删除失效)则跳过写入,
                旧答案绝不得落进新世代被后续查询命中. None=写前取当前世代(旧行为).

        Returns:
            bool: 是否设置成功
        """
        filters = filters or {}
        if self._is_disabled():
            return False  # WP-07: 停用窗口内不写(避免新写入落在不可失效的旧世代上)
        try:
            tenant_id = self._tenant_id(filters)
            if generation is None:
                generation = await self._get_generation(tenant_id)
            else:
                current = await self._get_generation(tenant_id)
                if current != generation:
                    log.info("cache_set_skipped_stale_generation", tenant_id=tenant_id,
                             start_generation=generation, current_generation=current)
                    return False  # FIX-05: 计算期间世代已推进 → 本结果是旧世代答案, 不得写入
            cache_key = self._generate_cache_key(question, filters, mode, generation)
            redis_client = await self._get_redis()

            # 序列化结果
            cache_data = {
                "question": question,
                "result": result,
                "filters": self._normalize_value(filters),
                "mode": mode,
                "generation": generation,
                "timestamp": datetime.now().isoformat(),
                "ttl": ttl or self.ttl
            }

            # 检查缓存大小，必要时清理
            await self._ensure_cache_size()

            # 存储到Redis
            cache_ttl = ttl or self.ttl
            await redis_client.setex(
                cache_key,
                cache_ttl,
                json.dumps(cache_data)
            )

            # 更新统计
            self._stats.size += 1
            self._update_stats()

            log.info("cache_set", key=cache_key[:16] + "...", ttl=cache_ttl)
            return True

        except Exception as e:
            log.warning("cache_set_failed", error=str(e))
            return False

    async def invalidate(
        self,
        question: str,
        filters: Dict[str, Any] = None,
        mode: str = "query"
    ) -> bool:
        """使缓存失效

        Args:
            question: 查询问题
            filters: 过滤条件
            mode: 查询模式

        Returns:
            bool: 是否删除成功
        """
        filters = filters or {}
        try:
            generation = await self._get_generation(self._tenant_id(filters))
            cache_key = self._generate_cache_key(question, filters, mode, generation)
            redis_client = await self._get_redis()

            # 删除当前世代的精确缓存
            await redis_client.delete(cache_key)
            log.info("cache_invalidated", key=cache_key[:16] + "...")
            return True

        except Exception as e:
            log.warning("cache_invalidate_failed", error=str(e))
            return False

    async def _semantic_cache_lookup(
        self,
        question: str,
        filters: Dict[str, Any],
        mode: str,
        generation: str,
    ) -> Optional[Dict[str, Any]]:
        """语义相似度缓存查找

        Args:
            question: 查询问题
            filters: 过滤条件
            mode: 查询模式

        Returns:
            Dict: 缓存结果（包含相似度分数）
        """
        # 这里简化实现：在实际应用中需要向量相似度计算
        # 使用简单的关键词匹配作为替代
        # ponytail: 已知缺陷(评审20261126, 默认已关闭enable_semantic): 关键词集合无序 —
        # "北京到上海"与"上海到北京"、"支持持久化"与"不支持持久化"关键词完全一致, 必然误命中。
        # 升级路径: 问题向量化+ANN(参照GPTCache), 见设计讨论 roadmap B2。

        try:
            # 获取偏好学习器
            # 注意：这里需要传递redis_client，暂时跳过
            # learner = get_preference_learner()

            # 提取查询关键词
            keywords = self._extract_keywords(question)

            # 扫描所有查询缓存键
            redis_client = await self._get_redis()
            pattern = "query_cache:*"

            async for key in redis_client.scan_iter(match=pattern, count=100):
                try:
                    cached = await redis_client.get(key)
                    if not cached:
                        continue

                    cache_data = json.loads(cached)
                    if (str(cache_data.get("generation")) != str(generation)
                            or cache_data.get("mode") != mode
                            or not self._same_scope(cache_data.get("filters", {}), filters)):
                        continue
                    cached_question = cache_data.get("question", "")

                    # 计算关键词重叠度
                    cached_keywords = self._extract_keywords(cached_question)
                    overlap = len(set(keywords) & set(cached_keywords))

                    if overlap >= 2:  # 至少2个关键词匹配
                        similarity = min(overlap / max(len(keywords), len(cached_keywords)), 0.95)

                        if similarity >= self.semantic_threshold:
                            return {
                                "result": cache_data["result"],
                                "similarity": similarity,
                                "cache_key": key
                            }

                except Exception:
                    continue

            return None

        except Exception as e:
            log.warning("semantic_cache_lookup_failed", error=str(e))
            return None

    async def _invalidate_semantic_cache(
        self,
        question: str,
        filters: Dict[str, Any],
        mode: str,
    ) -> None:
        """语义缓存通过租户世代失效，无需枚举问题哈希."""
        await self.bump_generation(self._tenant_id(filters))

    def _extract_keywords(self, text: str) -> List[str]:
        """提取关键词（简化版本）

        Args:
            text: 输入文本

        Returns:
            List[str]: 关键词列表
        """
        # 简单实现：分词+去重
        # 在实际应用中可以用更复杂的NLP
        import jieba
        try:
            words = jieba.cut(text)
            stopwords = {"的", "是", "在", "和", "与", "或", "等", "了", "有", "不", "怎么", "什么", "如何", "为什么"}
            keywords = [w for w in words if len(w) > 1 and w not in stopwords]
            return list(set(keywords))[:10]  # 最多10个关键词
        except Exception:
            # 如果jieba不可用，回退到简单分词
            words = text.replace("？", "").replace("？", "").split()
            return [w for w in words if len(w) > 2][:10]

    async def _ensure_cache_size(self) -> None:
        """确保缓存大小在限制内"""
        redis_client = await self._get_redis()

        # 获取当前缓存大小
        pattern = "query_cache:*"
        current_size = 0

        async for key in redis_client.scan_iter(match=pattern, count=100):
            current_size += 1

        # 如果超过最大大小，删除最老的缓存
        if current_size >= self.max_size:
            excess_count = current_size - self.max_size + 1

            # 获取所有缓存键并按时间排序
            cache_keys = []
            async for key in redis_client.scan_iter(match=pattern, count=100):
                try:
                    ttl = await redis_client.ttl(key)
                    cache_keys.append((key, ttl))
                except Exception:
                    continue

            # 按TTL排序，删除即将过期的缓存
            cache_keys.sort(key=lambda x: x[1] if x[1] > 0 else 999999)

            # 删除excess_count个最老的缓存
            for key, _ in cache_keys[:excess_count]:
                await redis_client.delete(key)
                self._stats.evictions += 1

    def _update_stats(self) -> None:
        """更新统计信息"""
        total = self._stats.hits + self._stats.misses
        if total > 0:
            self._stats.hit_rate = self._stats.hits / total

    async def get_stats(self) -> CacheStats:
        """获取缓存统计信息

        Returns:
            CacheStats: 统计信息
        """
        return self._stats

    async def reset_stats(self) -> None:
        """重置统计信息"""
        self._stats = CacheStats()

    async def clear_all(self) -> int:
        """清空所有缓存

        Returns:
            int: 清空的缓存数量
        """
        redis_client = await self._get_redis()
        pattern = "query_cache:*"

        count = 0
        async for key in redis_client.scan_iter(match=pattern, count=1000):
            await redis_client.delete(key)
            count += 1

        await self.reset_stats()
        log.info("cache_cleared", count=count)
        return count


class HybridCache:
    """混合缓存管理器 — 查询缓存门面.
    ponytail: DocumentCache已删(评审P2: 185行无任何调用方的死代码, 文档内容本就经Qdrant payload零IO直取)."""

    def __init__(
        self,
        redis_url: str = "redis://localhost:6379",
        query_cache_ttl: int = 3600,
        enable_semantic: bool = False,  # ponytail: 透传QueryCache(默认关, 见QueryCache注释)
    ):
        self.query_cache = QueryCache(
            redis_url=f"{redis_url}/1",
            ttl=query_cache_ttl,
            enable_semantic=enable_semantic,
        )

    async def get_query_result(
        self,
        question: str,
        filters: Dict[str, Any] = None,
        mode: str = "query"
    ) -> Optional[Dict[str, Any]]:
        """获取查询结果缓存"""
        return await self.query_cache.get(question, filters or {}, mode)

    async def current_generation(self, filters: Dict[str, Any] = None) -> str:
        """FIX-05: 读取当前世代(查询开始前调用, 结果带入set做CAS, 防旧答案污染新世代)."""
        return await self.query_cache._get_generation(self.query_cache._tenant_id(filters or {}))

    async def set_query_result(
        self,
        question: str,
        result: Dict[str, Any],
        filters: Dict[str, Any] = None,
        mode: str = "query",
        generation: Optional[str] = None,
    ) -> bool:
        """设置查询结果缓存(generation=计算开始时的世代, CAS防跨世代污染)."""
        return await self.query_cache.set(question, result, filters or {}, mode,
                                          generation=generation)

    async def invalidate_query(
        self,
        question: str,
        filters: Dict[str, Any] = None,
        mode: str = "query"
    ) -> bool:
        """使单个查询缓存失效."""
        return await self.query_cache.invalidate(question, filters or {}, mode)

    async def invalidate_scope(self, tenant_id: str = "default") -> int:
        """使租户范围内的查询缓存失效，包括语义缓存候选."""
        return await self.query_cache.bump_generation(tenant_id)

    async def get_stats(self) -> CacheStats:
        """获取缓存统计"""
        return await self.query_cache.get_stats()

    async def clear_all(self) -> int:
        """清空所有缓存"""
        return await self.query_cache.clear_all()


# 全局单例
_hybrid_cache = None


def get_hybrid_cache(
    redis_url: str = None,
    mysql: Any = None,
    **kwargs
) -> HybridCache:
    """获取混合缓存管理器单例

    Args:
        redis_url: Redis连接URL
        mysql: MySQLStore(FIX-05) — 首次传入即绑定DB权威世代(CacheEpochRepository);
               之后调用不重复绑定(同进程共享一个池). 不传→回落Redis世代(旧语义/裸实例).

    Returns:
        HybridCache: 实例
    """
    global _hybrid_cache

    from src.core.config import get_settings
    settings = get_settings()

    if _hybrid_cache is None:
        _hybrid_cache = HybridCache(
            redis_url=redis_url or settings.redis_url,
            enable_semantic=settings.cache_semantic_enabled,  # ponytail: env CACHE_SEMANTIC_ENABLED, 默认false
            **kwargs
        )
    if mysql is not None and _hybrid_cache.query_cache.epoch_store is None:
        from src.storage.repositories import CacheEpochRepository
        _hybrid_cache.query_cache.epoch_store = CacheEpochRepository(mysql)

    return _hybrid_cache


__all__ = [
    "QueryCache",
    "HybridCache",
    "get_hybrid_cache"
]
