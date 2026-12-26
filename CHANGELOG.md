# Changelog

本文件记录各版本值得注意的变更，格式参照 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，版本号遵循语义化版本。每个版本的完整说明见 [Releases](https://github.com/wzxsdf/DeepRAG/releases)。

## [Unreleased]

### v1.1 邀请制公网 Beta 准备（代码已落地，**未发布 tag**）

本段汇总 v1.0.1 之后 `main` 上的 v1.1 P0 改动；详细实现/实测/缺口见
[v1.1 实施验收记录](docs/V1_1_ACCEPTANCE.md) 与 [v1.1 部署运维手册](docs/V1_1_OPERATIONS.md)。
**M1 真实公网验收尚未通过（缺真实域名/DNS/TLS 与有效模型凭据），不代表已发布版本。**

#### Added

- **生产部署**：独立 `docker-compose.prod.yml`（仅 Caddy 暴露 80/443，TLS/安全头、内部网络、
  日志轮转、`mem_limit`/`cpus`/`pids_limit`）、`.env.production.example`、`deploy/Caddyfile`、
  版本 tag 触发的 GHCR 镜像工作流与 CI 生产 compose 校验；`APP_ENV=production` 启动校验拒绝
  占位/弱密钥、示例口令、localhost URL、开放注册、演示数据及缺预算/价格表。
- **账号/管理员/审计**：迁移 `005`（`users.role/is_active/token_version`、邀请码、审计、配额覆盖、
  用量账本、配额计数）；邀请码哈希/邮件绑定/过期/次数/撤销/并发单赢家；管理员 API 用户启禁用、
  改角色、重置密码、邀请、审计、配额、最近用量与重置计数、注销用户及数据（自有 KB/文档/向量/对象、
  会话、票据、配额覆盖、记忆；保留审计与用量账本）；`deeprag admin bootstrap`；禁用/重置/改密
  立即撤销旧 JWT/MCP；停用账号会取消其入库任务，worker 预检与发布事务拒绝已停用的 owner/uploader。
  另提供最小管理员 Web 页 `/admin`（用户启禁用/角色、用户配额查看/编辑/重置计数、邀请码创建/撤销、
  运行状态与告警、模型调用紧急开关、最近审计；非管理员不可用）。
- **配额与成本**：生产查询用 MySQL 持久计数预扣/结算月请求、token、费用和全局月/日费用；
  `usage_ledger` 记录每次模型调用的 usage/估算费用；管理员可覆盖额度并重置用户计数；全站
  月/日费用 80% 告警；迁移 `006` 增加 `ops_switches`（管理员即时紧急停用 `model_calls`）与
  `model_call_leases`（查询级并发上限、到期回收）。
- **上传/解析边界**：每用户存储/文档/待处理任务/KB 配额与磁盘水位；presign/confirm 配额检查与
  每用户 MySQL 命名锁；本地预览改 `FileResponse` 流式/Range；PDF 解析进可杀子进程（墙钟、
  页数/字符上限、CPU/内存 rlimit）；worker 可配并发与每用户活跃任务上限；过期上传票据/孤儿对象
  周期清理。
- **可观测/运维**：`python -m src.ops.alert_check`（0/1/2 退出码 + 通用 webhook）、管理员
  `observability`（队列/失败/过期租约/月日费用/磁盘/备份失败标记/worker 心跳/进程内 HTTP 与模型延迟、
  SSE 完成与中断计数）；worker 心跳；备份成功/失败标记；升级/回退、备份恢复与三类恢复场景 runbook。

#### Fixed

- 新装无 Qdrant 集合时检索/删除 points/建快照 404 或 500：无集合按空结果/幂等 no-op，空集合快照用
  `DEEPRAG_QDRANT_EMPTY_COLLECTION_V1` 标记，恢复时清理备份之后的新集合。
- Qdrant 快照恢复上传误用 PUT（实为 POST `.../snapshots/upload`）；`restore.sh` ready 探针改容器内
  回环、失败会明确提示并保持停止；Git-Bash/MSYS 路径处理修复。

#### Security

- 前端依赖 `npm audit` 清零：更新 lock 到已修复版本，用 `overrides` 把
  `@tailwindcss/typography` 内嵌的 `postcss-selector-parser` 固定到 6.1.6。
- 生产 compose 每个服务设置资源上限；API/worker 以非 root uid 10001 运行（`objects-init` 一次性
  chown `/data/objects`，`restore.sh` 恢复前重新确保属主）；MySQL/Redis/Qdrant/Web/Caddy 仍为镜像默认用户。

#### Verification

- 自动化：全量单测 391 passed / 52 skipped；真实 MySQL 8.0.46/Qdrant 1.15.5/Redis 7 集成 52 passed；
  前端 lint/test/build 通过（12 tests）；CI 含 Linux/Windows 单测、集成、前端与镜像构建。
- 本机 staging：生产 compose + Caddy 本地 TLS；三轮真实 `backup.sh`→改数据→`restore.sh`（含真实
  Qdrant 快照与对象卷）；相邻版本镜像升级/回退、offsite hook、容器资源上限实测；API/worker 非 root
  上传/入库/备份/恢复；2026-12-27 更新凭据后，本地 `docker-compose.full.yml` 与生产 profile staging
  均用真实 LLM/Embedding 跑通入库→问答引用→用量账本（6 行、2328 微元）。
- 容量烟测：50 注册账号 + 6 并发真实模型查询，5×200 + 1×429（修复了并发准入/结算的 MySQL 死锁）。
- **未完成/未验证**：真实公网域名/DNS/TLS 外部验收、供应商账单逐调用对账、GPG 加密、
  真实 Linux/生产数据量恢复、完整容量基准（50 账号/5 并发/20GB）、v1.1 镜像 tag/Release。

#### 升级说明

- 迁移 `006` 为新增表（`ops_switches`、`model_call_leases`），旧镜像可忽略并回退；本次在本机 staging
  验证了相邻版本镜像升级/回退，schema 只前滚。
- 新增可选配置：`GLOBAL_DAILY_COST_BUDGET_MICROS`、`MODEL_MAX_CONCURRENT_QUERIES`、
  `OPS_ALERT_WORKER_MAX_AGE_SECONDS` 及 `*_MEMORY_LIMIT`/`*_CPUS` 资源覆盖；默认值保持本地开发行为。

## [1.0.1] - 2026-12-24

补丁版：修复“重新生成得到完全相同回答”时重复出现 assistant 消息的问题，并纳入 v1.0.0
之后合入的检索配置与长期记忆修复。无数据库迁移、无公开 API 契约变化。

### Fixed

- **重新生成相同回答会产生重复 assistant 消息**：`replace_last_assistant()` 原依赖
  `UPDATE` rowcount 判断是否命中，但 MySQL 默认返回“实际变化行数”——回答正文与 metadata
  完全相同时 rowcount=0，`_persist()` 会回落为 INSERT，刷新后历史里多出一条 assistant。
  现改为同一事务内用 `SELECT ... FOR UPDATE` 显式锁定最后一条 assistant 的 id，再按 id
  更新；只要旧回答存在就返回已替换，只有确实没有可替换行时才插入。新增相同内容重新生成
  的单元回归与真实 MySQL 8.0.46 回归。
- **查询 embedding 配置仍是导入期快照**（社区 PR #12）：`src/retrieval/embedder.py`
  原用 `os.getenv` 在模块导入时缓存 URL/headers/model，不读 `Settings`；未配置 base URL
  时请求地址会缺主机只剩 `/embeddings`，base URL 带尾斜杠时会产生 `//embeddings`。
  现每次调用经 `get_settings()` 动态读取并归一尾斜杠。
- **长期记忆搜索被 aware/naive 时间戳混比静默清空**（社区 PR #12）：
  `LongTermMemoryStore.search_with_scores()` 用 naive `datetime.now()` 比较可能带时区的
  `valid_until`/`created_at`，`TypeError` 被外层捕获后返回 `[]`；LRU 淘汰排序也可能把
  UTC aware 时间按本地墙钟混排。现按时间戳自身时区比较、淘汰时先换算到本地墙钟；
  `top_k <= 0` 在 embedding 调用前直接返回空。长期记忆仍默认关闭。

### Changed

- README（中/英）、MCP 接入面板与 `deeprag mcp-check` 的免 clone 安装标签统一更新为
  `v1.0.1`；`pyproject.toml` 与 API 未安装时的版本回退值同步为 `1.0.1`。

### 升级说明

- 无需数据库迁移，也不改变 HTTP/CLI 参数契约。使用 Docker 全栈时拉取含 `v1.0.1`
  的代码后执行 `docker compose -f docker-compose.full.yml up -d --build`，让 API、worker
  与 web 都换到同一版本。
- 长期记忆仍是默认关闭的可选能力；本次修复不改变检索、生成或排序的默认策略。

### 验证口径（2026-12-24 实测）

- 离线全量：`python -m pytest tests -q` **352 passed, 34 skipped**（集成测试按
  `DEEPRAG_IT=1` 门控跳过）；`ruff check src apps tests` 全过。
- 真实服务集成：真实 MySQL 8.0.46（:13306）、Qdrant 1.15.5（:16333）、Redis 7（:16379），
  `DEEPRAG_IT=1 python -m pytest tests/integration -q` **33 passed**；其中新增
  “相同回答重新生成”用例走真实 MySQL，验证两次保存后仍只有 1 条 user + 1 条 assistant。
- 前端：`npm run lint` 0 errors（1 个既有 fast-refresh warning）、`npm run test` 10 passed、
  `npm run build` 通过（既有 >500 kB chunk 警告）。
- 版本：安装元数据与 API `_api_version()` 均返回 `1.0.1`。
- 未运行真实 LLM/embedding 的 golden 对照或 LongBench（需要付费凭据/预算，超出本次补丁
  验证范围）；本次没有改动检索排序或生成提示词。

## [1.0.0] - 2026-12-24

### 2026-12-24 第二轮验收修复（FIX-01~FIX-08，验收 FAIL 清偿）

> 背景：2026-12-23 验收在真实 MySQL 8.0.46 / 真实 aiomysql / 真实 Docker/Linux 构建上复测,
> 证明离线 FakeMySQL 单测掩盖了真实 SQL 错误（迁移 GET_LOCK 缺参数 TypeError、worker claim 缺
> 参数永远认领不到任务、双 owner 发布把 SUCCESS 版本 chunks 删光、锁文件带 Windows 本机路径
> 致 Linux docker build 失败、集成 smoke 用非法 PDF 必然 FileDataError）。本轮逐项清偿,
> **全部 P0 修复用真实 MySQL 8.0.46 容器实测验证**, 不以"CI 将执行"作为证据。

- **FIX-01 锁文件与 Docker 构建**：`requirements-lock.txt` 去掉 `deeprag @ file:///E:/DeepRAG`
  与裸 `pywin32==312`（补 `sys_platform=="win32"` marker），Dockerfile 基础镜像钉 digest
  （`python:3.12-slim@sha256:5b5fe80…` = 3.12.16）。实测：干净 Linux python:3.12 容器
  `pip install -r requirements-lock.txt` 成功；`docker build deeprag-api:review` /
  `deeprag-web:review` 本机均成功；CI 单测 job 改为锁文件同源安装
- **FIX-02 迁移真实可用**：`GET_LOCK/RELEASE_LOCK` 真实绑定参数；`apply_pending_migrations`
  重写为单条专用连接持锁→重读→同连接 DDL→finally 释放（超时抛 `MigrationLockError` fail-fast,
  不再"拿不到锁跳过后带旧 schema 服务"）；002 兜底自建 `indexing_jobs`（裸库 1146）、
  迁移前崩溃遗留的 RUNNING+NULL 租约任务回收为 PENDING；`migration_lock_timeout_seconds`
  入 Settings。新增 `tests/integration/test_migrations_real_mysql.py`（6 用例, 真实 MySQL）
- **FIX-03 worker fencing**：claim 重写为事务内 `SELECT…FOR UPDATE SKIP LOCKED` 按主键取回；
  发布/终态/取消全部先 `SELECT…FOR UPDATE` 显式证明所有权（不用 rowcount 推断——无变化
  UPDATE 也是 0，曾把 `[0,0,1]` 误判成"文档已删"而删光 SUCCESS 数据）；heartbeat 归属判定
  走事务（同秒续租不再误判）；心跳丢失置共享事件、写 chunk 循环批次间 fencing 检查；
  `_db()` 先 connect 成功再赋值。新增 `tests/integration/test_worker_fencing_real_mysql.py`
  （13 用例, 真实 MySQL: 30 并发单赢家/双 owner 两方向/接管中止/删除仅 owner 清理等）
- **FIX-04 上传确认原子化+内容不可变**：票据 CONFIRMED 与 document/version/job 三行同事务
  （`confirm_atomic`, 内部 `FOR UPDATE` 判归属/过期——过期判定与 DB 同钟, 修掉 Python 本地
  时钟对比 DB 时间的时区误杀）；校验通过的字节先 `copy_object` 到 `confirmed/{vid}/` 确认区
  （OSS 服务端 copy / local 分块磁盘 copy），worker 解析前重验 size/SHA-256/PDF 魔数；
  幂等回放记录缺失如实 404。新增 `tests/integration/test_upload_confirm_real_mysql.py`
  （9 用例: 三个 INSERT 点注入真实 1452/1062 回滚无孤儿/并发确认单赢家/确认后覆盖 raw
  不影响入库字节/篡改确认区明确失败等）
- **FIX-05 缓存跨进程失效**：新增 `cache_epochs` 表（迁移 004）, 世代以 DB 单行原子自增为
  权威——失效与 Redis 可用性解耦（Redis 宕机失效照样生效, 读路径 fail-open 只 miss 不读旧
  结果）; `set(generation=计算前世代)` CAS 跳过跨世代写入; compose API healthcheck
  `/health/live`→`/health/ready`（web 等"能服务"而非"进程活着"）; monitor 计数逐项捕获,
  失败带 `degraded`/`count_errors`。单测 + 真实 Redis 7 集成测试各一组
- **FIX-06 流式 deadline 与限流内存**：流式对 `__anext__` 本身 `wait_for` 限时（旧实现只在
  事件到达后比较时钟, 图挂起时连接无限占; 永不产出的流现在 deadline 内以 error 收尾并
  aclose 上游）; 登录/注册限流器每次调用全量 GC（窗口滚空键即清, 超 max_keys 丢最旧键）
- **FIX-07 会话语义**：`QueryRequest.regenerate`（后端可认知——不重复存 user、
  `replace_last_assistant` 原子替换末条回答、旧答案不进上下文、归属校验 404）; mode 写入
  user/assistant metadata（历史恢复原模式, agent/quick 重试不再回退 kb）; 前端
  `loadConversation` await 前后双重 epoch 校验; 停止语义文案诚实化（服务端 done 前已
  persist, 不再无证据声称"未保存"）
- **FIX-08 测试/文档**：集成 smoke 重写为真实 API 全链（注册/登录真实路由 → presign →
  本地上传路由流式落盘 → confirm → worker 真实 fitz 解析 PyMuPDF 生成的合法 PDF → 真实
  Qdrant 检索命中 → 删除/迟到不复活）; API_REFERENCE 更新 presign/confirm 契约
  （upload_id 必填/只需 upload_id+sha256）、regenerate 参数与健康探针; README/README_EN
  清偿"进程内异步"表述、Node 20+、v1.0.0 安装 tag; 顺手修复: 全新部署数据目录不存在时
  本地上传路由 mkstemp 首传必 500

### 验证口径（2026-12-24 实测, 诚实声明）

- **真实环境**：Windows 11 + Docker Desktop（server 29.9.3）；隔离容器 mysql:8.0.46（:13306）、
  qdrant:v1.15.5（:16333）、redis:7（:16379）；Python 3.11.5 / Node 22 / ruff
- **集成测试（全部直连真实服务, DEEPRAG_IT=1）**：迁移 6/6、worker fencing 13/13、上传确认
  9/9、缓存（真实 Redis）3/3、真实 API 全链 smoke 1/1 —— 全部通过
- **离线回归**：`python -m pytest tests -q`（unit 部分 350 passed）；`ruff check src apps tests`
  全过；`cd web && npm run lint / npm run test（10 passed）/ npm run build` 全过
  （chunk >500kB 警告为既有）; `docker compose -f docker-compose.full.yml config --quiet` 过
- **Docker**：`docker build -t deeprag-api:review .` 成功（锁文件 Linux 安装在干净容器先行
  验证）；`docker build -t deeprag-web:review ./web` 成功
- **仍未验证/待决策**：GitHub Actions 远程 CI 未跑（未获 push 授权, 各 job 等价命令已本机
  实测）；真实 LLM/embedding 端点的 golden 对照 RG-1 未跑（需用户批准凭据与费用）；
  LongBench 基准未跑；阿里云 OSS 真实桶（`copy_object` 服务端语义以协议同构内存实现验证,
  真云桶行为待部署验证）；全栈 compose 端到端 E2E（web+api+worker 一体）未在本机实跑

### Changed

- **前端会话生命周期与历史引用恢复（WP-05）**：基线流式中点「新对话」不 abort 旧请求，旧流的 done 会把欢迎页重新绑回旧 session、`isStreaming` 残留；登出/401 只清 auth，聊天状态与本地会话指针保留（换号登录会看到前一个人的会话）。现请求带世代守卫（epoch）——新对话/切换会话/登出/401 时 abort 活动流并使迟到事件失效，`done/error/finally` 只作用于当前请求；登出经 `resetForLogout` 集中清理（auth、聊天 store、`chat-current-session`）。停止生成视为瞬态：部分回答在 UI 明示「未保存到会话历史」（**2026-12-24 FIX-07 已修正此口径**: 服务端在 done 前即 persist, 「未保存」是无证据声称 — 现文案如实说明可能已保存; regenerate 也改为后端可认知语义）。新增「重新生成」：对最后一条回答重发原问题/原模式（用户显式点击，不重复插入用户消息）。**历史引用恢复**：`conversation_messages` 新增 `metadata` 列（迁移 003，`GET /conversations/{id}/messages` 带回），assistant 回答持久化 done 同源的 source/grounded/retry_count/citations，刷新/切会话后引用卡片与来源徽章可恢复（归属过滤不变，不跨用户泄露）。修复永不显示的等待态（`isLoading && !isStreaming` 同时翻转，改为按「最后一条消息是否为等待中的空气泡」判定）；SSE 解析抽出 `createSseParser`（事件名/数据跨网络分片语义不变），服务端 error 事件不再被静默忽略（前端按错误收尾）。**引入 Vitest**（`npm run test`，当时 8 项：SSE 分帧/跨分片/防串扰、流中新建对话/切会话/登出的迟到事件失效与清理；**2026-12-24 FIX-07 后为 10 项**, 新增迟到历史响应丢弃与 mode 恢复）
- **查询/上传输入与成本边界（WP-06）**：`QueryRequest` 增加服务端约束——问题长度（`QUERY_MAX_QUESTION_CHARS` 默认 4000）、`kb_ids` 数量（默认 10）/单项长度、`conversation_id` 长度、`mode` 白名单（quick/kb/agent），无效请求 422 且在调 LLM/embedding 之前拒绝；`/query` 与 `/query/stream` 增加每用户频率（`QUERY_RATE_PER_MINUTE` 默认 20，429 带 `Retry-After`）与每日预算（`QUERY_DAILY_BUDGET` 默认 500），1.0 单实例为进程内实现（键有 GC/日切换清零，多实例限制需换 Redis 计数后端，已在配置注释说明）；查询新增端到端总时限（`QUERY_DEADLINE_SECONDS` 默认 120，非流式 504 明确错误，流式以 error 事件收尾不挂死；保留既有的单次模型超时与 ReAct 模型调用上限）。本地直传 PUT 改为按块流式落盘临时文件、按实际接收字节超限中止（基线先整包 `request.body()` 进内存再判上限；Content-Length 缺失/伪造不绕过校验），失败/超限的临时文件必清理，落位经 `LocalObjectStore.put_file` 原子换名
- **入库改为独立持久化 worker（WP-03，部署形态变化）**：基线整个入库流水线活在 API 进程的 BackgroundTasks 里，进程被杀或状态更新失败后版本/任务永久停在 PENDING/PARSING/INDEXING。现 `indexing_jobs` 成为任务真相源，API confirm 只落 PENDING 任务，由独立 worker（`deeprag worker` / `python -m apps.worker.runner`；docker-compose.full 新增 `worker` 服务，宿主机 start.sh / start_services.bat 同步启动）轮询认领执行：原子 claim（等价单条 UPDATE，PENDING 到期或 RUNNING 租约过期的任务可被认领）+ 租约/heartbeat fencing（进程崩溃后过期租约自动可接管）+ 指数退避重试（`JOB_MAX_ATTEMPTS` 默认 3，超限置 version/job 终态 FAILED）+ 执行幂等（child/parent ID 按 `(version_id, 序号)` 确定性生成，写前清理本 version 旧数据，重放不产生重复 chunks）+ 原子发布（version INDEXED + active 指针 + job SUCCESS 单事务，仅 INDEXED 版本可切换指针，失败不触碰旧活跃版本）。新增 `POST /documents/{id}/retry` 手动重试入口（owner/公共库 403 口径与写入口一致）及前端失败文档「重试入库」按钮；新增配置 `WORKER_LEASE_SECONDS`/`WORKER_HEARTBEAT_SECONDS`/`WORKER_POLL_INTERVAL_SECONDS`/`JOB_MAX_ATTEMPTS`/`JOB_BACKOFF_BASE_SECONDS`/`WORKER_MAX_CHUNKS`（默认 5000，防坏文档无限切块）。**注意**：自托管升级后必须启动 worker 进程，否则上传停在 PENDING；迁移 002 为 `indexing_jobs` 补租约列（`deeprag init-db` 或 API 启动时自动应用）。Qdrant 同步客户端调用（upsert/delete）已包 `to_thread`，不再阻塞事件循环
- **上传/确认接口改造为票据制（WP-02，**API 兼容性变化**）**：`POST /uploads/presign` 现要求 `kb_id`（presign 即校验目标库可写 + PDF-only + 大小上限并落 `upload_tickets` 表），返回 `upload_id`；`POST /documents/confirm` 改收 `{upload_id, sha256}`——裸 `oss_key`/`file_size`/`kb_id` 不再被接受，服务端流式校验对象存在/实际大小/SHA-256/PDF 魔数后原子认领票据，重复提交返回同一 `document_id/version_id`（幂等）。**动机**：基线 confirm 直接信任客户端申报，对象 key 泄露时他人可把该对象确认成自己的文档；大小/哈希/类型只是客户端声明。前端已同步；旧确认契约的调用方需迁移。新增配置 `UPLOAD_MAX_MB`（默认 100）、`UPLOAD_TICKET_TTL_MINUTES`（默认 60）、`UPLOAD_CLEANUP_INTERVAL_SECONDS`（默认 600，过期票据与半传孤儿对象周期清理，0 关闭）
- **新增版本化数据库迁移机制（WP-08 基础）**：`schema_migrations` 表记录已应用版本，`src/storage/migrations.py` 按序幂等应用（`GET_LOCK` 串行化多副本并发 DDL）；`deeprag init-db` 与 API lifespan 都会执行。迁移 001 建 `upload_tickets`（新装由 `mysql_schema.sql` 一次到位，存量库由迁移补建）、迁移 002 为 `indexing_jobs` 补租约列

### Fixed

- **缓存是加速项不再是强依赖（WP-07）**：`QueryCache.get` 的世代读取在 try 之外，Redis 连接失败/挂起会变成查询 500 或长时间阻塞——现所有 Redis 调用（连接/世代/get/setex/失效）带 2 秒 socket 超时且失败开放（fail-open），Redis 不可用时问答照常走真实链路；`bump_generation` 失效失败不再只 log 后返回 0 继续服务旧结果——被污染的 TTL 窗口内停用缓存（读一律 miss、写跳过），失效成功即解除。**新增 `GET /health/live`**（仅进程，liveness）与 **`GET /health/ready`**（必选依赖 MySQL/Qdrant/当前对象存储任一故障返回 503 且只报组件名；Redis 为可选加速项不参与）；`/health` 保留兼容旧监控。监控 `/metrics` 修正：Qdrant 探测改用配置的 `QDRANT_COLLECTION_NAME`（基线写死 `chunks`，自定义集合必误报 error）、对象存储经新增的 `ObjectStore.health()` 能力探测（local 后端无 `bucket` 属性，基线直接调 `get_bucket_info()` 必误报）、同步 IO 包 `to_thread` 不阻塞事件循环；前端 Monitor 显示加载/失败/重试，不再用 0+绿色「实时」伪装成功。docker-compose.full 为 API 增加 liveness healthcheck，web 按其就绪后再启动
- **公共知识库只读（1.0 边界决定）**：基线 `ensure_kb_writable` 是 `ensure_kb_readable` 的别名，公共库（`owner_id IS NULL`，含 seed 的 `default`）任何登录用户都能改名、删除、上传、删文档；确认上传与删除文档甚至误用了可读校验。现所有 HTTP 写入口统一走收紧后的 `ensure_kb_writable`（公共库 403、私有库仅 owner），seed 等内部写入仍经 Repository 不受影响。`GET /kbs` 新增 `can_write` 字段，前端对公共库隐藏改名/删除/上传/删文档控件并把上传区替换为「先建私有库」引导（后端仍是安全边界）。**行为变化**：此前依赖「登录即可写公共库」的流程需改为建私有库；若产品要求所有登录用户可编辑公共库，需引入管理员/RBAC 后另行决策
- **MCP 接入令牌轮换立即生效**：基线 MCP server 首次解析 token 后把授权结果（user_id/tenant_id）与连接池一起缓存，Web 端重新生成/清除接入令牌后，旧 server 进程直到重启仍能用旧令牌检索（与 README「重新生成即旧令牌失效」承诺不符）。现只缓存 MySQL 池/Retriever 等服务对象，每次 `kb_list`/`kb_search`/`kb_ask` 都重新验签+比对 `users.mcp_token_hash`+查用户存在；轮换/清空/用户删除/令牌过期后下一次调用立即返回结构化 `auth_error`，进程无需重启。登录 JWT 口径不变（24h exp，无服务端即时吊销）
- **工具 Agent 没有模型调用次数上限**：`quick`/`agent` 模式的 ReAct Agent（`get_react_agent`）无模型调用上限，模型持续请求工具会一直跑到 `create_agent` 的递归上限（实测 ~2,500 次调用）后抛 `GraphRecursionError`，`/query` 返回 500——按量计费端点下单题可产生数千次计费请求（社区 #10 离线复现报告）。新增 `react_agent_max_model_calls`（默认 20，`Field(ge=1)` 启动即拒非法值）+ `ModelCallLimitMiddleware(run_limit, exit_behavior="error")`，`run_react_agent` 捕获超限异常后返回明确提示文案；source 徽章标 `refused`（拒绝回答，非"常识未验证"）并记 `react_agent_model_call_limit_reached` warning（租户/问题截断，可观测触发频率）。社区 PR #11 主体实现（langchain 1.0.0 wheel 实查 `model_call_limit` 模块在声明版本范围内可用）+ 评审 P2/P3 两项收尾
- **plan 模式的流式综合从未生效过**：综合阶段调 `_stream_answer(...)` 少传了 `llm` 参数（该参数无默认值），每次必然 `TypeError` 被 `except` 吞掉后走非流式 `chat` 兜底——plan 模式的打字机效果从未工作过，且每次多付一次全量等待。修复为缺省解析默认单例（plan_agent 单测覆盖率 3%，此前从未暴露）
- **chat_json 的"结构化输出最佳方案"从未生效过**：`_create_pydantic_model` 用 pydantic v1 的 `__config__=type(...)` 写法，pydantic 2 下 `create_model` 直接 `TypeError` 被吞——所有带 schema 的调用都静默走 `json_object` 兜底。改为 `ConfigDict(extra="allow")`。现无生产调用方传 schema（零爆炸半径），但文档声称的路径首次真正可用
- **短期记忆 token 估算对中文低估 4 倍**：`chars/4` 口径下中文按 0.25 token/字计，`max_context_tokens=2000` 实际放进约 8k 字符，压缩触发线几乎不打（长对话 context 持续膨胀）。改为 CJK 字符×1.0（偏保守，出错方向是"提前压缩"）+ 其余×0.25。**行为变化**：纯中文长对话的治理窗口实质变小——golden v5 多轮口径是在旧估算下测得 judge 0.950，建议重跑对照确认无回退
- **摘要 token 从未被计入**：`estimated_tokens` 计算里字典键写成 `"q"`（应为 `question`/`answer`），摘要的 token 恒为 0
- **MySQL 抖动会打断已生成的回答**：`/query` 与 `/query/stream` 的会话持久化无兜底，存储失败会以 500 / SSE 中断收场（流式场景 token 已推完却收不到 done 事件，前端挂起）。改为记 warning 后照常返回

### Changed

- **`chat_json` 方案探测缓存**（按 purpose 记忆首次成功的方案）：旧实现每次调用按 structured→json_object→plain 串行探测，每层失败都是一次新 API 调用（端点不支持时最坏 3×3=9 次端点往返）；grader/verifier/plan 每问都走 `chat_json`，逐次重复探测纯属浪费。缓存以"API 调用成功"为准，端点行为变化时失败回落其余方案并重缓存
- **kb 工具片段截断 150→600 字符**（`SNIPPET_MAX_CHARS`，kb_search 工具与 plan_agent kb 步骤共用，截断加省略号标注）——150 字符常把中文陈述拦腰截断，ReAct/plan 拿到半句话只能靠常识补全（P0_VERIFICATION 遗留待办清偿）
- **证据注入加总预算**（`EVIDENCE_TOTAL_MAX_CHARS=8000`）：旧实现 5 条证据全文无上限，长文档场景（LongBench smoke 实测单文档 294 块）单问 prompt 可膨胀到数万字符；超预算证据降为占位符但 `[n]` 编号保留，引用校验不受影响；golden 短文档语料不触发
- **plan 步骤并行执行**：planner 产出的步骤相互独立，原逐步串行 await（延迟=求和），改 `asyncio.gather`（延迟=最慢一步），结果按计划顺序回填
- **middleware 清理**：删除从未挂载的 `StreamingLogMiddleware`（死代码，且 `_events` 列表若挂载会无限增长）；`ToolAuditMiddleware` 去掉进程级累计计数器——实例挂在全局单例 agent 上，日志里的 `call_count` 是跨请求累计值，语义误导
- **purpose 级采样温度贯通**（`chat_temperature_generate/fast/reason`，默认全 0 = 与旧全局固定 0 行为完全一致）：rewrite/规划类任务需要多样性时经 env 调高，judge 链路不接温度（评测必须确定性，恒 0）。本次只铺配置面不改默认行为，消融后定值
- **token 事件补 `round` 字段**（additive，前端忽略未知键零兼容风险）：generate 节点的 token 流携带 `retry_count`，修复 verify 失败重生成时前端收到第二轮 token 流却无轮次标记、无法区分"替换还是追加"的问题（前端按 round 替换渲染留作后续）
- **`/query` 显式 kb_ids 校验的 N+1 查询收敛**：逐个 `KBRepository.get`（N 次串行单行 SQL）改为 `get_many` 一次 IN 查询；缺失/已软删 id 的 404 语义与逐个 get 完全一致

### 验证口径（诚实声明）

- 单测 **333 passed + 1 skipped**（skipped 为 DEEPRAG_IT 门控的集成 smoke，本机 Docker daemon 未运行）；ruff 项目全规则全过；前端 `tsc -b`/`vite build`/`oxlint`（1 warning=既有 button.tsx fast-refresh）/`vitest` 8 项全过（**此为 2026-12-23 轮口径; 该轮验收 FAIL — 真实环境复测结论与清偿见上方 2026-12-24 小节**）
- **版本统一到 1.0.0**（pyproject 与 API `_api_version()` 单源，安装元数据缺失时回退）；README Node 版本/MCP 安装 tag/多租户表述/「默认中文」表述已更正
- **本机未实跑项**：docker build（daemon 未运行，由 CI docker-build 验证）；集成 smoke（真实 MySQL/Qdrant，已写入 `tests/integration`，由 CI integration-smoke job 执行）；全栈 E2E 同前
- **未跑 golden 对照**：kb 片段截断、token 估算校准（多轮治理窗口变小）、plan 并行三项仍待 `deeprag eval run` 对照（需用户批准凭据与预算，见 README 待决策项）；本轮新增的查询限流/上传校验/worker 调度不改变检索与生成口径，不在此列
- 所有修复经离线假对象单测验证行为正确性；「新增的每个 P0 测试在未修复代码上应当失败」已按要求执行（WP-01 修复前 8 项失败、WP-04 修复前 8 项失败、WP-02/WP-03 测试随实现同步落地）

## [0.4.0] - 2026-12-07

`deeprag` 命令行统一入口 + LongBench 公开长文档基准跑批器 + lint 口径对齐。

### Added

- **`deeprag` 命令行**：`init-db` / `seed` / `eval run|aggregate|calibrate-rerank` / `bench longbench|score` / `mcp-check`。零新增依赖（argparse），子命令惰性加载（`deeprag --help` 不碰 langgraph 等重依赖），镜像内同样可用。`scripts/` 下的旧入口全部保留并转调对应子命令，参数不变
- **LongBench 公开长文档基准跑批器**（`deeprag bench longbench`，需 `pip install -e ".[bench]"`）：12 个文档问答/摘要数据集，每题文档走生产入库链路，官方提示词与官方指标（F1 / ROUGE-L，多参考答案取 max）；按数据集与文档长度分桶出报告，带 token 用量与费用估算；默认只连本机 Qdrant、禁用联网搜索，同一工作目录重跑即续跑；端点偶发 5xx / 超时的题在收尾时自动重试（`--retry-rounds`，默认 2 轮）

### Fixed

- **建表脚本的 SQL 切分**：原 `scripts/init_mysql.py` 按裸分号切分，schema 注释里的分号会把紧随其后的 `CREATE TABLE conversation_messages` 切成语法错误——此前没暴露，是因为 API 启动时的运行时 DDL 会兜底建表。现在跳过注释、保留引号内的分号，并先探测再建表/索引（重复执行不再依赖解析报错文本）
- golden 评测分块续跑未完成时，命令返回非零退出码，便于脚本循环续跑（旧脚本恒为 0）

### Changed

- **lint 口径对齐 pyproject**：CI 原来只跑 `ruff --select E9,F` 兜底，pyproject 里配置的项目规则（E/F/I/N/W）从未执行——按项目规则跑 src+apps+tests 共 110 处未过。本次全部清偿：77 处 import 排序由 `ruff --fix` 自动收编；测试文件的短别名统一改小写（`RR`/`G`/`RA`/`RL`/`W` → `rr`/`g`/`ra`/`rl`/`w`）；3 处函数内常量上提到模块级（`MAX_PLAN_STEPS` / `QUESTION_TIMEOUT_S` / `WRITE_DEDUP_THRESHOLD`，`BS` 就地改名 `batch_size`）；1 处裸 `except` 收紧为 `except Exception`；`Request.client` 模拟桩保留小写属性名（加 noqa 注明原因）。CI 与 CONTRIBUTING 的提交前检查同步改为 `ruff check src apps tests`
- `pyproject` 的包描述"multi-tenant JWT"改为"JWT auth + user-level KB isolation"，与 README 的诚实口径一致（注册用户均在 default 租户，隔离靠 KB `owner_id`）
- 短期记忆治理（默认开启的线上路径，`src/memory/short_term.py`）补 8 例离线单测——`tests/unit` 此前对 `src/memory/` 零引用，覆盖它的只有依赖真实服务的 scripts 集成脚本；用例搬运自该文件尾部 `__main__` 自检并补单例注入 / 摘要截断 / None 历史等分支
- 19 篇 2026-08 写就的历史文档（DESIGN / ARCHITECTURE / W1-W3 验收 / 规划稿 / guide 系列）顶部加存档说明横幅，注明其中 Celery / Docling / litellm 等描述与"记忆/MCP 为空"的判断已过时，现状以 README/CHANGELOG 为准
- README（中/英）LongBench 节补两处口径注记：协议明确"最终上下文 = 精排后 top-5 片段"；状态注记下新增 180 题抽样试跑的两点观察（摘要类 4 数据集占 34% 题量 / ~52% 费用且与 top-5 证据供给结构性不匹配；问答类瓶颈在召回侧，narrativeqa / qasper / musique 证据含答案 13% / 29% / 27%）

### 验证口径（诚实声明）

- 单测 203 passed；ruff 按项目全规则（E/F/I/N/W）在 src+apps+tests 上全过（CI 口径自此对齐 pyproject）
- LongBench **180 题抽样试跑**（12 数据集 × 15，Windows + SiliconFlow `DeepSeek-V4.1-Flash`）：宏平均 29.65、0 出错（主轮 6 题超时被自动重试全部救回）、LLM 费用 ¥5.61，外推全量 2,350 题约 ¥74（02:00–08:00 半价时段约 ¥37）；**抽样数字只用于估成本与排查流程，不作为对外数字**，全量结果待产出后再更新 README 的基准注记
- 试跑抓到并修掉三个问题：① **用量计量虚高数十倍**——DeepSeek 风格流式端点逐 chunk 回报*累计* usage，LangChain 逐块求和（实测单题 5.1M 输入）；改为在 chat model 类上取末块/响应的 usage，并用回调计数对账；② **"禁用联网搜索"只摘环境变量不够**——`get_settings()` 会把 `.env` 的 key 补回来而 `web_search` 调用时才读它（首轮抽样仍发生 37 次联网搜索 → 该轮作废）；现在从工具表摘除并把函数换桩，收尾日志哨兵复核；③ `deeprag init-db` 在**真实 MySQL 8.0** 上验证三种情况（全新建库 / 幂等重跑 / 存量库补列补索引）
- 用量计量探头挂在 langchain-openai 的 `_astream` / `_create_chat_result` 私有入口上，上游重构会失效——失效时报告标注"用量偏低"，不会静默虚高
- **未覆盖**：macOS / Linux 宿主机（本机 Windows）；LongBench 得分同时受 LLM / embedding / rerank 影响，只代表试跑写明的模型组合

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

[1.0.1]: https://github.com/wzxsdf/DeepRAG/compare/v1.0.0...v1.0.1
[1.0.0]: https://github.com/wzxsdf/DeepRAG/compare/v0.4.0...v1.0.0
[0.4.0]: https://github.com/wzxsdf/DeepRAG/compare/v0.3.1...v0.4.0
[0.3.1]: https://github.com/wzxsdf/DeepRAG/compare/v0.3.0...v0.3.1
[0.3.0]: https://github.com/wzxsdf/DeepRAG/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/wzxsdf/DeepRAG/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/wzxsdf/DeepRAG/releases/tag/v0.1.0
