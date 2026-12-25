# ponytail: 依赖装配 — FastAPI lifespan 初始化共享resources(mysql连接池), Depends注入
# 取代全局可变单例(query.py _retriever/_graph) + 模块级new(documents oss_store) + 每端点new+connect+close
import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

from fastapi import Depends, FastAPI, Request

from src.agents.graph import build_graph
from src.core.config import Settings, get_settings
from src.core.llm import ModelGateway, get_gateway
from src.retrieval.hybrid import HybridRetriever
from src.storage.factory import build_object_store
from src.storage.mysql import MySQLStore
from src.storage.qdrant_store import QdrantWriter
from src.storage.repositories import (
    ConversationRepository,
    DocumentRepository,
    KBRepository,
    UserRepository,
)


@dataclass
class AppResources:
    """应用级共享资源(启动时建一次, 所有端点经 Depends 取)."""
    settings: Settings
    mysql: MySQLStore      # 共享连接池(不再每端点 connect/close)
    qdrant: QdrantWriter
    oss: Any               # 对象存储(20261204: OssStore|LocalObjectStore, 按STORAGE_BACKEND装配)
    gateway: ModelGateway  # 统一LLM入口(实例=get_gateway()单例, 与agents/llm.py同源; langfuse trace)
    retriever: HybridRetriever
    graph: Any             # compiled langgraph
    memory_manager: Any = None  # 短期记忆治理器(P0); None=未启用(向后兼容)
    long_term_store: Any = None  # 长期记忆存储(P1); None=未启用(读闭环跳过)
    fact_store: Any = None       # 实体记忆存储(P2); None=未启用(用户画像跳过)
    memory_writer: Any = None    # 记忆写入器(P2); None=未启用(写闭环跳过)
    memory_queue: Any = None     # 写闭环持久化队列(A1); None=未启用(入队跳过)
    consolidator: Any = None     # 记忆整合器(P3); None=未启用(整合跳过)


def _ensure_jwt_secret(s: Settings):
    """JWT密钥fail-fast(20261204安全修复): JWT_SECRET未配置时拒绝启动。
    旧行为静默回落src/security/auth.py里的公开开发默认值 — 任何拿到源码的人都能伪造任意用户token。
    单测/脚本不经过lifespan, auth.py的开发兜底仅限这些非服务场景。"""
    if not s.jwt_secret:
        raise RuntimeError(
            "JWT_SECRET 未配置: 拒绝使用公开默认密钥启动。请在 .env 设置 JWT_SECRET"
            "(生成: python -c \"import secrets; print(secrets.token_urlsafe(48))\")")


_INSECURE_JWT_SECRETS = {"deeprag-dev-secret-change-in-prod", "secret", "changeme", "dev"}
_INSECURE_DB_PASSWORDS = {"", "deeprag_dev", "root", "password", "changeme", "mysql"}


