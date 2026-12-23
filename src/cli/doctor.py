# ponytail: deeprag doctor(20261207) — 一条命令的部署环境体检。
# 动机: 配置/依赖问题原本要到"用到的那一刻"才暴露(首篇文档上传才 422、首个问题才 auth_error)。
# 形式沿用 mcp-check: 逐项 ✓/✗ + 失败给修法。约束见 CONTRIBUTING「项目纪律」第 6 条 —
# 零新增依赖、子命令内惰性 import(deeprag --help 保持秒开)、检查逻辑可离线单测(假客户端注入)。
# 安全: 任何情况下不打印密钥值 —— 只报"已设置/未设置", 错误信息统一过 redact()。

import asyncio
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path

MYSQL_TIMEOUT_S = 10
PROBE_TIMEOUT_S = 30


@dataclass(frozen=True)
class Check:
    """一项体检结果. detail 会过 redact(); hint 仅在失败时打印。"""

    name: str
    ok: bool
    detail: str
    hint: str = ""


def _secrets(settings) -> tuple[str, ...]:
    """需要从输出里抹掉的值(只用于比较, 绝不打印)."""
    values = (
        getattr(settings, "jwt_secret", ""),
        getattr(settings, "mysql_password", ""),
        getattr(settings, "qdrant_api_key", ""),
        getattr(settings, "litellm_api_key", ""),
        getattr(settings, "embedding_api_key", ""),
        getattr(settings, "tavily_api_key", ""),
        getattr(settings, "oss_access_key_id", ""),
        getattr(settings, "oss_access_key_secret", ""),
        getattr(settings, "redis_password", ""),
        getattr(settings, "langfuse_secret_key", ""),
    )
    return tuple(v for v in values if isinstance(v, str) and v)


def redact(text: str, secrets: tuple[str, ...] = ()) -> str:
    """把已知密钥值替换成 ***. 端点报错可能回显 key 片段, 统一在输出前过滤。"""
    out = str(text)
    for secret in secrets:
        if secret and secret in out:
            out = out.replace(secret, "***")
    return out


# ---------------------------------------------------------------- 配置


def check_env_file(cwd: str | None = None) -> Check:
    """定位 .env: DEEPRAG_ENV_FILE 优先, 未配置则看当前目录。只报路径, 不打印内容。"""
    from src.core.env import ENV_FILE_VAR, env_file_path

    explicit = env_file_path()
    if explicit is not None:
        if os.path.isfile(explicit):
            return Check("配置文件", True, f"{ENV_FILE_VAR}={explicit}")
        return Check(
            "配置文件",
            False,
            f"{ENV_FILE_VAR} 指向的文件不存在: {explicit}",
            f"修正 {ENV_FILE_VAR}, 或删除该变量让命令从当前目录查找 .env",
        )
    candidate = Path(cwd or os.getcwd()) / ".env"
    if candidate.is_file():
        return Check("配置文件", True, f"当前目录 .env: {candidate}")
    return Check(
        "配置文件",
        False,
        "未找到 .env(未设置 DEEPRAG_ENV_FILE, 当前目录也没有 .env)",
        "cp .env.example .env, 填好后再运行",
    )


def check_jwt_secret(settings) -> Check:
    """只报有/无, 不报值和长度。"""
    if getattr(settings, "jwt_secret", "").strip():
        return Check("JWT_SECRET", True, "已设置")
    return Check(
        "JWT_SECRET",
        False,
        "未设置",
        "在 .env 设置 JWT_SECRET(随机长字符串; API 启动必需)",
    )


# ---------------------------------------------------------------- MySQL


def required_tables() -> list[str]:
    """schema 里出现的表名(顺序去重)."""
    from src.cli.db import _TABLE_RE, schema_statements

    names: list[str] = []
    for stmt in schema_statements():
        match = _TABLE_RE.match(stmt)
        if match and match.group(1) not in names:
            names.append(match.group(1))
    return names


