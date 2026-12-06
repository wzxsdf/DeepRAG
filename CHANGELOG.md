# Changelog

本文件记录各版本值得注意的变更，格式参照 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，版本号遵循语义化版本。每个版本的完整说明见 [Releases](https://github.com/wzxsdf/DeepRAG/releases)。

## [0.3.1] - 2026-12-06

MCP 接入可用性补完。v0.3.0 发布的 MCP server 在开发机上可用，但在干净环境和推荐部署方式下有一串缺口——本版逐一修复，并把每个修复都做了端到端实测。

### Fixed

- **MCP 在干净环境安装即崩**：`mcp` 依赖原为无上限的 `>=1.2.0`，会解析到 mcp 2.x，而 2.x 已移除 `mcp.server.fastmcp`。现限定 `mcp>=1.2.0,<2`。实测：按 v0.3.0 文档命令安装 → `deeprag-mcp` 启动即 `ModuleNotFoundError`（开发机早已装 1.x，所以此前从未暴露）
- **接入令牌 24 小时过期**：v0.3.0 复用登录 JWT（24h），照文档配置后第二天必然 `auth_error`。现改为长效接入令牌
- **宿主机 MCP 连 Docker 全栈时父块上下文静默丢失**：文档对象在容器卷里，宿主机进程读不到；读取失败原来被吞掉，答案照常返回但质量下降（实测 5/5 命中无父块、无任何报错）。现在 MCP 可在容器内运行，读取失败改为告警，`kb_search` 返回 `parent_chars` 让问题可见
- **配置随启动目录失效**：非 editable 安装（uv tool / pipx）从非仓库目录启动时找不到后端 `.env`，且报的是误导性的"令牌无效"。现支持 `DEEPRAG_ENV_FILE` 显式指定；找不到配置时错误信息直接指向真因
- **首次 `kb_ask` 空转约 66 秒**：CRAG 重依赖链在事件循环里首次 import 极慢（日志定位）。现改为后台线程预热。实测首次 84.5s → 15.7s，稳态 8.3s
- **`kb_search` 的 `kb_id` / `kb` 字段恒为空**（payload 未映射）
- **接入面板版式溢出**：不换行的 `<pre>` 把 CSS grid 弹窗撑到 1937px 宽，点击右侧按钮后整块横向滚空（浏览器实测发现，DOM 快照看不出来）
- `httpx[sse]` 这个 extra 在新版 httpx 已不存在（安装告警），改为直接依赖
- Docker 全栈的数据服务补上 `restart: unless-stopped`：此前只有 API 自带重启策略，宿主机重启后 API 独自拉起却连不上未启动的 MySQL

### Added

- **长效 MCP 接入令牌**（默认 90 天，`MCP_TOKEN_EXPIRE_DAYS` 可配）：单活、可吊销（重新生成即旧令牌失效），库中只存指纹；REST API 拒收接入令牌。接口 `POST/GET /api/v1/auth/mcp-token`
- **Web「MCP 接入」面板**：生成令牌，并按部署方式（Docker 全栈 / 宿主机）给出带令牌的一键复制配置
- **MCP 容器内运行**：镜像自带 `mcp` extra，`docker compose … run --rm -T --no-deps -e DEEPRAG_MCP_TOKEN api deeprag-mcp`，宿主机零 Python
- **免 clone 安装**：`uv tool install "deeprag[mcp] @ git+https://github.com/wzxsdf/DeepRAG@v0.3.1"`
- **`DEEPRAG_ENV_FILE`**：显式指定配置文件；文件内的相对路径以该文件所在目录为基准
- **`scripts/test_mcp_stdio.py`**：MCP stdio 全链路自检，失败时给出原因、已知故障的修法和 server 日志尾部
- 本文件；`pyproject` 版本号与 git tag 同步（此前停留在 0.1.0）

### 升级须知

- Docker 全栈：`docker compose -f docker-compose.full.yml up -d --build` 重建镜像，旧镜像里没有 `deeprag-mcp`
- `users` 表新增 `mcp_token_hash`、`mcp_token_expires_at` 两列，API 启动时自动补列，无需手工迁移
- 旧的配置方式（把登录 JWT 当 `DEEPRAG_MCP_TOKEN`）仍可用，但 24 小时后会失效，建议改用接入令牌

### 验证口径（诚实声明）

- 单测 162 passed；ruff（CI 口径）全过
- 隔离 e2e 栈（`-p deeprag-e2e`）实测：接入令牌签发 / 状态 / REST 拒收 401 / 轮换吊销；容器内 MCP 三工具全通（`initialize` 3.0s，`kb_ask` 8.3s 返回 `kb_grounded`，父块可用 3/3）；uv 隔离安装 + `DEEPRAG_ENV_FILE` 从无关目录启动全通；Web 面板生成的令牌直接跑通容器内 MCP
- **未覆盖**：macOS / Linux 宿主机上的实测（本机为 Windows + Docker Desktop）；`kb_ask` 延迟强依赖 LLM 端点，本文数字来自单一端点

## [0.3.0] - 2026-12-05

- MCP server（stdio）：`kb_list` / `kb_search` / `kb_ask`，鉴权与检索范围和 API 同口径
- Qdrant 镜像 `v1.12.0 → v1.15.5`（修复全新部署首条文档上传 422）
- 社区基建：issue / PR 模板、CONTRIBUTING、Discussions

## [0.2.0] - 2026-12-05

- Docker 全栈一条命令部署（`docker-compose.full.yml`，MySQL 首启自动建表）
- 本地磁盘对象存储后端（`STORAGE_BACKEND=local`，不再强依赖阿里云 OSS）
- 演示语料自动灌入（`SEED_DEMO=true`）；前端生产构建进 CI

## [0.1.0] - 2026-12-04

- 首个版本：CRAG 参考实现 + 可复现评测台
- 安全加固：检索范围服务端收敛、JWT fail-fast、登录 / 注册限流

[0.3.1]: https://github.com/wzxsdf/DeepRAG/compare/v0.3.0...v0.3.1
[0.3.0]: https://github.com/wzxsdf/DeepRAG/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/wzxsdf/DeepRAG/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/wzxsdf/DeepRAG/releases/tag/v0.1.0