def _validate_production_settings(s: Settings):
    """v1.1 生产 profile 的 fail-fast 校验；本地 development 路径保持 v1.0 行为。

    生产模板必须显式设置 APP_ENV=production。这里拒绝把示例口令、localhost 回调地址、
    开放注册和演示数据带进公网环境；错误只说明配置名，不回显密钥值。
    """
    from urllib.parse import urlparse

    env = (s.app_env or "development").strip().lower()
    if env not in {"development", "production"}:
        raise RuntimeError("APP_ENV 只支持 development 或 production")
    if env != "production":
        return
    placeholder_markers = ("replace", "changeme", "change-me", "placeholder", "example")
    def looks_placeholder(value: str) -> bool:
        low = (value or "").lower()
        return not low or any(m in low for m in placeholder_markers)
    if (len(s.jwt_secret or "") < 32 or s.jwt_secret.lower() in _INSECURE_JWT_SECRETS
            or looks_placeholder(s.jwt_secret)):
        raise RuntimeError("生产环境要求至少 32 字符的随机 JWT_SECRET，拒绝示例/弱密钥启动")
    if not s.public_base_url:
        raise RuntimeError("生产环境必须设置 PUBLIC_BASE_URL（如 https://rag.example.com）")
    parsed = urlparse(s.public_base_url)
    if (parsed.scheme != "https" or not parsed.hostname
            or parsed.hostname in {"localhost", "127.0.0.1", "::1"}
            or parsed.query or parsed.fragment or parsed.path not in {"", "/"}):
        raise RuntimeError("生产环境 PUBLIC_BASE_URL 必须是无路径的 https 公网根地址")
    if s.seed_demo:
        raise RuntimeError("生产环境禁止 SEED_DEMO=true（演示库面向所有登录用户只读可见）")
    if (s.registration_mode or "open").lower() not in {"invite", "closed"}:
        raise RuntimeError("生产环境 REGISTRATION_MODE 只能是 invite 或 closed")
    if (s.mysql_password.lower() in _INSECURE_DB_PASSWORDS or len(s.mysql_password) < 12
            or looks_placeholder(s.mysql_password)):
        raise RuntimeError("生产环境 MYSQL_PASSWORD 必须是长度至少 12 的非默认随机密码")
    if len(s.redis_password or "") < 12 or looks_placeholder(s.redis_password):
        raise RuntimeError("生产环境 REDIS_PASSWORD 必须是长度至少 12 的非默认随机密码")
    if len(s.qdrant_api_key or "") < 12 or looks_placeholder(s.qdrant_api_key):
        raise RuntimeError("生产环境 QDRANT_API_KEY 必须是长度至少 12 的非占位随机密钥")
    origins = [o.strip() for o in s.api_cors_origins.split(",") if o.strip()]
    if any("localhost" in o or "127.0.0.1" in o or o == "*" for o in origins):
        raise RuntimeError("生产环境 API_CORS_ORIGINS 不能包含 localhost 或通配符")
    if s.storage_backend == "local":
        base = s.public_base_url.rstrip("/")
        if not base:
            raise RuntimeError("本地对象后端在生产环境需要 PUBLIC_BASE_URL 生成上传/预览地址")
    if s.query_monthly_cost_budget_micros <= 0 or s.global_monthly_cost_budget_micros <= 0:
        raise RuntimeError("生产环境必须设置正的用户月费用额度与全站月费用上限（QUERY_MONTHLY_COST_BUDGET_MICROS / GLOBAL_MONTHLY_COST_BUDGET_MICROS）")
    try:
        import json
        prices = json.loads(s.usage_price_table_json or "")
    except (ValueError, TypeError):
        prices = None
    if not isinstance(prices, dict) or not prices:
        raise RuntimeError("生产环境必须配置 USAGE_PRICE_TABLE_JSON 模型价格表，费用预算才能生效")


_KNOWN_ENV_EXTRA = {"MYSQL_DATABASE", "MYSQL_DB", "DEEPRAG_ENV_FILE", "DEEPRAG_MCP_TOKEN"}  # 别名/子命令用键(字段名之外合法)


def _warn_unknown_env():
    """WP-08: Settings.extra='ignore'会静默吞掉拼写错误的配置键 — 启动时对本服务前缀的
    未识别键告警(只提示不拒绝, 兼容存量.env; 系统变量与*_FILE类key不受影响)."""
    import os

    from src.core.logging import log
    prefixes = ("MYSQL_", "REDIS_", "QDRANT_", "OSS_", "LOCAL_", "STORAGE_", "LITELLM_", "EMBEDDING_",
                "TAVILY_", "CHAT_", "API_", "JWT_", "MCP_", "AUTH_", "SEED_", "QUERY_", "WORKER_",
                "JOB_", "UPLOAD_", "DEEPRAG_", "MEMORY_", "LONGBENCH_", "APP_", "TRUST_")
    known = {f.upper() for f in Settings.model_fields} | _KNOWN_ENV_EXTRA
    unknown = sorted(k for k in os.environ
                     if k.startswith(prefixes) and k not in known and not k.endswith("_FILE"))
    if unknown:
        log.warning("unknown_env_keys", keys=unknown,
                    hint="这些键未被Settings识别(可能是拼写错误或已废弃), 请对照.env.example")