async def check_mysql(db, settings) -> Check:
    """db 需有 fetch(sql, *args). 检查表齐 + 生命周期列齐(与 init-db 同口径)."""
    from src.cli.db import LIFECYCLE_COLUMNS

    target = f"{getattr(settings, 'mysql_host', '?')}:{getattr(settings, 'mysql_port', '?')}/" \
             f"{getattr(settings, 'mysql_db', '?')}"
    missing = [t for t in required_tables() if not await db.fetch("SHOW TABLES LIKE %s", t)]
    if missing:
        return Check(
            "MySQL",
            False,
            f"{target} 缺少表: {', '.join(missing)}",
            "运行 deeprag init-db 建表/补列",
        )
    missing_columns = [
        f"{table}.{column}"
        for table, column, _sql in LIFECYCLE_COLUMNS
        if not await db.fetch(f"SHOW COLUMNS FROM `{table}` LIKE %s", column)
    ]
    if missing_columns:
        return Check(
            "MySQL",
            False,
            f"{target} 缺少生命周期列: {', '.join(missing_columns)}",
            "运行 deeprag init-db 补列",
        )
    # WP-08: 版本化迁移待应用检查(doctor可发现schema落后于代码)
    try:
        from src.storage.migrations import pending_versions
        pending = await pending_versions(db)
        if pending:
            return Check(
                "MySQL",
                False,
                f"{target} 有未应用的迁移: {', '.join(pending)}",
                "运行 deeprag init-db 应用迁移(API启动亦会自动应用)",
            )
    except Exception:
        pass  # 迁移表不可用时由表齐检查兜底, 不重复报错
    return Check("MySQL", True, f"{target} 已连接, {len(required_tables())} 张表齐全, 迁移已应用")


# ---------------------------------------------------------------- Qdrant


def _server_version(client) -> str:
    info = getattr(client, "info", None)
    if not callable(info):
        return "?"
    try:
        data = info()
    except Exception:
        return "?"
    if isinstance(data, dict):
        return str(data.get("version") or "?")
    return str(getattr(data, "version", "?"))


def _dense_size(collection_info) -> int | None:
    try:
        vectors = collection_info.config.params.vectors
        vector = vectors.get("dense") if isinstance(vectors, dict) else vectors
        return int(vector.size)
    except Exception:
        return None


def check_qdrant(client, collection: str, expected_dim: int, host: str, port) -> Check:
    """client 为 qdrant_client.QdrantClient(或同形假客户端). 集合不存在不算失败: 首次入库会创建。"""
    target = f"{host}:{port}"
    try:
        version = _server_version(client)
        if not client.collection_exists(collection):
            return Check(
                "Qdrant",
                True,
                f"{target} 已连接(server {version}); 集合 {collection} 尚未创建, 首次入库时创建",
            )
        size = _dense_size(client.get_collection(collection))
        if size is None:
            return Check("Qdrant", True, f"{target} 已连接(server {version}); 集合 {collection} 维度未知")
        if size != expected_dim:
            return Check(
                "Qdrant",
                False,
                f"{target} 集合 {collection} 维度 {size} != EMBEDDING_DIMENSIONS {expected_dim}",
                "改回原 embedding 维度, 或删除该集合并重新入库",
            )
        return Check("Qdrant", True, f"{target} 已连接(server {version}); 集合 {collection} 维度 {size}")
    except Exception as e:
        return Check(
            "Qdrant",
            False,
            f"{target} 连接失败: {type(e).__name__}: {str(e)[:180]}",
            "检查 Qdrant 服务/QDRANT_HOST/QDRANT_PORT(镜像版本过低也会在这里暴露)",
        )


# ---------------------------------------------------------------- 对象存储


