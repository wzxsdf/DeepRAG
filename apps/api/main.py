# ponytail: 最小化API, 挂载路由; lifespan装配共享resources

import time

from fastapi import Depends, FastAPI
from fastapi.middleware.cors import CORSMiddleware

from src.core.config import get_settings
from src.core.lifespan import get_resources, lifespan
from src.core.logging import setup_logging

from .admin import router as admin_router
from .auth import router as auth_router
from .conversations import router as conversations_router
from .documents import router as documents_router
from .kb import router as kb_router
from .monitor import router as monitor_router
from .query import router as query_router
from .uploads_local import router as uploads_local_router

setup_logging()  # ponytail: 尽早配置structlog(任何log前)


def _api_version() -> str:
    """WP-10: 版本单源 — 包元数据(pyproject), 未安装(源码直跑)回退1.0.1. 修与pyproject漂移."""
    from importlib.metadata import PackageNotFoundError, version
    try:
        return version("deeprag")
    except PackageNotFoundError:
        return "1.0.1"


app = FastAPI(
    title="DeepRAG API",
    description="""
## DeepRAG - Agentic RAG 智能问答系统

基于 CRAG 纠正式检索增强生成的 Agentic RAG 系统，支持多模式问答、知识库管理、流式输出。

### 核心功能

* **智能问答** - 三种模式(快速/知识库/智能体)，支持多轮对话和引用追溯
* **知识库管理** - 文档上传、解析、入库、删除全生命周期
* **流式输出** - SSE实时推送Agent思考过程和答案
* **用户级知识库隔离** - 单默认租户 + KB owner_id归属隔离(WP-01: 公共库只读; 真正多租户在路线图)

### 查询模式

| 模式 | 说明 | 适用场景 |
|------|------|----------|
| `quick` | 快速问答 | 简单问题、闲聊 |
| `kb` | 知识库问答 | 事实查询、文档检索 |
| `agent` | 智能体 | 复杂任务、多源编排 |

### 答案来源标识

* `kb_grounded` - 知识库(已引用)
* `tool` - 工具调用(实时数据)
* `planned` - 多源编排
* `non_kb` - 非知识库
* `fallback_unverified` - 常识(未验证)
* `refused` - 拒绝回答
""",
    version=_api_version(),
    docs_url="/docs",
    redoc_url="/redoc",
    openapi_url="/openapi.json",
    openapi_tags=[
        {"name": "auth", "description": "用户认证(JWT登录/注册)"},
        {"name": "admin", "description": "管理员：用户/邀请码/审计（需 admin 角色）"},
        {"name": "query", "description": "智能问答(单轮/流式/多轮)"},
        {"name": "conversations", "description": "对话历史管理"},
        {"name": "knowledge-base", "description": "知识库管理(增删改查)"},
        {"name": "documents", "description": "文档管理(上传/解析/删除)"},
        {"name": "monitor", "description": "系统监控(健康检查/统计)"},
    ],
    lifespan=lifespan
)
# ponytail: CORS允许来源配置化(20261204, env API_CORS_ORIGINS逗号分隔) — 原写死localhost, 前端部署到
# 任何其他域名都需要改代码。allow_credentials=True要求来源显式列出(不能通配*)
_cors_origins = [o.strip() for o in get_settings().api_cors_origins.split(",") if o.strip()]
app.add_middleware(CORSMiddleware,
    allow_origins=_cors_origins or ["http://localhost:5173"],
    allow_credentials=True, allow_methods=["*"], allow_headers=["*"])


@app.middleware("http")
async def request_id_middleware(request, call_next):
    """架构优化④: 每请求生成request_id(structlog contextvars贯穿所有节点日志) + X-Request-Id回传."""
    from src.core.logging import new_request_id
    from src.ops import telemetry

    rid = new_request_id()
    started = time.perf_counter()
    status_code = 500
    try:
        response = await call_next(request)
        status_code = response.status_code
        response.headers["X-Request-Id"] = rid
        return response
    finally:
        try:
            telemetry.record_http(status_code, (time.perf_counter() - started) * 1000)
        except Exception:
            pass


app.include_router(auth_router)
app.include_router(admin_router)
app.include_router(monitor_router)
app.include_router(conversations_router)
app.include_router(documents_router)
app.include_router(kb_router)
app.include_router(query_router)
app.include_router(uploads_local_router)  # ponytail: local存储后端的预签名承接(OSS模式下各路由404)


@app.get("/")
async def root():
    return {"status": "ok", "message": "DeepRAG API"}


@app.get("/health")
async def health(res=Depends(get_resources)):
    """依赖健康(ping共享resources). 兼容旧监控; 语义化探针见 /health/live与/health/ready(WP-07)."""
    status = {"api": "ok", "mysql": "unknown", "qdrant": "unknown"}
    try:
        async with res.mysql.pool.acquire() as conn:
            async with conn.cursor() as cur:
                await cur.execute("SELECT 1")
        status["mysql"] = "ok"
    except Exception as e:
        status["mysql"] = f"error: {type(e).__name__}"
    try:
        res.qdrant.client.get_collection(res.qdrant.collection_name)
        status["qdrant"] = "ok"
    except Exception as e:
        status["qdrant"] = f"error: {type(e).__name__}"
    return status


@app.get("/health/live")
async def health_live():
    """WP-07存活探针: 仅进程自身(不碰依赖) — compose/编排器liveness用."""
    return {"status": "ok"}


@app.get("/health/ready")
async def health_ready(res=Depends(get_resources)):
    """WP-07就绪探针: 必选依赖(MySQL/Qdrant/当前对象存储)全部可用才200, 任一故障503.
    Redis是可选加速项不参与(缓存故障走fail-open降级, 不代表服务不可用).
    短超时+不泄露凭据/堆栈(只报组件名)."""
    import asyncio

    async def _check_mysql() -> str | None:
        try:
            async with asyncio.timeout(3):
                async with res.mysql.pool.acquire() as conn:
                    async with conn.cursor() as cur:
                        await cur.execute("SELECT 1")
            return None
        except Exception:
            return "mysql"

    async def _check_qdrant() -> str | None:
        try:
            async with asyncio.timeout(3):
                # FIX-08(容器实启发现): 就绪探针必须查"服务可达"(get_collections)而非"collection存在"
                # — collection由首次入库ensure_collection懒创建, 全新部署在此前永远503,
                # compose的web按ready等待会死锁(web永远不起)
                await asyncio.to_thread(res.qdrant.client.get_collections)
            return None
        except Exception:
            return "qdrant"

    async def _check_oss() -> str | None:
        try:
            async with asyncio.timeout(3):
                if not await res.oss.health():
                    return "object_storage"
            return None
        except Exception:
            return "object_storage"

    failed = [f for f in await asyncio.gather(_check_mysql(), _check_qdrant(), _check_oss()) if f]
    if failed:
        from fastapi import HTTPException
        raise HTTPException(503, detail={"status": "unready", "unavailable": failed})
    return {"status": "ready"}


if __name__ == "__main__":
    import uvicorn

    from src.core.config import get_settings
    s = get_settings()
    uvicorn.run(app, host=s.api_host, port=s.api_port)