@asynccontextmanager
async def lifespan(app: FastAPI):
    # ponytail: 启动建共享resources(mysql建池一次); 停止关池
    s = get_settings()
    _ensure_jwt_secret(s)
    _validate_production_settings(s)
    _warn_unknown_env()  # WP-08: 配置拼写错误可发现
    mysql = MySQLStore(cfg=s.mysql_cfg)
    await mysql.connect()
    # ponytail: 阶段4 — 启动收敛运行时DDL(users补name/password_hash列 + conversation_messages建表), 替代路由每次_ensure_*
    await UserRepository(mysql).ensure_schema()
    await ConversationRepository(mysql).ensure_schema()
    await KBRepository(mysql).ensure_schema()  # P3: knowledge_bases补owner_id列(幂等)
    await DocumentRepository(mysql).ensure_schema()  # 架构优化③: documents/versions/chunks幂等补索引
    # WP-08: 版本化迁移(schema_migrations记录) — 升级路径统一入口
    # FIX-02: 与init-db共享同一安全实现(专用连接持锁/重读/同连接DDL/释放); 锁等待超时fail-fast
    from src.core.logging import log
    from src.storage.migrations import MigrationLockError, apply_pending_migrations
    try:
        await apply_pending_migrations(mysql, lock_timeout=s.migration_lock_timeout_seconds)
    except MigrationLockError as e:
        log.error("migration_lock_failed", error=str(e),
                  hint="另一实例可能正在长时间迁移; 排除后重启本实例")
        raise
    qdrant = QdrantWriter(cfg=s.qdrant_cfg)
    oss = build_object_store(s)  # ponytail: 按STORAGE_BACKEND装配(oss|local), 不再硬绑OssStore
    gateway = get_gateway()  # ponytail: 阶段2 — 启动触发ModelGateway初始化(缓存预热+langfuse handler+日志), 与agents/llm.py共用单例
    # ponytail: 阶段5 — retriever注入共享实例(不再retriever内重复new)
    retriever = HybridRetriever(qdrant=qdrant, oss=oss, mysql=mysql, settings=s)
    # ponytail: P0 — 短期记忆治理器(即插即用; config.memory_enabled=False则不注入, query.py跳过治理)
    memory_manager = _build_memory_manager(s)
    # ponytail: P1 — 长期记忆存储(即插即用; memory_long_term_enabled=False则不注入, graph读闭环跳过)
    long_term_store = _build_long_term_store(s)
    # ponytail: P2 — 实体记忆存储(即插即用) + 记忆写入器(写闭环)
    fact_store = _build_fact_store(s, mysql)
    memory_writer = _build_memory_writer(s, fact_store, long_term_store)
    if fact_store is not None:
        await fact_store.ensure_schema()  # 建user_facts表
    # ponytail: A1 — 写闭环持久化队列(替代create_task, 防崩溃丢记忆) + worker消费
    memory_queue = _build_memory_queue(s, mysql)
    write_task = None
    if memory_queue is not None:
        await memory_queue.ensure_schema()
        if memory_writer is not None and s.memory_write_interval > 0:
            write_task = asyncio.create_task(_write_consume_loop(memory_queue, memory_writer, s.memory_write_interval))
    # ponytail: P3 — 记忆整合器(即插即用) + 可选后台定时任务
    consolidator = _build_consolidator(s, long_term_store)
    consolidate_task = None
    if consolidator is not None and s.memory_consolidate_interval > 0:
        consolidate_task = asyncio.create_task(_consolidate_loop(consolidator, s.memory_consolidate_interval))
    # ponytail: C(20261204) — SEED_DEMO=true时后台灌入golden演示语料到default库(不阻塞启动; 库非空则跳过)
    seed_task = None
    if s.seed_demo:
        seed_task = asyncio.create_task(_seed_demo_task(mysql, qdrant, oss, s))
    # WP-02: 过期票据/半传孤儿对象周期清理(0=关闭)
    cleanup_task = None
    if s.upload_cleanup_interval_seconds > 0:
        cleanup_task = asyncio.create_task(_upload_cleanup_loop(mysql, oss, s.upload_cleanup_interval_seconds))
    app.state.resources = AppResources(
        settings=s, mysql=mysql, qdrant=qdrant, oss=oss, gateway=gateway,
        retriever=retriever, graph=build_graph(retriever, memory_store=long_term_store, fact_store=fact_store,
                                               context_max_chars=s.memory_context_max_chars),
        memory_manager=memory_manager, long_term_store=long_term_store,
        fact_store=fact_store, memory_writer=memory_writer, memory_queue=memory_queue, consolidator=consolidator,
    )
    yield
    if seed_task is not None:
        seed_task.cancel()  # ponytail: 关停演示语料灌入(未完成即停)
    if cleanup_task is not None:
        cleanup_task.cancel()  # WP-02: 关停上传孤儿清理
    if consolidate_task is not None:
        consolidate_task.cancel()  # ponytail: 关停后台整合任务
    if write_task is not None:
        write_task.cancel()  # ponytail: 关停写队列消费worker
    await mysql.close()


