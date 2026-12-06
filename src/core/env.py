# ponytail: 项目.env定位(20261206) — DEEPRAG_ENV_FILE显式指定, 未配置则完全沿用原行为(零行为变更).
# 动机(e2e实踩): MCP server由Claude Code/Cursor在用户自己的工作区拉起, 启动目录不是DeepRAG仓库;
# 原配置靠两处巧合定位 — Settings的env_file=".env"相对CWD, 各模块load_dotenv()从调用方文件目录向上找
# (仅editable安装恰好落在仓库内; uv tool/pipx装的包在site-packages下, 向上永远找不到).

import os
from pathlib import Path

from dotenv import load_dotenv

ENV_FILE_VAR = "DEEPRAG_ENV_FILE"


def env_file_path() -> str | None:
    """DEEPRAG_ENV_FILE的绝对路径; 未配置返回None. 只认进程环境变量(它决定读哪个文件, 自身不能写在文件里)."""
    p = os.getenv(ENV_FILE_VAR, "").strip()
    return os.path.abspath(os.path.expanduser(p)) if p else None


def load_project_env() -> str | None:
    """把项目.env载入os.environ(不覆盖已存在的变量, 与pydantic"环境变量>文件"同序). 返回实际载入的文件路径.

    DEEPRAG_ENV_FILE已配置 → 只读该文件(缺失仅告警, 由调用方决定是否致命);
    未配置 → 等价于原load_dotenv()无参调用(从调用方文件目录向上找, 兜底CWD)."""
    explicit = env_file_path()
    if explicit is None:
        load_dotenv()
        return None
    if not os.path.isfile(explicit):
        from src.core.logging import log
        log.warning("env_file_missing", path=explicit, hint=f"检查 {ENV_FILE_VAR} 是否指向存在的 .env")
        return None
    load_dotenv(explicit)
    return explicit


def resolve_path(p: str) -> Path:
    """.env里的相对路径以env文件所在目录为基准(未配置DEEPRAG_ENV_FILE则相对CWD, 与原行为一致).
    例: LOCAL_STORAGE_DIR=data/objects + DEEPRAG_ENV_FILE=/srv/deeprag/.env → /srv/deeprag/data/objects,
    无论从哪个目录启动都落同一位置."""
    path = Path(p).expanduser()
    if path.is_absolute():
        return path
    base = env_file_path()
    return Path(base).parent / path if base else path
