"""MCP server接入可用性补完(20261206) — 配置定位 / 验签比对 / 后台预热 / 检索映射.

背景(v0.3.0 e2e实测暴露):
1. 配置靠"editable安装恰好从模块目录找到仓库.env"定位 → 非editable安装(uv tool)从别的目录启动即失效,
   且报的是误导性的"令牌无效" → DEEPRAG_ENV_FILE + 直接指向真因的错误
2. 接入令牌在MCP侧要与users.mcp_token_hash比对(重新生成即旧令牌失效); 登录JWT仍兼容
3. kb_ask重依赖链在事件循环里首次import, 首次调用空转~66s → 后台线程预热
4. kb_search的kb_id恒空(payload未映射); 父块读不到时静默吞掉 → 映射 + 告警
不import mcp SDK与langchain(CI依赖闭包不变): warm用注入steps, 检索映射用假qdrant。
令牌本身的签发/REST拒收用例在 test_mcp_token.py。
"""

import asyncio
import os
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.mcp_server.core import McpAuthError


# ---------- 1. 配置定位: DEEPRAG_ENV_FILE ----------


def test_resolve_path_bases_relative_on_env_file(tmp_path, monkeypatch):
    from src.core.env import resolve_path
    env = tmp_path / "deeprag" / ".env"
    monkeypatch.setenv("DEEPRAG_ENV_FILE", str(env))
    assert resolve_path("data/objects") == env.parent / "data" / "objects", "相对路径以env文件目录为基准"
    assert resolve_path(str(tmp_path / "abs")) == tmp_path / "abs", "绝对路径原样"
    monkeypatch.delenv("DEEPRAG_ENV_FILE")
    assert resolve_path("data/objects") == Path("data/objects"), "未配置时相对CWD(原行为)"


def test_load_project_env_explicit_file_env_wins(tmp_path, monkeypatch):
    from src.core.env import load_project_env
    f = tmp_path / "deeprag.env"
    f.write_text("DEEPRAG_TEST_ONLY=from_file\nDEEPRAG_TEST_KEEP=from_file\n", encoding="utf-8")
    monkeypatch.setenv("DEEPRAG_ENV_FILE", str(f))
    monkeypatch.setenv("DEEPRAG_TEST_KEEP", "from_env")
    try:
        assert load_project_env() == str(f)
        assert os.environ["DEEPRAG_TEST_ONLY"] == "from_file"
        assert os.environ["DEEPRAG_TEST_KEEP"] == "from_env", "环境变量优先于文件(与pydantic同序)"
    finally:
        os.environ.pop("DEEPRAG_TEST_ONLY", None)


def test_load_project_env_missing_file_is_not_fatal(tmp_path, monkeypatch):
    from src.core.env import load_project_env
    monkeypatch.setenv("DEEPRAG_ENV_FILE", str(tmp_path / "nope.env"))
    assert load_project_env() is None, "文件缺失只告警不抛(致命与否由调用方决定, MCP层转结构化错误)"