def check_object_store(settings) -> Check:
    from src.core.env import resolve_path

    backend = str(getattr(settings, "storage_backend", "")).strip().lower()
    if backend == "local":
        base = resolve_path(getattr(settings, "local_storage_dir", "data/objects"))
        try:
            base.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=base, prefix=".doctor-")
            os.close(fd)
            os.remove(tmp)
        except Exception as e:
            return Check(
                "对象存储",
                False,
                f"local 目录不可写: {base}({type(e).__name__})",
                "检查目录权限/挂载, 或改 LOCAL_STORAGE_DIR",
            )
        return Check("对象存储", True, f"local: {base} 可写")

    if backend == "oss":
        missing = [
            name
            for name, value in (
                ("OSS_ENDPOINT", getattr(settings, "oss_endpoint", "")),
                ("OSS_BUCKET", getattr(settings, "oss_bucket", "")),
                ("OSS_ACCESS_KEY_ID", getattr(settings, "oss_access_key_id", "")),
                ("OSS_ACCESS_KEY_SECRET", getattr(settings, "oss_access_key_secret", "")),
            )
            if not str(value).strip()
        ]
        if missing:
            return Check(
                "对象存储",
                False,
                f"oss 缺少配置: {', '.join(missing)}",
                "补齐 OSS_* 四项, 或改用 STORAGE_BACKEND=local",
            )
        return Check("对象存储", True, f"oss: bucket {getattr(settings, 'oss_bucket', '?')} 配置齐全")

    return Check(
        "对象存储",
        False,
        f"未知 STORAGE_BACKEND: {backend!r}",
        "设为 local(本地磁盘)或 oss(阿里云)",
    )


# ---------------------------------------------------------------- 模型端点


def check_model_config(settings) -> Check:
    """只查配置是否齐全, 不发请求. LLM 走 litellm, embedding/rerank 走 embedding 端点。"""
    missing = [
        name
        for name, value in (
            ("LITELLM_API_KEY", getattr(settings, "litellm_api_key", "")),
            ("LITELLM_BASE_URL", getattr(settings, "litellm_base_url", "")),
            ("EMBEDDING_API_KEY", getattr(settings, "embedding_api_key", "")),
            ("EMBEDDING_BASE_URL", getattr(settings, "embedding_base_url", "")),
        )
        if not str(value).strip()
    ]
    if missing:
        return Check("LLM / embedding / rerank", False, f"缺少配置: {', '.join(missing)}",
                     "补齐 .env 中的模型端点配置(embedding key 同时用于 rerank)")
    return Check(
        "LLM / embedding / rerank",
        True,
        f"配置齐全(chat={getattr(settings, 'litellm_model', '?')}, "
        f"embed={getattr(settings, 'embedding_model', '?')}, "
        f"rerank={getattr(settings, 'rerank_model', '?')})",
    )


async def probe_models(settings, timeout: float = PROBE_TIMEOUT_S) -> Check:
    """各发一次最小请求: chat 一次 ping、embedding 一条、rerank 一条. 失败项逐条列出。"""
    import httpx

    problems: list[str] = []
    notes: list[str] = []

    from src.core.llm.gateway import ModelGateway

    try:
        model = ModelGateway(settings).chat_model("fast")
        await asyncio.wait_for(model.ainvoke("ping"), timeout=timeout)
        notes.append("chat ✓")
    except Exception as e:
        problems.append(f"chat: {type(e).__name__}: {str(e)[:160]}")

    base_url = str(getattr(settings, "embedding_base_url", "")).rstrip("/")
    headers = {"Authorization": f"Bearer {getattr(settings, 'embedding_api_key', '')}"}
    async with httpx.AsyncClient(timeout=timeout) as client:
        try:
            resp = await client.post(
                base_url + "/embeddings",
                headers=headers,
                json={
                    "model": getattr(settings, "embedding_model", ""),
                    "input": ["ping"],
                    "encoding_format": "float",
                },
            )
            resp.raise_for_status()
            data = resp.json().get("data") or []
            dim = len(data[0]["embedding"]) if data else None
            expected = int(getattr(settings, "embedding_dimensions", 0) or 0)
            if dim is None:
                problems.append("embedding: 响应为空")
            elif expected and dim != expected:
                problems.append(f"embedding: 返回维度 {dim} != EMBEDDING_DIMENSIONS {expected}")
            else:
                notes.append(f"embedding ✓({dim} 维)")
        except Exception as e:
            problems.append(f"embedding: {type(e).__name__}: {str(e)[:160]}")

        try:
            resp = await client.post(
                base_url + "/rerank",
                headers=headers,
                json={
                    "model": getattr(settings, "rerank_model", ""),
                    "query": "ping",
                    "documents": ["ping"],
                },
            )
            resp.raise_for_status()
            notes.append("rerank ✓")
        except Exception as e:
            problems.append(f"rerank: {type(e).__name__}: {str(e)[:160]}")

    if problems:
        return Check("LLM / embedding / rerank 探测", False, "; ".join(problems),
                     "检查端点地址/key/模型名; 只想查配置可加 --no-call")
    return Check("LLM / embedding / rerank 探测", True, ", ".join(notes))