async def _seed_demo_task(mysql, qdrant, oss, settings: Settings):
    """演示语料灌入(后台一次性): default库为空时灌golden语料, 失败只告警不拖垮API."""
    from src.core.logging import log
    try:
        from apps.worker.seed_demo import seed_demo_if_empty
        await seed_demo_if_empty(mysql, qdrant, oss, settings)
    except asyncio.CancelledError:
        raise
    except Exception as e:
        log.warning("seed_demo_failed", error=type(e).__name__, msg=str(e))


async def _upload_cleanup_loop(mysql, oss, interval: int):
    """WP-02: 周期清理过期上传票据+半传孤儿对象. 异常不退出(持续运行)."""
    from apps.api.documents import cleanup_expired_uploads
    from src.core.logging import log
    await asyncio.sleep(interval)  # 启动先等一轮(避免启动即跑)
    while True:
        try:
            await cleanup_expired_uploads(mysql, oss)
        except Exception as e:
            log.warning("upload_cleanup_loop_error", error=type(e).__name__, msg=str(e))
        await asyncio.sleep(interval)


async def _write_consume_loop(queue, writer, interval: int):
    """A1 写队列消费worker: 每 interval 秒拉 pending → writer.write → 标记done/failed。

    持久化保证: 进程崩溃重启后, 未消费的 pending 继续被处理(队列在MySQL)。
    """
    from src.core.logging import log
    await asyncio.sleep(interval)  # 启动先等一轮
    while True:
        try:
            items = await queue.fetch_pending(limit=10)
            for item in items:
                try:
                    await writer.write(item.user_id, item.question, item.answer, item.source)
                    await queue.mark_done(item.id)
                except Exception as e:
                    # ponytail: writer.write 内部已 try/except, 到这里属非预期; 记录并重试
                    log.warning("memory_consume_item_error", qid=item.id, error=type(e).__name__, msg=str(e))
                    await queue.mark_failed(item.id, str(e))
        except Exception as e:
            log.warning("memory_consume_loop_error", error=type(e).__name__, msg=str(e))
        await asyncio.sleep(interval)


async def _consolidate_loop(consolidator, interval: int):
    """P3 后台整合循环: 每 interval 秒全量整合一次。异常不退出(持续运行)。"""
    from src.core.logging import log
    await asyncio.sleep(interval)  # 启动后先等一轮(避免启动即跑)
    while True:
        try:
            await consolidator.consolidate_all()
        except Exception as e:
            log.warning("memory_consolidate_loop_error", error=type(e).__name__, msg=str(e))
        await asyncio.sleep(interval)


