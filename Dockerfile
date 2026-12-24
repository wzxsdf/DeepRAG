# DeepRAG API镜像(20261204) — python:3.12-slim + 锁定安装(WP-08: requirements-lock.txt全量钉版,
# 由隔离venv `pip install .[mcp]` + `pip freeze` 生成; 升级依赖需重新生成锁文件并过CI docker-build)
# FIX-01(20261223): 钉基础镜像digest(浮动tag不可复现; 此digest=python 3.12.16+pip 25.0.1,
# 已在干净Linux容器验证锁安装成功) — 升级基础镜像时更新digest并重跑Linux锁安装验证.
# WP-03(20261223): 同一镜像双角色 — api服务(CMD默认)与入库worker(compose里command: python -m apps.worker.runner)
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# 先拷清单再拷源码: 依赖层缓存(代码变更不重装依赖)
COPY pyproject.toml requirements-lock.txt ./
COPY src ./src
COPY apps ./apps
# 依赖经锁文件全量钉版安装(可复现构建); 本包自身--no-deps单独安装
# (FIX-01: 锁文件不含deeprag自身——此前pip freeze带入`deeprag @ file:///E:/DeepRAG`Windows路径, Linux构建必失败;
#  Windows-only包已带sys_platform marker, Linux安装自动跳过)
# mcp extra一并装入(20261206): docker compose run --rm -T --no-deps -e DEEPRAG_MCP_TOKEN api deeprag-mcp
# 即容器内MCP server — 配置与对象存储沿用api服务定义(与后端同口径), 宿主机零Python依赖。
# 起因(e2e实测): 在宿主机跑MCP连Docker全栈时, 对象在容器卷里读不到 → 父块上下文静默丢失却照常出答案。
RUN pip install --no-cache-dir -r requirements-lock.txt \
    && pip install --no-cache-dir --no-deps .

EXPOSE 8000

# lifespan内: JWT_SECRET未配置会拒绝启动(fail-fast) / SEED_DEMO=true时后台灌入演示语料
CMD ["python", "-m", "apps.api.main"]