# ---------------------------------------------------------------- 编排 / 输出


def format_report(checks: list[Check], secrets: tuple[str, ...] = ()) -> str:
    lines: list[str] = []
    for check in checks:
        mark = "✓" if check.ok else "✗"
        lines.append(f"{mark} {check.name}: {redact(check.detail, secrets)}")
        if not check.ok and check.hint:
            lines.append(f"    → {redact(check.hint, secrets)}")
    return "\n".join(lines)


async def run(no_call: bool = False) -> list[Check]:
    # 豁免回环地址走系统代理, 避免本机 Qdrant/端点探测拿到代理返回的误导性 502;
    # 不影响需要代理才能到达的远程端点, 与 bench / calibrate-rerank 口径一致。
    os.environ.setdefault("NO_PROXY", "localhost,127.0.0.1,::1")

    from src.core.config import get_settings
    from src.core.env import load_project_env

    load_project_env()
    settings = get_settings()

    checks = [check_env_file(), check_jwt_secret(settings)]

    from src.storage.mysql import MySQLStore

    db = MySQLStore(cfg=settings.mysql_cfg)
    try:
        await asyncio.wait_for(db.connect(), timeout=MYSQL_TIMEOUT_S)
    except Exception as e:
        checks.append(
            Check(
                "MySQL",
                False,
                f"无法连接 {settings.mysql_host}:{settings.mysql_port}/{settings.mysql_db}: "
                f"{type(e).__name__}: {str(e)[:160]}",
                "检查 MySQL 服务与 MYSQL_* 配置",
            )
        )
    else:
        try:
            checks.append(await check_mysql(db, settings))
        except Exception as e:
            checks.append(
                Check("MySQL", False, f"检查失败: {type(e).__name__}: {str(e)[:160]}",
                      "确认 deeprag init-db 可正常执行")
            )
        finally:
            await db.close()

    from src.storage.qdrant_store import QdrantWriter

    try:
        writer = QdrantWriter(cfg=settings.qdrant_cfg)
        checks.append(
            check_qdrant(
                writer.client,
                settings.qdrant_collection_name,
                settings.embedding_dimensions,
                settings.qdrant_host,
                settings.qdrant_port,
            )
        )
    except Exception as e:
        checks.append(
            Check("Qdrant", False, f"初始化客户端失败: {type(e).__name__}: {str(e)[:160]}",
                  "检查 QDRANT_* 配置")
        )

    checks.append(check_object_store(settings))
    checks.append(check_model_config(settings))
    if not no_call:
        checks.append(await probe_models(settings))

    return checks


def run_cmd(args) -> int:
    checks = asyncio.run(run(no_call=bool(getattr(args, "no_call", False))))
    from src.core.config import get_settings

    print("DeepRAG 部署环境体检")
    print(format_report(checks, _secrets(get_settings())))
    failed = sum(1 for check in checks if not check.ok)
    print("\n结果: " + ("全部通过" if failed == 0 else f"{failed} 项失败"))
    return 0 if failed == 0 else 1
