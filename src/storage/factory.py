# ponytail: 对象存储工厂(20261204) — 按STORAGE_BACKEND装配, 替代散落的直接OssStore构造。
# 收口点: lifespan / HybridRetriever兜底 / ingestion_core(原os.getenv手搭OssStore三处)。

from src.core.config import OSSCfg, Settings
from src.core.env import resolve_path

from .protocol import ObjectStore


def build_object_store(settings: Settings) -> ObjectStore:
    """按settings.storage_backend构造对象存储: oss=阿里云(默认) | local=本地磁盘(零云依赖)."""
    if settings.storage_backend == "local":
        from .local_store import LocalObjectStore
        # ponytail: 相对目录以DEEPRAG_ENV_FILE所在目录为基准(未配置则相对CWD) — MCP从任意目录启动落同一位置
        return LocalObjectStore(base_dir=str(resolve_path(settings.local_storage_dir)),
                                base_url=settings.public_base_url.rstrip("/") or settings.local_storage_base_url,
                                secret=settings.jwt_secret)
    from .oss import OssStore
    return OssStore(cfg=settings.oss_cfg)


__all__ = ["build_object_store", "OSSCfg"]
