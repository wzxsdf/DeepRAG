<div align="center">

# DeepRAG 🔍

**基于 LangGraph 的 Agentic RAG 智能问答系统 — CRAG 纠正式检索增强生成完整实现**
**Agentic RAG (Corrective RAG) framework on LangGraph — hybrid retrieval, reranking, self-correction, eval harness**

CRAG 自纠闭环 · 混合召回(BGE-M3 + BM25/RRF) · Cross-Encoder 重排 · 消融评测基线 · JWT 鉴权与知识库隔离 · SSE 流式

[![CI](https://github.com/wzxsdf/DeepRAG/actions/workflows/ci.yml/badge.svg)](https://github.com/wzxsdf/DeepRAG/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/Python-3.11+-blue?logo=python&logoColor=white)
![LangGraph](https://img.shields.io/badge/LangGraph-1.x-green?logo=langchain&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-0.115+-teal?logo=fastapi&logoColor=white)
![Qdrant](https://img.shields.io/badge/Qdrant-dense%2Bsparse-red?logo=qdrant&logoColor=white)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![stars](https://img.shields.io/github/stars/wzxsdf/DeepRAG?style=social)](https://github.com/wzxsdf/DeepRAG/stargazers)

[English TL;DR](#-english-tldr) · [评测基线](docs/trials/baseline.md) · [English README](README_EN.md)

</div>

---

## 📖 项目简介

DeepRAG 是一个**检索增强生成（RAG / Retrieval-Augmented Generation）**问答系统的完整工程实现，核心是 **CRAG（Corrective RAG，纠正式检索增强生成）**状态机：检索 → 证据评估 → 生成 → 校验，证据不足自动**改写查询重检索**，答案不达标**带反馈重生成**——不是"检索一次就硬答"的单向流水线。

区别于大多数 RAG demo 项目，DeepRAG 把**评测当作一等公民**：自带 golden 消融基线、独立异模型 judge 评分、不可答负样本诚实降级率、分块断点续跑的评测执行器——每次改动检索/生成链路都能量化"变好还是变坏"。

> 适合场景：企业知识库问答、RAG 架构学习/二次开发、需要**可量化、可回归**的检索增强系统工程实践。

## ✨ English TL;DR

DeepRAG is a production-style **Agentic RAG** system implementing **CRAG (Corrective Retrieval-Augmented Generation)** as a LangGraph 1.x state machine: retrieve → grade evidence → generate → verify, with query-rewrite re-retrieval on evidence gaps and feedback-driven regeneration on answer defects.

- **Hybrid retrieval**: BGE-M3 dense + Qdrant native BM25 fused with weighted RRF, then Cross-Encoder (BGE-Reranker-v2-M3) reranking — ablated, with weights sweep archived
- **Honest evaluation harness**: golden ablation baseline, independent cross-family LLM judge, unanswerable negative set measuring honest-refusal rate, chunk-resumable eval runner with bad-window circuit breaker
- **Multi-user KB isolation**: forced JWT auth (fails fast without `JWT_SECRET`), login/register rate limiting, KB ownership (`owner_id`) — unresolved `kb_ids` are resolved server-side to "public + own private" so retrieval never crosses users; per-user cache keys
- **Engineering**: FastAPI + SSE streaming, PyMuPDF parent-child chunking (small-to-big), MySQL/Qdrant/OSS/Redis, resumable ingestion via a dedicated worker process (lease + retry + fenced publish)

## 🖼 界面一览

![CRAG 检索问答：执行过程可展开 + 引用溯源](docs/screenshots/chat_citation.png)

*kb 模式问答：执行过程（7 步）可展开观察 CRAG 状态机流转；引用带 rerank 分数/页码/原文预览，可跳转查看原文*

| 知识库管理 | 记忆管理（默认关断，可开启） |
|---|---|
| ![知识库管理](docs/screenshots/knowledge_base.png) | ![记忆管理](docs/screenshots/memory.png) |

## ✨ 核心特性

### 🔄 CRAG 纠正式检索（Corrective RAG）
- LangGraph 1.x `StateGraph` + `Command` 声明式路由的完整自纠状态机：`entry → pre_rewrite → retrieve → grade → generate → verify`
- 证据缺口 → 携带失败原因/已试证据/历史的**纠错式查询改写**重检索；答案缺陷 → 携带 verifier 反馈的重生成
- 拒答校准：rerank 分数阈值短路（双峰分布标定 0.30），低于阈值的"低分证据硬答"幻觉路径被堵死

### 🔀 混合检索与精排
- BGE-M3 dense + Qdrant **原生 BM25 sparse**，服务端**加权 RRF 融合**（`RETRIEVAL_SPARSE_WEIGHT` 可调）
- Cross-Encoder 精排（BGE-Reranker-v2-M3），含端点退化**自愈重试**与**坏窗口熔断**
- 消融实证（62问×48文档）：短文档语料上 sparse 路无增益，生产默认 ≈ 纯 dense 最优——结论透明可复现，而非"默认开着 hybrid 就完事"

### 🧪 评测即一等公民（本项目最大差异点）
- **golden v3 消融基线**：62 问 × 48 文档（含语义近似干扰项）+ 10 不可答负样本
- **独立异模型 judge**：answer_correct / grounded / citation_correct 三维评分（替代自评 1.000 无区分度的老口径）
- **诚实降级率**：不可答问题必须"拒答或声明未验证"，编造引用计不诚实
- **分块断点续跑**：逐问 checkpoint、坏窗口熔断、窗口指纹预检（跨时间窗 trial 可解释）
- 全部 trial 记录入档 `docs/trials/`，基线 `mean±std` 可回归对比

### 🔐 鉴权与知识库隔离
- JWT 强制鉴权（401 兜底，无匿名用户）；`JWT_SECRET` 未配置**拒绝启动**（无公开默认密钥）；登录/注册内置滑动窗口限流（429）
- KB 归属模型：`owner_id` 私有库 + 公共库兼容，越权 403；显式 `kb_ids` 逐个校验防枚举；**未选库时服务端收敛为"公共库+本人私有库"再下推检索**（修复：空 kb_ids 曾按 tenant 直通，可检索到他人私有库内容）
- 请求体 tenant_id 忽略（防伪造）；答案缓存按用户隔离；会话历史按归属过滤

> **诚实口径**：当前"多租户"实为**用户级知识库隔离**——注册用户均在 default 租户，隔离依赖 KB `owner_id` 贯通到检索范围/缓存/会话；真正的租户分配列入企业化路线。

### 💬 对话与流式
- SSE 双通道流式：Agent 节点进度（step）+ 逐 token 输出
- 多轮对话持久化（MySQL）+ 短期记忆治理（超预算自动摘要+窗口）
- 三种模式：quick（ReAct 工具） / kb（CRAG 检索闭环） / agent（Planner 多跳编排）

### 📄 文档处理
- PyMuPDF 解析（页码+段落块保留）→ **父子分块（parent-child chunking）**→ child 命中、parent 上下文展开（small-to-big）
- OSS 预签名直传；入库由独立 worker 进程执行（租约 + 指数退避重试 + fenced 原子发布，`WP-03`）

## 🧭 架构

```mermaid
flowchart TB
  subgraph INGEST[入库流水线<br/>独立worker进程(租约+重试)]
    A[PDF上传<br/>预签名直传+票据校验] --> B[PyMuPDF解析<br/>页码+段落块]
    B --> C[父子分块<br/>parent-child chunking]
    C --> D[BGE-M3嵌入<br/>dense+sparse]
    D --> E[(Qdrant<br/>dense+BM25双路)]
    C --> F[(OSS<br/>chunks+父块)]
  end
  subgraph QUERY[CRAG 查询状态机 LangGraph]
    Q[用户问题] --> PR[查询预改写<br/>口语→关键词化]
    PR --> R[混合检索<br/>RRF融合+parent去重]
    R --> RR[Cross-Encoder精排<br/>top5]
    RR --> GD{证据评估<br/>阈值短路+LLM判相关性}
    GD -->|证据不足| FB[软降级<br/>tool_agent兜底]
    GD -->|有相关证据| GEN[生成<br/>引用标注+父块上下文]
    GEN --> V{校验<br/>grounded?引用有效?}
    V -->|通过| OUT[✓ 答案+引用<br/>source=kb_grounded]
    V -->|证据缺口| RW[纠错式改写] --> R
    V -->|答案没写好| GEN
  end
```

## 🚀 快速启动

前置：Python 3.11+、Node.js ^20.19 或 >=22.12（Vite 8 要求）、Docker。

### 方式一：Docker 全栈一键部署（推荐，无需阿里云账号）

```bash
cp .env.example .env            # Linux/macOS；Windows: copy .env.example .env
# 编辑 .env：填 LITELLM_* (LLM)、EMBEDDING_API_KEY、JWT_SECRET(生成: python -c "import secrets; print(secrets.token_urlsafe(48))")
docker compose -f docker-compose.full.yml up -d
```

打开 **http://localhost:5173** 注册即用——默认 `STORAGE_BACKEND=local`（本地磁盘对象存储，不依赖 OSS）+ `SEED_DEMO=true`（首次启动自动灌入 48 篇演示语料，欢迎页点示例问题即可看到 CRAG 检索 + 引用溯源全流程）。

### 方式二：宿主机开发模式

```bash
# 1. 起依赖服务 (MySQL / Redis / Qdrant, 端口已映射到宿主机)
docker compose up -d

# 2. 安装依赖 (后端 + 前端)
pip install -e .
cd web && npm install && cd ..

# 3. 配置 .env (JWT_SECRET 必填, 未配置API拒绝启动)
copy .env.example .env        # Linux/macOS: cp .env.example .env

# 4. 初始化MySQL表 (幂等: 建表 + 存量表补列/补索引)
deeprag init-db               # 等价旧入口: python scripts/init_mysql.py

# 5. 启动 (二选一)
bash start.sh                 # 一键: 入库worker + 后端:8000 + 前端:5173, 合并日志, Ctrl+C 全停
# 或分别执行:
#   python -m apps.worker.runner   # 入库worker(WP-03起独立进程: 认领indexing_jobs任务, 租约+重试)
#   python -m apps.api.main        # 后端 API (:8000)
#   deeprag worker                 # 入库 worker（等价 python -m apps.worker.runner）
#   cd web && npm run dev          # 前端
```

> **WP-03(20261223)行为变化**：上传确认只落 PENDING 入库任务，由独立 worker 进程认领执行——**必须同时启动 worker**（`start.sh` 已包含；Docker 全栈自带 `worker` 服务），否则文档会停在 PENDING 不入库。入库失败的任务经指数退避自动重试（默认 3 次），超限置 FAILED，可在知识库页对失败文档点「重试入库」，或调 `POST /api/v1/documents/{id}/retry`。


两种方式入口都是 **http://localhost:5173**；API 文档在 http://localhost:8000/docs 。

#### 生产/公网自托管边界（1.0）

- **凭据**：compose 里的 `deeprag_dev`/`root` 是开发默认值，**公网部署必须改**（compose env 或外部 MySQL）；`JWT_SECRET` 未配置 API 直接拒绝启动（已 fail-fast），不要用示例值上线。
- **暴露面**：`docker-compose.full.yml` 的 MySQL/Redis/Qdrant **不再向宿主机/局域网发布端口**（20261223 起，仅内部网络；排障用 `docker compose exec`）。开发 compose（`docker-compose.yml`）的数据端口只绑 `127.0.0.1`。
- **数据库/Redis/Qdrant 生产化**：公网全栈默认仍是 local 对象存储 + 可 seed 的快速体验路径；正式部署建议外部托管数据库、关闭 `SEED_DEMO`、改掉全部默认口令后再暴露 API/web。
- **限流边界**：查询频率/日预算（WP-06）是**进程内**实现（1.0 单实例语义）；多副本部署需自换 Redis 计数后端，否则配额各自独立计。
- **升级/迁移**：`deeprag init-db` 幂等（建表 + 迁移 001~004 按序应用，`schema_migrations` 表记录；004 为缓存世代 `cache_epochs` 表）；API 启动也会自动应用未执行的迁移（多副本由命名锁串行，超时可配 `MIGRATION_LOCK_TIMEOUT_SECONDS`）。升级前请备份 MySQL（`mysqldump`）——迁移只前滚，不自动回滚。

> .env 默认按"宿主机起 API"方式配置（localhost + compose 同款密码 `deeprag_dev`）；若 API 也跑在容器里，把 host 改回服务名 `mysql` / `redis` / `http://qdrant`（docker-compose.full.yml 已自动处理）。

## 📡 查询示例

```bash
# 注册拿token(P3起 /query 强制鉴权; tenant从token贯通, 请求体tenant_id被忽略)
TOKEN=$(curl -s -X POST http://localhost:8000/api/v1/auth/register \
  -H "Content-Type: application/json" \
  -d '{"email":"a@b.c","password":"secret66"}' | python -c "import sys,json;print(json.load(sys.stdin)['token'])")

# 单轮
curl -X POST http://localhost:8000/api/v1/query \
  -H "Content-Type: application/json" -H "Authorization: Bearer $TOKEN" \
  -d '{"question":"DeepRAG的检索层用了什么技术?","mode":"kb"}'

# 多轮 (conversation_id 复用上下文)
curl -X POST http://localhost:8000/api/v1/query \
  -H "Content-Type: application/json" -H "Authorization: Bearer $TOKEN" \
  -d '{"question":"它输出多少维?","conversation_id":"sess-1","mode":"kb"}'
```

## 🔐 鉴权与知识库隔离

- **强制鉴权**：除注册/登录、健康探针（`/health*`）、签名对象直传/预览路由、根路径及接口文档外，所有业务接口需 `Authorization: Bearer <JWT>`；未带/无效 token → 401
- **KB 归属**：新建 KB 归属创建者（私有）；存量无主 KB 为公共库。公共库（含 `default`）对登录用户**只读**，改名/删除/上传/删文档均返回 403；私有库的读/写/删/上传/检索仅 owner
- **检索范围收敛**：显式 `kb_ids` 逐个校验（防枚举越权）；未选库时服务端解析为「公共库+本人私有库」显式列表再下推——检索永远不会跨越到他人私有库
- **限流**：登录按 (邮箱, IP) 滑动窗口限失败次数，注册按 IP 限频（阈值可配，见 .env.example）
- **缓存隔离**：查询结果缓存键含 user_id，不同用户同问题不复用缓存

### 🔌 MCP Server：让 Claude Code / Cursor 把 DeepRAG 当知识后端

接入三步：**① 生成接入令牌**（网页左下角「MCP 接入」面板，长效 90 天，重新生成即旧令牌失效）→ **② 复制面板里按你的部署方式生成的客户端配置** → **③** 重启客户端。面板给的是带令牌的完整 JSON，下面是它生成的样子：

**Docker 全栈部署（推荐）**——MCP server 在容器内运行，镜像自带，宿主机不需要 Python：

```json
{ "mcpServers": { "deeprag": {
    "command": "docker",
    "args": ["compose", "-f", "/path/to/DeepRAG/docker-compose.full.yml",
             "run", "--rm", "-T", "--no-deps", "-e", "DEEPRAG_MCP_TOKEN", "api", "deeprag-mcp"],
    "env": { "DEEPRAG_MCP_TOKEN": "<接入令牌>" } } } }
```

**宿主机开发模式**——`docker compose up -d` 起依赖、API 跑在本机：

```bash
uv tool install "deeprag[mcp] @ git+https://github.com/wzxsdf/DeepRAG@v1.0.0"   # 免 clone（需先发布 v1.0.0 tag）
# 或在仓库目录: pip install -e ".[mcp]"
```

```json
{ "mcpServers": { "deeprag": { "command": "deeprag-mcp",
    "env": { "DEEPRAG_ENV_FILE": "/path/to/DeepRAG/.env", "DEEPRAG_MCP_TOKEN": "<接入令牌>" } } } }
```

- **三个工具**：`kb_list`（列出可见知识库）/ `kb_search`（混合检索 + Cross-Encoder 精排，不调 LLM，约 1~2s）/ `kb_ask`（完整 CRAG 问答，一般 8~30s，答案自带引用与 `kb_grounded` 校验标记；非 grounded 的诚实降级会在 `source` 里注明）
- **安全口径与 Web 端一致**：令牌只能检索"公共库 + 本人私有库"，且**不能调用 REST API**（最小权限）；越权/失效令牌返回结构化错误
- **配置定位**：默认读启动目录下的 `.env`。从别的目录启动（Claude Code 通常开在你自己的工作区）必须用 `DEEPRAG_ENV_FILE` 指定后端那份 `.env` 的绝对路径；`.env` 里的相对路径以该文件所在目录为基准
- **自检**：`deeprag mcp-check -- <启动命令>` 一条命令验证三工具全链路，失败会给出原因、已知故障的修法和 server 日志尾部（旧入口 `python scripts/test_mcp_stdio.py -- …` 等价）

> ⚠️ v0.3.0 没写清楚、v0.3.1 修正的两点：(1) **Docker 全栈部署不要在宿主机运行 MCP 去连它**——文档对象在容器卷里，宿主机进程读不到父块上下文，**不报错但答案质量下降**（`kb_search` 返回的 `parent_chars` 全为 0 即是此症）；(2) 从 v0.3.0 升级需 `docker compose -f docker-compose.full.yml up -d --build` 重建镜像，旧镜像里没有 `deeprag-mcp`。
>
> 📝 接不上时先跑自检；想了解每个坑是怎么定位的，见 [MCP 接入实录：七个坑的现象 / 定位 / 修法](docs/articles/mcp-integration-war-story.md)（[English](docs/articles/mcp-integration-war-story.en.md)）。

## 🧰 命令行工具（`deeprag`）

装完包就有一个统一入口（零新增依赖；`deeprag --help` 秒开，重依赖只在对应子命令触发时加载）。容器镜像里同样可用：`docker compose -f docker-compose.full.yml exec api deeprag <子命令>`。

| 命令 | 作用 |
|---|---|
| `deeprag init-db` | 初始化/升级 MySQL 结构，幂等应用 `schema_migrations` 中未执行的迁移（当前 001~004） |
| `deeprag seed` | 往 default 知识库灌入 48 篇演示语料（库非空则跳过） |
| `deeprag worker` | 启动独立入库 worker，轮询 `indexing_jobs`（租约、重试、fenced 发布；等价 `python -m apps.worker.runner`） |
| `deeprag eval run [--only all\|retrieval\|crag] [--resumable] [--max-q N]` | golden 消融评测，报告写入 `docs/trials/` |
| `deeprag eval aggregate [--v2] [trial_id …]` | 把 trial CSV 聚合成基线表（mean±std） |
| `deeprag eval calibrate-rerank [--pos-n N]` | rerank 阈值标定——**换 rerank 模型后必跑** |
| `deeprag bench longbench …` | 公开长文档基准 LongBench（见下节） |
| `deeprag bench score --workspace <目录>` | 对已跑完的 LongBench 工作目录重新打分 / 出报告（不调模型） |
| `deeprag mcp-check -- <启动命令>` | MCP stdio 全链路自检 |
| `deeprag doctor [--no-call]` | 部署环境体检（配置 / MySQL 表与列 / Qdrant 版本与维度 / 对象存储 / 模型端点），不打印密钥；`--no-call` 只查配置 |

> `scripts/` 下的旧入口（`init_mysql.py` / `run_w2_eval.py` / `aggregate_baseline.py` / `calibrate_rerank.py` / `test_mcp_stdio.py`）全部保留，参数不变，内部转调上面的子命令。

## 🧪 评测与消融

| 配置 | R@1 | R@5 | nDCG@5 | 说明 |
|---|---|---|---|---|
| dense-only | 0.839 | 0.938 | 0.895 | BGE-M3 直排 |
| hybrid(RRF) | 0.834 | 0.938 | 0.893 | sparse 权重扫参定 0.15 |
| **漏斗 top20→rerank5** | **0.903** | **0.944** | **0.926** | 候选池扩大+Cross-Encoder 精排 |
| +CRAG(独立judge) | — | — | — | answer_correct **0.885~0.903**（跨窗口均值） |
| 不可答负样本诚实降级 | — | — | — | **10/10** 满格（不编造引用） |

> **诚实口径**：以上数字来自自建 golden v3 评测集（62问×48文档+10不可答），非公开学术基准；judge 为独立异模型评分，trial 记录全量入档，跨窗口 rerank 分数漂移已识别并防御（窗口指纹/熔断/自愈重试）。

**golden v4/v5 更新**（口径与 v3 不混用，详见 [baseline.md](docs/trials/baseline.md)）：
v4（100问×48文档+18不可答）控制组 judge_answer **0.894**、诚实降级 **18/18**、kb 首查 p50 9.9s；
v5（v4 + 20 个带指代的多轮问 = 120问）多轮 judge_answer **0.950**、不可答重验 18/18。**（历史口径数字：在旧 token 估算下测得；其后有 token 估算校准/kb 截断 600/plan 并行三项运行时变化，待重跑对照确认，见下方待决策项。）**
另有 reranker A/B 定论入档：Qwen3-Reranker-4B 检索召回更优但击穿拒答防线（18/18→17/18），最终采用「Qwen 排序 + bge 分数拒答门控」双模型集成（可选开，默认关）。

复现评测：

```bash
deeprag eval run --only all        # 消融+漏斗+CRAG+不可答 (旧入口: python scripts/run_w2_eval.py)
deeprag eval aggregate             # 聚合基线 mean±std (旧入口: python scripts/aggregate_baseline.py)
```

### 公开长文档基准：LongBench（跑批器已就绪，全量结果待产出）

自建 golden 集能衡量"改动前后"，但没法和别人比。`deeprag bench longbench` 把 [LongBench (v1)](https://github.com/THUDM/LongBench) 的 12 个文档问答/摘要数据集接进了同一条生产链路：

- **口径**：每题的文档按生产方式入库（段落块 → 父子分块 → 混合检索 + 精排，**最终上下文 = 精排后 top-5 片段**），问题用官方提示词（去掉内联全文那一段），答案按**官方指标**打分（F1 / ROUGE-L，多参考答案取 max）；预测先去掉 `[n]` 引用标记，再按官方 `max_gen` 截断
- **和谁比**：对应 LongBench 论文里的 *retrieval* 设置（检索器 + 生成模型），不是长上下文读全文的设置
- **隔离**：默认只连本机 Qdrant（拒绝远程库，需显式 `--allow-remote-qdrant`）、禁用联网搜索（答案必须来自文档）；同一工作目录重跑即续跑；端点偶发 5xx / 超时的题在收尾时自动重试（`--retry-rounds`，默认 2 轮）
- **报告**：按数据集、按文档长度分桶（0-4k / 4-8k / 8k+），附 token 用量、费用估算（`--price-in/--price-out`）和"精排证据里有没有参考答案"的诊断列

```bash
pip install -e ".[bench]"            # ROUGE-L 指标依赖(与官方同一个 rouge 实现)
deeprag bench longbench --list       # 支持的数据集
# 数据: huggingface.co/datasets/THUDM/LongBench 的 data.zip(114MB, 解压得 data/<dataset>.jsonl); 国内可走 hf-mirror.com
docker run -d --name deeprag-bench-qdrant -p 127.0.0.1:16333:6333 qdrant/qdrant:v1.15.5
deeprag bench longbench --data <path>/data --plan --per-dataset 15        # 只看抽样计划, 不调API
deeprag bench longbench --data <path>/data --per-dataset 15 \
    --qdrant-host 127.0.0.1 --qdrant-port 16333 --price-in 2 --price-out 8  # 小规模试跑
deeprag bench score --workspace data/bench/longbench/<目录>                 # 只重新打分/出报告, 不调模型
```

> 状态：全量 2,350 题的结果尚未产出；产出后会把上面的"非公开基准"注记换成可对比的数字。
>
> **抽样试跑（180 题，`smoke_180b`，20261207）的两个观察**，全量跑之前需要先想清楚：① 4 个摘要类数据集（gov_report / qmsum / multi_news / vcsum）占 34% 题量却消耗约 52% 的 LLM 费用，且"通读概括"类任务与"精排 top-5 片段"的证据供给结构性不匹配（kb_grounded 仅 11/60）——要么提高摘要类上下文预算 / 走 map-reduce，要么如实标注为已知弱项；② 问答类的瓶颈更靠召回侧：narrativeqa / qasper / musique 的"证据含答案"仅 13% / 29% / 27%（精排没拦到证据，改写救不回来），与 Roadmap 的精排侧优化是同一条线。

<details>
<summary><b>全部验证脚本</b></summary>

| 脚本 | 验证内容 |
|---|---|
| `scripts/test_connections.py` | MySQL / OSS / Qdrant 连接 |
| `scripts/test_full_ingestion_final.py` | 入库流水线（OSS+MySQL+Qdrant + 真实 embedding） |
| `scripts/test_hybrid_retrieval.py` | dense / sparse-BM25 / RRF 三路对比 + rerank |
| `scripts/test_agent_e2e.py` | CRAG 状态机端到端（带引用答案） |
| `scripts/test_api.py` | `/query` + `/health` |
| `scripts/test_parent_expansion.py` | 父块展开（child 命中 + parent 上下文） |
| `scripts/test_multi_turn.py` | 多轮对话持久化 + 指代理解 |
| `scripts/test_multi_hop.py` | Planner 多跳（子查询分解 + 并行融合） |
| `scripts/run_w2_eval.py` | golden v3 消融+漏斗对照 → `docs/trials/<trial_id>_w2_ablation.{csv,md}` |
| `scripts/test_cache_invalidation.py` | 缓存 generation 失效链路 |
| `scripts/test_semantic_cache.py` | 语义缓存命中链路 + kb_ids scope 隔离 |

</details>

## 🧰 技术栈

| 层 | 技术 |
|---|---|
| Agent 编排 | LangGraph 1.x（StateGraph + Command 声明式路由） |
| LLM 接入 | langchain `init_chat_model` 统一网关（OpenAI 兼容端点，purpose 路由：生成/判断/评测异模型） |
| 检索 | BGE-M3 dense + Qdrant 原生 BM25 sparse（加权 RRF）+ BGE-Reranker-v2-M3 Cross-Encoder 精排 |
| 文档解析 | PyMuPDF（页码+段落块保留）+ 父子分块 |
| 存储 | MySQL 8.0（元数据/对话，aiomysql）+ 阿里云 OSS（原文/chunks/父块）+ Qdrant（dense+sparse）+ Redis（缓存） |
| 服务 | FastAPI + SSE（sse-starlette）；入库流水线为独立 worker 进程（租约/重试/原子发布） |

## 📁 目录结构

```
DeepRAG/
├── apps/api/          # FastAPI 路由(query/kb/documents/auth/monitor/conversations)
├── apps/worker/       # 入库 worker(租约认领/fenced发布/退避重试; python -m apps.worker.runner)
├── src/agents/        # CRAG 状态机 + ReAct/Planner Agent + 查询路由
├── src/retrieval/     # 混合检索(RRF) + 嵌入 + Cross-Encoder 精排
├── src/storage/       # Qdrant / MySQL(aiomysql) / OSS / Repository 层
├── src/evaluation/    # golden 集 + 消融评测器(断点续跑/熔断/独立judge) + LongBench 公开基准(deeprag bench)
├── src/cli/           # deeprag 命令行: init-db / seed / worker / eval / bench / mcp-check
├── src/core/          # 配置 / LLM网关 / lifespan / 日志
├── src/memory/        # 短期记忆治理(默认开) + 长期记忆(默认关断,待A/B)
├── src/mcp_server/    # MCP server(stdio): Claude Code / Cursor 即插即用
├── scripts/           # 集成验证脚本 + 旧入口(转调 deeprag CLI)
├── docs/trials/       # 全量评测 trial 记录 + 基线
└── tests/unit/        # 单元测试(CI)
```

## 🗺 Roadmap

- [x] CRAG 自纠闭环（改写重检索 / 反馈重生成 / 阈值拒答校准）
- [x] 混合检索消融定案（sparse 权重扫参，结论入档）
- [x] 独立 judge 评测 + 不可答负样本 + 断点续跑评测基建
- [x] 安全加固（检索范围服务端收敛 + JWT fail-fast + 登录/注册限流，20261204）
- [x] **MCP 之外的部署体验**（20261204）：应用层 Dockerfile + 全栈 compose 一条命令起全套；本地磁盘对象存储后端（摆脱阿里云 OSS 强依赖）；`SEED_DEMO=true` 启动即灌演示语料
- [x] **MCP server**（20261206）：`kb_list` / `kb_search` / `kb_ask` 三工具，Claude Code / Cursor 即插即用；v0.3.1 补齐接入体验（长效接入令牌 + 面板、容器内运行、`DEEPRAG_ENV_FILE`、stdio 自检脚本）
- [x] **`deeprag` 命令行**（20261207）：建库 / 演示语料 / golden 评测 / MCP 自检收编为子命令；新增 LongBench 公开长文档基准跑批器（官方口径、隔离、断点续跑）
- [ ] **待决策：golden 对照复跑**（优先级高）——中文 token 估算校准后多轮治理窗口实质变小，golden v5 多轮 judge 0.950 是旧口径（chars/4）下测得，需重跑确认无回退；同轮可覆盖 kb 片段截断 600 / plan 步骤并行两项行为变化（约 ¥5-8 / 120 问 / 20-40 分钟，`deeprag eval run --only crag`）
- [ ] **待决策：LongBench 摘要类处理**（全量跑前置）——4 个摘要类数据集占 34% 题量 / ~52% LLM 费用，且与"精排 top-5 证据供给"结构性不匹配（kb_grounded 11/60）：提高上下文预算 / map-reduce / 标注已知弱项只跑问答类，三选一
- [ ] 精排侧优化：剩余口语问缺口已定位为 cross-encoder 打分瓶颈（文档在候选池但得分<0.30）→ 本地 reranker / 分问阈值校准
- [ ] 长期记忆质量 A/B 重评（代码保留，默认关断）
- [x] 英文界面 (i18n)（20261207，社区 PR #9：零依赖双语字典；**口径修正**：初始语言按浏览器 `navigator.language` 选择，未匹配时回退中文——并非无条件默认中文）
- [ ] LongBench 全量结果并写入 README（跑批器已就绪；前置见上方"摘要类处理"待决策项）

## 📚 文档

- [docs/trials/baseline.md](docs/trials/baseline.md) — **golden 基线**（mean±std + 治疗组注记）
- [docs/V1_RELEASE_ACCEPTANCE.md](docs/V1_RELEASE_ACCEPTANCE.md) — **1.0 验收记录**（实测范围、已知限制与 1.0.1 待修项）
- [DESIGN.md](DESIGN.md) — 完整技术方案
- [docs/RESUME_MATERIAL.md](docs/RESUME_MATERIAL.md) — 架构图 + 量化 bullet + 消融数据
- [docs/W1](docs/W1_VERIFICATION.md) / [W2](docs/W2_VERIFICATION.md) / [W3](docs/W3_VERIFICATION.md)_VERIFICATION.md — 三阶段验收报告
- [English README](README_EN.md)

---

如果这个项目对你的 RAG 工程/学习有帮助，欢迎 **Star ⭐ / Fork / Issue** 交流。