def _build_memory_manager(settings: Settings):
    """按配置构建短期记忆治理器。enabled=False 返回 None(即插即用: 不注入=不治理)。"""
    from src.memory.short_term import ShortTermMemoryManager, set_short_term_manager
    cfg = settings.memory_config
    if not cfg.enabled:
        return None
    manager = ShortTermMemoryManager(config=cfg)
    set_short_term_manager(manager)  # 同步模块单例(非web场景/脚本共用)
    return manager


def _build_long_term_store(settings: Settings):
    """按配置构建长期记忆存储。enabled=False 返回 None(即插即用: 不注入=读闭环跳过)。"""
    if not settings.memory_long_term_enabled:
        return None
    from src.memory.long_term import LongTermMemoryStore
    return LongTermMemoryStore(qdrant_cfg=settings.qdrant_cfg,
                               decay_lambda=settings.memory_decay_lambda,
                               max_per_user=settings.memory_max_per_user)


def _build_fact_store(settings: Settings, mysql: MySQLStore):
    """按配置构建实体记忆存储。P2 实体记忆读侧需长期记忆开关联动。"""
    if not settings.memory_long_term_enabled:
        return None
    from src.memory.user_facts import UserFactStore
    return UserFactStore(mysql)


def _build_memory_writer(settings: Settings, fact_store, long_term_store):
    """按配置构建记忆写入器。memory_auto_write=False 返回 None(即插即用: 不注入=不沉淀)。"""
    if not settings.memory_auto_write:
        return None
    from src.memory.writer import MemoryWriter
    return MemoryWriter(fact_store=fact_store, long_term_store=long_term_store)


def _build_memory_queue(settings: Settings, mysql: MySQLStore):
    """A1: 构建写闭环持久化队列。memory_auto_write=False 返回 None(不入队)。"""
    if not settings.memory_auto_write:
        return None
    from src.memory.queue import MemoryWriteQueue
    return MemoryWriteQueue(mysql)


def _build_consolidator(settings: Settings, long_term_store):
    """按配置构建记忆整合器。long_term_store 为 None(P1未启用)则不整合。"""
    if long_term_store is None:
        return None
    from src.memory.consolidator import MemoryConsolidator
    return MemoryConsolidator(long_term_store=long_term_store,
                              dedup_threshold=settings.memory_dedup_threshold)


def get_resources(request: Request) -> AppResources:
    """FastAPI Depends 入口: 取 app.state.resources."""
    return request.app.state.resources


def get_mysql(res: AppResources = Depends(get_resources)) -> MySQLStore:
    return res.mysql


def get_qdrant(res: AppResources = Depends(get_resources)) -> QdrantWriter:
    return res.qdrant


def get_oss(res: AppResources = Depends(get_resources)):
    """对象存储(OssStore|LocalObjectStore, 按STORAGE_BACKEND装配)."""
    return res.oss


def get_graph(res: AppResources = Depends(get_resources)):
    return res.graph


def get_memory_manager(res: AppResources = Depends(get_resources)):
    """短期记忆治理器(P0). 返回 None=未启用, query.py 据此跳过治理(即插即用)。"""
    return res.memory_manager


def get_memory_writer(res: AppResources = Depends(get_resources)):
    """记忆写入器(P2). 返回 None=未启用, query.py 据此跳过写闭环(即插即用)。"""
    return res.memory_writer


def get_memory_queue(res: AppResources = Depends(get_resources)):
    """写闭环持久化队列(A1). 返回 None=未启用, query.py 据此跳过入队(即插即用)。"""
    return res.memory_queue


def get_long_term_store(res: AppResources = Depends(get_resources)):
    """长期记忆存储(P1). 返回 None=未启用。供 monitor 指标查询。"""
    return res.long_term_store


def get_fact_store(res: AppResources = Depends(get_resources)):
    """实体记忆存储(P2). 返回 None=未启用。供 monitor 指标查询。"""
    return res.fact_store


def get_consolidator(res: AppResources = Depends(get_resources)):
    """记忆整合器(P3). 返回 None=未启用, API 端点据此跳过(即插即用)。"""
    return res.consolidator
