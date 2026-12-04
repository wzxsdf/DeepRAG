# DeepRAG API镜像(20261204) — python:3.12-slim + pip安装(全量依赖, PyMuPDF有官方wheel无需系统库)
# 入库流水线为API进程内异步(BackgroundTasks), 单容器即完整后端
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# 先拷清单再拷源码: 依赖层缓存(代码变更不重装依赖)
COPY pyproject.toml ./
COPY src ./src
COPY apps ./apps
RUN pip install --no-cache-dir .

EXPOSE 8000

# lifespan内: JWT_SECRET未配置会拒绝启动(fail-fast) / SEED_DEMO=true时后台灌入演示语料
CMD ["python", "-m", "apps.api.main"]
