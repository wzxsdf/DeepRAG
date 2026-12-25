<div align="center">

# DeepRAG

**可自托管的 Agentic RAG：让知识库回答有引用，也让每次改进有数据可验。**

基于 LangGraph 1.x 的 Corrective RAG 实现：混合检索、Cross-Encoder 精排、证据驱动的查询改写与重生成，以及可复现的评测体系。

[![CI](https://github.com/wzxsdf/DeepRAG/actions/workflows/ci.yml/badge.svg)](https://github.com/wzxsdf/DeepRAG/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/wzxsdf/DeepRAG?display_name=tag&sort=semver)](https://github.com/wzxsdf/DeepRAG/releases/latest)
![Python](https://img.shields.io/badge/Python-3.11+-blue?logo=python&logoColor=white)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

[快速开始](#快速开始) · [核心能力](#核心能力) · [系统架构](#系统架构) · [评测](#评测) · [部署边界](#部署与上线边界) · [English](README_EN.md)

</div>

## 项目简介

DeepRAG 是一个可自托管的 RAG 问答系统。它把问答过程实现为一条 **CRAG（Corrective RAG，纠正式检索增强生成）** 状态机：检索 → 证据评估 → 生成 → 校验；证据不足时改写查询后重检索，答案有缺陷时带着校验反馈重生成，达到重试上限仍无法充分证实时则明确降级、不把低分证据当成可靠答案。

项目也把**评测当作一等公民**：自带 golden 消融基线、独立异模型 judge、不可答负样本和可断点续跑的评测器。每次调整检索或生成链路，都可以用同一把尺子衡量“变好还是变坏”。

> **当前定位（v1.0.1）**：面向单实例、自托管部署，当前为单默认租户；多用户指同一租户下的用户级私有知识库隔离。1.0 系列的验收主路径是 PDF、本地磁盘对象存储和独立入库 worker。准备直接对公网开放前，请先阅读[部署与上线边界](#部署与上线边界)。

## 快速开始

**环境要求**：运行 Docker 全栈只需 Docker；宿主机开发另需 Python 3.11+、Node.js `^20.19` 或 `>=22.12`（Vite 8 要求）。

### Docker 全栈（推荐）

```bash
cp .env.example .env      # Windows: copy .env.example .env
# 编辑 .env：填写 LLM、Embedding 所需配置与密钥；JWT_SECRET 必填
# 生成密钥：python -c "import secrets; print(secrets.token_urlsafe(48))"
docker compose -f docker-compose.full.yml up -d
```

打开 [http://localhost:5173](http://localhost:5173) 注册即用；API 文档在 [http://localhost:8000/docs](http://localhost:8000/docs)。默认使用本地磁盘对象存储，并开启 `SEED_DEMO=true`：首次启动会灌入 48 篇演示语料，可直接点示例问题查看检索、引用与 CRAG 流程。

### 宿主机开发

```bash
docker compose up -d                 # MySQL / Redis / Qdrant，端口只映射到 127.0.0.1
pip install -e .
(cd web && npm install)
cp .env.example .env                 # 填写模型配置；JWT_SECRET 必填
deeprag init-db                      # 幂等建表与迁移；API 启动时也会补跑未执行迁移
bash start.sh                        # 同时启动 worker、API(:8000) 与 Web(:5173)
```

`start.sh` 适用于 Linux/macOS/Git Bash；也可在三个终端分别运行 `deeprag worker`、`python -m apps.api.main` 和 `cd web && npm run dev`。**worker 不可省略**：上传确认只创建 PENDING 任务，没有 worker 时文档不会入库。入库失败默认最多重试 3 次，之后可在知识库页点“重试入库”，或调用 `POST /api/v1/documents/{id}/retry`。

### 部署与上线边界

- **定位**：1.0.x 验证的是单实例自托管、单默认租户、用户级知识库隔离，不是组织级多租户，也不是开箱即用的公网 SaaS。
- **入口与配置**：本地体验仍用 `docker-compose.full.yml`（Web `5173` / API `8000`、localhost）。面向公网的 v1.1 生产模板是独立的 `docker-compose.prod.yml`：Caddy TLS、仅暴露 80/443、独立随机凭据、真实公网 URL 与 `SEED_DEMO=false`；不要把本地 compose 直接映射到公网。具体步骤见 [v1.1 部署与运维手册](docs/V1_1_OPERATIONS.md)。
- **资源与权限**：v1.1 生产 profile 已提供持久查询/费用预算、管理员/邀请码、审计、用户存储/文档/任务配额与受限 PDF 解析；本地开发模式默认保持 v1.0 的轻量内存限流和开放注册。当前仍无管理员 Web UI，邀请制 Beta 阶段也不开放未经邀请的自助注册。
- **数据与升级**：升级前用 `scripts/ops/backup.sh` 做 MySQL + Qdrant + 对象卷的一致性备份，并按手册在隔离环境做恢复演练；数据库迁移只前滚、不自动回滚，文档入库仍由持久化任务驱动。

1.0 的验收范围与限制见 [V1 发布验收记录](docs/V1_RELEASE_ACCEPTANCE.md)。v1.1 的生产部署、恢复演练和公网验收尚未全部完成，不能把本地自动化测试通过等同于可对公众开放注册。

## 界面一览

![CRAG 检索问答：执行过程可展开，引用带页码、分数与原文片段](docs/screenshots/chat_citation.png)

*kb 模式：执行步骤可展开观察 CRAG 状态流转，引用可回溯到页码与原文片段。*

| 知识库管理 | 记忆管理（长期记忆默认关闭，可开启） |
|---|---|
| ![知识库管理](docs/screenshots/knowledge_base.png) | ![记忆管理](docs/screenshots/memory.png) |

## 核心能力

| 能力 | 说明 |
|---|---|
| **CRAG 自纠闭环** | `entry → pre_rewrite → retrieve → grade → generate → verify` 的状态机；证据缺口触发查询改写，答案缺陷触发带反馈重生成，最终来源明确标记为 `kb_grounded`、`fallback_unverified` 等。 |
| **混合检索与精排** | BGE-M3 dense + Qdrant 原生 BM25 sparse，经加权 RRF 融合后用 Cross-Encoder 重排；带端点退化自愈重试、坏窗口熔断和可标定的拒答阈值。 |
| **可复现评测** | golden 消融基线、分块断点续跑、不可答负样本诚实降级率、独立异模型 judge；trial 与 mean±std 基线全部入档。 |
| **用户级知识库隔离** | 强制 JWT；私有库按 `owner_id` 校验读写，公共库只读；检索范围、会话历史和答案缓存均不跨用户。 |
| **可靠入库** | 上传票据与原子确认；独立 worker 以租约、心跳、fencing、指数退避与幂等写入发布新版本；失败不影响旧的活跃版本。 |
| **多种入口** | Web UI（节点进度 + token 流式）、REST API、MCP Server（Claude Code / Cursor）、`deeprag` CLI。 |

## 系统架构

### 整体架构

```mermaid
flowchart TB
    subgraph CLIENTS["客户端"]
        WEB["Web UI"]
        CLIENT["REST API / MCP 客户端"]
    end

    subgraph SERVE["在线服务 · FastAPI"]
        API["鉴权与业务路由<br/>JWT · 权限 · 限流"]
        GRAPH["LangGraph 编排<br/>CRAG / ReAct / Planner"]
        API --> GRAPH
    end

    subgraph INGEST["异步入库 · 独立 worker 进程"]
        WORKER["Ingestion Worker<br/>租约 · 重试 · fenced 发布"]
        PARSE["PyMuPDF 解析<br/>父子分块 → 嵌入"]
        WORKER --> PARSE
    end

    WEB --> API
    CLIENT --> API
    API --> MYSQL[("MySQL<br/>用户 / 文档 / 会话 / 任务")]
    API --> REDIS[("Redis<br/>查询缓存")]
    GRAPH --> QD[("Qdrant<br/>dense + BM25")]
    GRAPH --> OBJ[("对象存储<br/>本地磁盘或 OSS")]
    GRAPH --> MODELS["模型端点<br/>LLM · Embedding · Reranker"]
    WORKER --> MYSQL
    PARSE --> QD
    PARSE --> OBJ
```

- **在线服务**：FastAPI 负责鉴权、知识库/文档/会话等业务；查询由 LangGraph 编排，调用模型端点与检索服务。MySQL 保存权威元数据，Redis 只是可降级的查询缓存。
- **异步入库**：上传确认在 MySQL 中写入 PENDING 任务；独立 worker 原子认领任务，解析 PDF、切父子块、生成嵌入并写入 Qdrant 与对象存储，全部完成后才切换文档的活跃版本。

### kb 模式的 CRAG 流程

```mermaid
flowchart TB
    Q["用户问题"] --> PR["查询预处理<br/>按需改写查询"]
    PR --> R["混合检索<br/>dense + BM25 → RRF"]
    R --> RR["精排<br/>保留 top-5"]
    RR --> GD{"证据评估<br/>阈值 + LLM"}

    GD -->|"证据不足"| FB["降级到 Tool Agent<br/>来源非知识库"]
    GD -->|"证据充分"| GEN["生成答案<br/>带引用"]
    GEN --> V{"回答校验<br/>grounded + citations"}

    V -->|"通过"| OUT["返回答案、引用与来源<br/>kb_grounded"]
    V -->|"证据缺口"| RW["按失败原因<br/>改写查询"] --> R
    V -->|"答案缺陷"| GEN
    V -->|"达到重试上限"| DEG["降级并标注未验证<br/>fallback_unverified"]
```

`quick` 与 `agent` 模式由入口路由到 ReAct 工具 Agent / Planner，不展开在上图中。自纠受重试上限、工具 Agent 模型调用上限以及端到端 deadline 约束，不会无限循环。

## 接入方式

### HTTP API

业务接口需要 `Authorization: Bearer <JWT>`；`tenant_id` 由服务端用户身份确定，请求体中的值会被忽略。

```bash
# 注册并取出 token（请替换示例邮箱与密码）
TOKEN=$(curl -s -X POST http://localhost:8000/api/v1/auth/register \
  -H "Content-Type: application/json" \
  -d '{"email":"a@b.c","password":"secret66"}' \
  | python -c "import sys,json;print(json.load(sys.stdin)['token'])")

# 单轮知识库问答；响应包含 conversation_id、citations、source 等字段
curl -s -X POST http://localhost:8000/api/v1/query \
  -H "Content-Type: application/json" -H "Authorization: Bearer $TOKEN" \
  -d '{"question":"DeepRAG 的检索层用了什么技术?","mode":"kb"}'
```

多轮对话将上一条响应的 `conversation_id` 传入下一次请求；流式接口为 `POST /api/v1/query/stream`。完整参数与字段以运行中的 [OpenAPI](http://localhost:8000/docs) 为准，[API 参考](docs/API_REFERENCE.md) 可作补充。

### MCP Server

在网页左下角“MCP 接入”生成令牌（默认 90 天，重新生成即吊销旧令牌），再把配置加入 Claude Code / Cursor。MCP 令牌只能检索“公共库 + 本人私有库”，不能调用 REST API。

- `kb_list`：列出可见知识库
- `kb_search`：混合检索 + 精排，不调用 LLM，通常约 1–2 秒
- `kb_ask`：完整 CRAG 问答，返回引用与来源标记，通常约 8–30 秒

**Docker 全栈（推荐，MCP 在容器内运行）：**

```json
{
  "mcpServers": {
    "deeprag": {
      "command": "docker",
      "args": [
        "compose", "-f", "/path/to/DeepRAG/docker-compose.full.yml",
        "run", "--rm", "-T", "--no-deps", "-e", "DEEPRAG_MCP_TOKEN",
        "api", "deeprag-mcp"
      ],
      "env": { "DEEPRAG_MCP_TOKEN": "<接入令牌>" }
    }
  }
}
```

> 不要在宿主机用 MCP 直连 Docker 全栈：文档对象在容器卷里，宿主机读不到父块上下文，会静默降低答案质量。`kb_search` 返回的 `parent_chars` 全为 0 即是该症状。

**宿主机模式：**

```bash
uv tool install "deeprag[mcp] @ git+https://github.com/wzxsdf/DeepRAG@v1.0.1"
```

```json
{
  "mcpServers": {
    "deeprag": {
      "command": "deeprag-mcp",
      "env": {
        "DEEPRAG_ENV_FILE": "/path/to/DeepRAG/.env",
        "DEEPRAG_MCP_TOKEN": "<接入令牌>"
      }
    }
  }
}
```

在非仓库目录启动时必须配置 `DEEPRAG_ENV_FILE`，且 `.env` 内的相对路径以该文件所在目录为基准。接入失败先运行 `deeprag mcp-check -- <启动命令>`；排障记录见 [MCP 接入实录](docs/articles/mcp-integration-war-story.md)。

### 命令行工具

安装后可直接运行 `deeprag`，帮助输出不会加载重依赖；容器内可用 `docker compose -f docker-compose.full.yml exec api deeprag <子命令>`。

| 命令 | 作用 |
|---|---|
| `deeprag init-db` | 幂等建表/升级 MySQL，按序应用 `schema_migrations` 中未执行的迁移 |
| `deeprag seed` | 向 default 知识库灌入 48 篇演示语料（库非空则跳过） |
| `deeprag worker` | 启动独立入库 worker：租约、重试、fenced 发布 |
| `deeprag doctor [--no-call]` | 部署体检（配置 / 表结构 / Qdrant / 对象存储 / 模型端点），不打印密钥 |
| `deeprag eval run [--only all\|retrieval\|crag] [--resumable] [--max-q N]` | 运行 golden 消融评测，报告写入 `docs/trials/` |
| `deeprag eval aggregate [--v2] [trial_id ...]` | 聚合 trial 为 mean±std 基线 |
| `deeprag eval calibrate-rerank [--pos-n N]` | 标定 reranker 阈值；更换 rerank 模型后必须重跑 |
| `deeprag bench longbench ...` | LongBench 跑批（见下文） |
| `deeprag bench score --workspace <目录>` | 对已跑完的 LongBench 目录重新打分/出报告，不调用模型 |
| `deeprag mcp-check -- <启动命令>` | MCP stdio 全链路自检 |

`scripts/` 下的旧入口（`init_mysql.py`、`run_w2_eval.py` 等）仍然保留，内部转调对应子命令。

## 鉴权与知识库隔离

- **强制鉴权**：除注册/登录、健康探针、接口文档、根路径和签名对象直传/预览外，业务接口均需携带 JWT；未设置 `JWT_SECRET` 时 API 拒绝启动。登录失败按（邮箱，IP）限流，注册按 IP 限流，阈值可配置。
- **知识库归属**：新建库归创建者私有；`owner_id` 为空的公共库（含 `default`）对所有登录用户只读，改名、删除、上传、删文档都返回 403。私有库的读、写、删除、上传与检索仅 owner 可用。
- **检索边界**：显式 `kb_ids` 逐个做归属校验；未选库时，服务端收敛为“公共库 + 本人私有库”的显式列表后下推检索，不会查询他人私有库。请求体 `tenant_id` 被忽略。
- **数据隔离**：答案缓存键包含 `user_id`；会话历史和重新生成操作按归属过滤。v1.1 增加 `admin`/`user` 角色、邀请码注册、审计、禁用/改密即撤销 JWT，以及管理员 API 的用户/配额/注销管理；普通用户访问 `/admin/*` 返回 403。仍不支持组织/团队级共享。

## 评测

golden v3 消融基线为 **62 问 × 48 文档 + 10 个不可答负样本**，数字来自项目自建评测集，不是公开学术基准：

| 配置 | R@1 | R@5 | nDCG@5 | 说明 |
|---|---:|---:|---:|---|
| dense-only | 0.839 | 0.938 | 0.895 | BGE-M3 直接排序 |
| hybrid（RRF） | 0.834 | 0.938 | 0.893 | sparse 权重扫参定为 0.15 |
| **漏斗 top20 → rerank5** | **0.903** | **0.944** | **0.926** | 扩大候选池后 Cross-Encoder 精排 |
| +CRAG（独立 judge） | — | — | — | `answer_correct` 0.885–0.903（跨窗口均值） |
| 不可答负样本 | — | — | — | 诚实降级 10/10，不编造引用 |

> 评测口径：独立异模型 judge 对答案正确性、grounded、引用正确性评分；rerank 分数存在跨窗口漂移，使用窗口指纹、熔断和自愈重试防御。全部 trial 记录在 `docs/trials/`。

后续集合（与 v3 不可直接混用，详见 [golden 基线](docs/trials/baseline.md)）：v4 为 100 问 × 48 文档 + 18 个不可答样本，对照组 `judge_answer` 0.894、诚实降级 18/18、kb 首查 p50 9.9 秒；v5 在 v4 基础上增加 20 个带指代的多轮问题，多轮 `judge_answer` 0.950、不可答重验 18/18。**v4/v5 这些历史数字是在旧 token 估算口径下测得，之后的 token 估算校准、kb 片段截断 600、plan 并行尚未用同一口径复跑，暂不作为当前回退基线。**

reranker A/B 中，Qwen3-Reranker-4B 的召回表现更好，但单模型会击穿拒答防线（18/18 → 17/18）；可选方案是“Qwen 排序 + bge 分数拒答门控”双模型集成，默认关闭。

```bash
deeprag eval run --only all         # 消融 + 漏斗 + CRAG + 不可答；会调用真实模型
deeprag eval aggregate              # 聚合基线（mean±std）
```

### LongBench（跑批器就绪，全量待产出）

`deeprag bench longbench` 接入 [LongBench v1](https://github.com/THUDM/LongBench) 的 12 个文档问答/摘要数据集：文档走生产入库链路，最终上下文是精排后 top-5 片段；问题使用官方提示词，答案按官方 F1 / ROUGE-L 指标打分。它对应论文中的 *retrieval* 设置，而不是全量长上下文设置。**全量 2,350 题结果尚未产出，因此 README 不展示可对外比较的 LongBench 分数。**

<details>
<summary><b>复现命令与 180 题试跑观察</b></summary>

```bash
pip install -e ".[bench]"
deeprag bench longbench --list
# 数据：huggingface.co/datasets/THUDM/LongBench 的 data.zip，解压后为 data/<dataset>.jsonl
docker run -d --name deeprag-bench-qdrant -p 127.0.0.1:16333:6333 qdrant/qdrant:v1.15.5
deeprag bench longbench --data <path>/data --plan --per-dataset 15   # 仅抽样计划，不调 API
deeprag bench longbench --data <path>/data --per-dataset 15 \
  --qdrant-host 127.0.0.1 --qdrant-port 16333 --price-in 2 --price-out 8
deeprag bench score --workspace data/bench/longbench/<目录>          # 只重新打分/出报告
```

- 跑批默认只允许本机 Qdrant（拒绝远程库，除非显式 `--allow-remote-qdrant`），并禁用联网搜索；支持按工作目录续跑、偶发超时/5xx 自动重试与分桶报告。
- 180 题试跑发现两个全量跑前要决策的问题：① 4 个摘要类数据集占 34% 题量、约 52% LLM 费用，而“通读概括”与精排 top-5 证据供给不匹配（`kb_grounded` 仅 11/60）；需在提高上下文预算、map-reduce、标注已知弱项之间做选择。② narrativeqa / qasper / musique 的证据含答案率仅 13% / 29% / 27%，问答瓶颈更偏召回侧，和精排优化是同一条线。

</details>

## 技术栈与目录

| 层 | 技术 |
|---|---|
| Agent 编排 | LangGraph 1.x：`StateGraph` + `Command` 声明式路由 |
| 模型接入 | `langchain-openai` / `init_chat_model`，OpenAI 兼容端点；`src/core/llm/` 统一封装生成、判断、规划、评测模型 |
| 检索 | BGE-M3 dense + Qdrant 原生 BM25 sparse → 加权 RRF → BGE-Reranker-v2-M3 Cross-Encoder |
| 文档处理 | PyMuPDF 提取页码/段落块 → 父子分块 → 子块命中、父块上下文展开 |
| 存储 | MySQL 8.0（元数据/会话/任务）、Qdrant（dense + sparse）、本地磁盘或阿里云 OSS、Redis（可选查询缓存） |
| 服务 | FastAPI + SSE；独立入库 worker（租约、重试、fencing、原子发布） |

```text
DeepRAG/
├── apps/api/          # 鉴权 / 知识库 / 文档 / 查询 / 会话 / 健康检查
├── apps/worker/       # 独立入库 worker（认领、重试、fenced 发布）
├── src/agents/        # CRAG 状态机 + ReAct / Planner + 查询路由
├── src/retrieval/     # 混合检索、RRF、嵌入、Cross-Encoder 精排
├── src/storage/       # MySQL / Qdrant / 本地对象存储 / OSS / Repository
├── src/core/llm/      # 模型网关（生成、判断、规划、评测）
├── src/evaluation/    # golden 消融评测 + LongBench 跑批器
├── src/memory/        # 短期记忆治理；长期记忆默认关断
├── src/mcp_server/    # MCP stdio server（Claude Code / Cursor）
├── src/cli/           # deeprag 命令行
├── docs/              # 评测档案、验收记录、设计与历史材料
├── tests/             # unit（离线）+ integration（真实 MySQL/Qdrant/Redis）
└── web/               # React 19 + Vite 8 + Tailwind 前端
```

## Roadmap

当前正式版本是 **v1.0.1**（2026-12-24），详见 [CHANGELOG](CHANGELOG.md) 与 [Releases](https://github.com/wzxsdf/DeepRAG/releases)。已落地 CRAG 自纠、混合检索消融、独立 judge 评测、安全加固、独立入库 worker、MCP、`deeprag` CLI 与本地/OSS 对象存储。

下一阶段：[v1.1 可公网运营的单机版规划](docs/V1_1_PUBLIC_DEPLOYMENT_PLAN.md)（邀请制公网 Beta 的发布门槛、工作包与验收清单）；生产模板、备份恢复与告警操作见 [v1.1 部署与运维手册](docs/V1_1_OPERATIONS.md)。

v1.1 P0 代码已落地到 `main`（未发布 tag）；本机验证（含生产 compose staging、真实备份恢复、升级/回退与资源上限、紧急停用/配额并发控制）见 [v1.1 实施验收记录](docs/V1_1_ACCEPTANCE.md)。真实域名/TLS 外部验收、真实模型费用对账、GPG 与生产 Linux/生产数据量演练仍是发布前待办。

后续优先事项：

- [ ] **待决策：golden 对照复跑（高优先级）**——中文 token 估算校准后多轮治理窗口变小，v5 的 0.950 是旧口径；需重跑确认无回退，同轮覆盖 kb 片段截断 600 与 plan 步骤并行变化（约 ¥5–8 / 120 问 / 20–40 分钟，`deeprag eval run --only crag`）。
- [ ] **待决策：LongBench 摘要类处理**——提高上下文预算 / map-reduce / 标注已知弱项只跑问答类，三选一后才能推进全量。
- [ ] 精排侧优化：剩余口语问缺口定位在 cross-encoder 打分瓶颈，评估本地 reranker 与分问阈值校准。
- [ ] 长期记忆质量 A/B 重评（代码保留，默认关断）。
- [ ] LongBench 全量结果并写入 README（前置：摘要类策略决策）。

## 文档与贡献

- [CHANGELOG.md](CHANGELOG.md) — 每个版本的变化、验证口径与升级说明
- [docs/V1_RELEASE_ACCEPTANCE.md](docs/V1_RELEASE_ACCEPTANCE.md) — 1.0 验收范围、实测结果与已知限制
- [docs/trials/baseline.md](docs/trials/baseline.md) — golden 基线与治疗组注记
- [docs/API_REFERENCE.md](docs/API_REFERENCE.md) — API 参考（历史文档；以运行中的 OpenAPI 为准）
- [docs/V1_1_PUBLIC_DEPLOYMENT_PLAN.md](docs/V1_1_PUBLIC_DEPLOYMENT_PLAN.md) — 下一阶段公网部署规划（草案）
- [docs/V1_1_OPERATIONS.md](docs/V1_1_OPERATIONS.md) — 生产部署、管理员邀请、配额、备份恢复与告警手册
- [CONTRIBUTING.md](CONTRIBUTING.md) — 开发约定与提交前检查
- [README_EN.md](README_EN.md) — English README
- [docs/](docs/) — 架构、评测、专题文章与验收档案；其中标记为存档的早期设计稿仅作历史参考

提交前建议运行与 CI 相同的检查：`python -m pytest tests -q`、`ruff check src apps tests`、`cd web && npm run lint && npm run test && npm run build`。涉及真实数据库/缓存/向量库的集成测试见 `tests/integration/`。

---

如果这个项目对你的 RAG 工程或学习有帮助，欢迎 **Star / Fork / Issue** 交流。