def test_get_settings_reads_explicit_env_file(tmp_path, monkeypatch):
    import src.core.config as config
    env = tmp_path / "deeprag.env"
    env.write_text("MYSQL_HOST=explicit-host\nMYSQL_PORT=13307\n", encoding="utf-8")
    monkeypatch.setenv("DEEPRAG_ENV_FILE", str(env))
    for key in ("MYSQL_HOST", "MYSQL_PORT"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(config, "_settings", None)
    s = config.get_settings()
    assert (s.mysql_cfg.host, s.mysql_cfg.port) == ("explicit-host", 13307)
    assert os.environ["MYSQL_HOST"] == "explicit-host", "os.getenv读者(入库/embedding等)同步可见"


def test_missing_env_file_is_structured_auth_error(tmp_path, monkeypatch):
    monkeypatch.setenv("DEEPRAG_ENV_FILE", str(tmp_path / "nope.env"))
    from src.mcp_server.core import resolve_token_user_async
    with pytest.raises(McpAuthError, match="DEEPRAG_ENV_FILE"):
        asyncio.run(resolve_token_user_async("whatever"))


def test_missing_backend_config_points_at_env_file(monkeypatch):
    """非editable安装从别的目录启动(e2e实踩): 找不到.env → 没有验签密钥 → 原来报"令牌无效"(误导用户去换令牌),
    现在直接指向真因 DEEPRAG_ENV_FILE."""
    import src.core.config as config
    monkeypatch.delenv("JWT_SECRET", raising=False)
    monkeypatch.delenv("DEEPRAG_ENV_FILE", raising=False)
    monkeypatch.setattr(config, "_settings", SimpleNamespace(jwt_secret=""))
    from src.mcp_server.core import resolve_token_user_async
    with pytest.raises(McpAuthError, match="DEEPRAG_ENV_FILE"):
        asyncio.run(resolve_token_user_async("whatever"))


# ---------- 2. MCP侧验签: 接入令牌比对指纹 / 登录JWT兼容 ----------


class _FakeMySQL:
    def __init__(self, row=None):
        self.row = row
        self.calls = []

    async def connect(self):
        return None

    async def close(self):
        return None

    async def fetchrow(self, sql, *args):
        self.calls.append(sql)
        return self.row

    async def execute(self, sql, *args):
        self.calls.append((sql, args))
        return 1


def _patch_mysql_store(monkeypatch, row):
    class M(_FakeMySQL):
        def __init__(self, **kw):
            super().__init__(row)
    monkeypatch.setattr("src.storage.mysql.MySQLStore", M)


def test_mcp_token_ok_when_hash_matches(monkeypatch):
    monkeypatch.setenv("JWT_SECRET", "s3cret")
    from src.mcp_server.core import resolve_token_user_async
    from src.security.auth import create_mcp_token, hash_mcp_token
    tok = create_mcp_token("user_a", 30)
    _patch_mysql_store(monkeypatch, {"tenant_id": "default", "mcp_token_hash": hash_mcp_token(tok)})
    assert asyncio.run(resolve_token_user_async(tok)) == ("user_a", "default")


def test_mcp_token_revoked_when_hash_differs_or_absent(monkeypatch):
    """重新生成即旧令牌失效(库里指纹被覆盖) / 清除后同样失效."""
    monkeypatch.setenv("JWT_SECRET", "s3cret")
    from src.mcp_server.core import resolve_token_user_async
    from src.security.auth import create_mcp_token
    tok = create_mcp_token("user_a", 30)
    _patch_mysql_store(monkeypatch, {"tenant_id": "default", "mcp_token_hash": "0" * 64})
    with pytest.raises(McpAuthError, match="失效"):
        asyncio.run(resolve_token_user_async(tok))
    _patch_mysql_store(monkeypatch, {"tenant_id": "default", "mcp_token_hash": None})
    with pytest.raises(McpAuthError, match="失效"):
        asyncio.run(resolve_token_user_async(tok))


def test_login_jwt_still_accepted_without_hash(monkeypatch):
    """兼容v0.3.0口径: 24h登录JWT没有typ声明, 不比对指纹."""
    monkeypatch.setenv("JWT_SECRET", "s3cret")
    from src.mcp_server.core import resolve_token_user_async
    from src.security.auth import create_access_token
    _patch_mysql_store(monkeypatch, {"tenant_id": "tenant_x", "mcp_token_hash": None})
    assert asyncio.run(resolve_token_user_async(create_access_token("user_a"))) == ("user_a", "tenant_x")


# ---------- 3. 后台预热 ----------


def test_server_py_never_rebinds_mcp_instance_name():
    """回归守卫(20261206 e2e实踩): 函数里写 `import mcp.server.stdio` 会把局部名mcp绑到SDK包, 遮蔽模块级
    FastMCP实例 → main()里 mcp.run() 报 AttributeError。单测不起真实server, 用AST静态拦截(不依赖mcp SDK)。"""
    import ast
    from pathlib import Path
    src = Path(__file__).resolve().parents[2] / "src" / "mcp_server" / "server.py"
    bad = []
    for node in ast.walk(ast.parse(src.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            for alias in node.names:
                bound = alias.asname or alias.name.split(".")[0]
                if alias.name.split(".")[0] == "mcp" and bound == "mcp":
                    bad.append(node.lineno)
    assert not bad, (f"server.py:{bad} 的import把名字mcp绑到了SDK包, 会遮蔽模块级FastMCP实例; "
                     "改用 from mcp.server import stdio as _stdio")


@pytest.mark.asyncio
async def test_warmer_waits_then_ready_and_autostarts():
    from src.mcp_server.warm import Warmer
    ran = []
    w = Warmer(steps=lambda: ran.append(1), timeout=5)
    await w.ensure()  # 未显式start也能用(自动起线程)
    assert ran == [1]
    await w.ensure()  # 已就绪: 立即返回
    assert ran == [1]


@pytest.mark.asyncio
async def test_warmer_surfaces_step_failure():
    from src.mcp_server.warm import Warmer

    def boom():
        raise ValueError("bad llm config")
    w = Warmer(steps=boom, timeout=5)
    w.start()
    with pytest.raises(RuntimeError, match="预热失败.*bad llm config"):
        await w.ensure()


@pytest.mark.asyncio
async def test_warmer_times_out_instead_of_hanging():
    from src.mcp_server.warm import Warmer
    w = Warmer(steps=lambda: time.sleep(0.4), timeout=0.05)
    t0 = time.time()
    with pytest.raises(RuntimeError, match="预热超时"):
        await w.ensure()
    assert time.time() - t0 < 0.35, "超时必须真的返回, 不能跟着线程一起挂"


# ---------- 4. 检索映射: kb_id透传 + 父块读取失败告警 ----------


@pytest.mark.asyncio
async def test_hybrid_maps_kb_id_and_warns_when_parent_unreadable(monkeypatch):
    from src.retrieval.hybrid import HybridRetriever
    from src.storage.protocol import RetrievalFilter

    class P:
        id = "c1"
        payload = {"content": "片段正文", "document_id": "d1", "version_id": "v1", "parent_id": "p1",
                   "kb_id": "kb9", "page": 3}
        score = 0.9

    class Q:
        async def query_hybrid_async(self, **kw):
            return [P()]

    class OSS:
        async def get(self, key):
            raise FileNotFoundError(key)

    async def fake_embed(q):
        return [0.0]

    warned = []
    monkeypatch.setattr("src.retrieval.hybrid.embed_query", fake_embed)
    monkeypatch.setattr("src.core.logging.log", SimpleNamespace(
        warning=lambda event, **kw: warned.append(event), info=lambda *a, **kw: None))
    r = HybridRetriever(qdrant=Q(), oss=OSS(), mysql=SimpleNamespace(pool=object()),
                        settings=SimpleNamespace(retrieval_sparse_weight=0.15), resolve_active_versions=False)
    docs = await r.retrieve("q", RetrievalFilter(tenant_id="default"), top_k=5)
    assert docs[0].kb_id == "kb9", "payload里的kb_id必须映射(原恒空, MCP kb_search的kb字段因此恒空)"
    assert docs[0].parent_content == "" and warned == ["object_fetch_failed"], "父块读不到必须留痕, 不能静默"
