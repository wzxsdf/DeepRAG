# DeepRAG v1.1 实施与验收记录（草案）

> 记录日期：2026-12-25
> 代码基线：`main`（v1.0.1 之后的对公网硬化改动；尚未打 v1.1 tag）
> 结论：**六个 P0 工作包已实现并通过本机自动化验证与本机生产 compose staging 演练（含真实备份恢复、真实模型端到端与成本账本）；WP-02 已补齐查询级并发租约、全局日预算、紧急停用开关、重置计数与最近用量接口。M1 真实公网验收尚未通过，不能把本页当作正式发布验收。**

## 1. 已实现

| 工作包 | 实现 |
|---|---|
| WP-01 公网入口与配置 | 独立 `docker-compose.prod.yml` + Caddy（自动 TLS、HSTS/CSP、仅 80/443、内部网络）；`PUBLIC_BASE_URL` 驱动本地上传 URL；可信代理头按生产 profile 开启；`APP_ENV=production` 启动校验拒绝占位密钥/默认口令/开放注册/localhost/演示数据/无预算或价格表；CI 校验生产 compose；tag 触发的 GHCR 镜像发布工作流。本地 `docker-compose.full.yml` 不改。 |
| WP-02 持久配额与成本 | 迁移 `005`：`user_quota_overrides`、`quota_counters`、`usage_ledger`；迁移 `006`：`ops_switches`、`model_call_leases`。生产查询按用户/全局预扣月 token/费用与请求数，结束按实际 usage 结算，失败保留预扣；流式/非流式/重试/Agent/Embedding/Rerank 接入采集；全站月/日费用硬顶与 80% 告警；查询级模型并发上限（MySQL 租约、到期自动回收、429 `model_concurrency`）；管理员紧急停用 `model_calls` 开关（即时生效，无需重启；查询入口 503、worker 不再认领新任务）；管理员可查看当前用量、最近账本明细、覆盖额度、重置用户计数（审计）。 |
| WP-03 上传/解析边界 | 每用户存储/文档/待处理任务/KB 配额与磁盘水位；presign 检查，confirm 在每用户 MySQL 命名锁内复检；本地预览 `FileResponse` 流式/Range；PDF 在可杀子进程解析（墙钟超时、页数/提取字符上限、POSIX CPU/内存 rlimit）；worker 可配并发与每用户活跃任务上限；停用/注销账号时取消其任务，worker 预检与发布事务均拒绝已停用的 owner/uploader。 |
| WP-04 账号/管理员/审计 | `users.role/is_active/token_version`；邀请码哈希存储、邮件绑定、过期/次数/撤销、并发单赢家；`invite_codes`、`audit_logs`；管理员 API 用户列表/启禁用/角色/重置密码/**注销用户及数据**/邀请/审计/配额；最小管理员 Web 页 `/admin`（用户/邀请/运行状态/紧急开关/审计，仅 admin）；`deeprag admin bootstrap`；禁用/重置/改密撤销旧 JWT 与 MCP；普通用户不能访问 `/metrics` 或 `/admin/*`。 |
| WP-05 备份恢复 | `src.ops.qdrant_backup` 原生快照流；`scripts/ops/backup.sh` 停写一致点备份 MySQL/Qdrant/对象卷并生成清单/SHA256、可选 GPG 加密、异机 hook、保留清理、成功标记与 `last_failure.json` 失败标记；`scripts/ops/restore.sh` 校验、恢复三份数据、清 Redis、启动并等 ready。 |
| WP-06 可观测性与 runbook | `src.ops.metrics` 采集队列/最老任务/失败/过期租约/月费用/日费用/磁盘/备份/备份失败标记/worker 心跳；`python -m src.ops.alert_check` 输出告警并可 POST webhook；管理员 `GET /api/v1/admin/observability` 另含进程内 `runtime`（HTTP 状态分类与延迟 p50/p95/p99、chat 模型调用/错误/延迟、SSE 完成/中断）；Caddy/容器日志轮转、no-new-privileges；[部署与运维手册](V1_1_OPERATIONS.md)。 |

## 2. 本机实测

| 检查 | 结果 |
|---|---|
| `ruff check src apps tests` | 通过 |
| `python -m pytest tests -q` | **391 passed, 52 skipped**（集成按 `DEEPRAG_IT` 门控） |
| `DEEPRAG_IT=1 pytest tests/integration -q` | **52 passed**（198.9s）；真实 MySQL 8.0.46、Qdrant 1.15.5、Redis 7。包含迁移 005/006 升级/并发、邀请码并发兑换、JWT 撤销、配额并发预扣/重启持久、存储配额释放、每用户 worker 认领上限、账号注销与停用任务回收、全局日预算、模型并发租约、紧急停用开关、管理员用量/重置、并发准入/结算死锁回归、完整上传入库 smoke（走真实 PDF 隔离子进程） |
| 前端 `npm run lint / test / build` | 0 errors（1 既有 warning）、12 passed、构建通过 |
| `docker compose ... config --quiet` | 本地全栈与生产模板均通过（生产模板用 `.env.production.example` 做静态解析） |
| `bash -n scripts/ops/{backup,restore}.sh` | 通过；另见 §2.1 的真实脚本演练 |

新增自动化主要见：`tests/unit/test_v11_*.py`、`tests/integration/test_v11_*_real_mysql.py`。

### 2.1 本机生产 compose（staging）实测 — 2026-12-25

环境：Windows Docker Desktop；独立 project `deeprag-v11-stage`；用 `docker-compose.prod.yml` 启动本地
构建的镜像（`deeprag-api:v1.1-stage`、`deeprag-web:v1.1-stage`）+ `caddy:2.10.2-alpine`、
`mysql:8.0.46`、`redis:7.4-alpine`、`qdrant:v1.15.5`。临时 `.env.production` 用随机密钥（未提交）；
staging 域名 `rag.local` 使用 Caddy 内部 CA，经 `curl --resolve rag.local:443:127.0.0.1 -k` 访问。
LLM/Embedding key 为占位值，因此本轮**未**验证真实模型问答/真实文档入库（见 §3）。

已实测：

- 全栈 `up -d` 后 api/mysql/redis healthy；经 Caddy HTTPS `GET /health/ready` 返回 200
  `{"status":"ready"}`；HSTS/CSP/X-Content-Type-Options 响应头存在；Web `/` 返回 200。
- `deeprag admin bootstrap` 创建管理员；管理员登录；管理员创建邀请码，普通用户凭邀请码注册（200）；
  普通用户访问 `/api/v1/admin/users` → 403；管理员 `GET /api/v1/admin/observability` → 200。
- 管理员停用用户 → 旧 JWT `/auth/me` 401；重新启用 → 旧 JWT 仍 401（token_version 撤销）；
  重新登录 200。普通用户 `POST /api/v1/kbs` 创建私有知识库 200。
- 备份/恢复演练 3 轮（`bash scripts/ops/{backup,restore}.sh`，真实 compose 栈 + 真实 MySQL/Qdrant/
  对象卷）：
  - **第 1 轮：新装、Qdrant 尚无集合。** backup exit 0，归档 4,335 B；随后管理员重置该用户密码
    （旧密码登录 401、新密码 200）、创建 `AfterBackupKB`、删除原 `Stage private KB`；
    restore exit 0，**22.3 秒**后容器内 `/health/ready` 200。恢复后：备份时的密码重新可用（200）、
    重置后的密码 401、KB 列表只剩原 KB、`token_version` 回到 2、备份时签发的 JWT 重新有效、
    管理员会话正常、observability 200；恢复后再新建并删除 KB 成功。
  - **第 2 轮：真实 Qdrant 集合 + 2 个 point。** backup exit 0，**19.3 秒**，归档 37,458 B；随后
    删 point 1、加 point 3（集合变为 [2,3]）；restore exit 0，**28.3 秒**到 ready；恢复后 point
    集合为 [1,2]、count=2、payload 为 `drill-v1`，恢复后的 API 校验重复通过。
  - **第 3 轮：对象卷。** 先写入 `/data/objects/drill/probe.txt`（23 B），backup 19.3 秒，归档
    38,083 B；删除该文件后 restore exit 0，**22.3 秒**到 ready；文件内容
    `deeprag-object-drill-v1` 恢复，Qdrant [1,2] 仍在。
  - 每轮归档的 `SHA256SUMS` 校验通过、`last_success.json` 更新；`restore.sh` 的 Redis FLUSHALL
    执行；重启后 caddy/api/worker 正常、api 恢复 healthy。
  - 上述时间只是本机 staging 小数据量（MySQL dump 约 21 KB、2 个 point、1 个 23 B 对象）的演练值；
    RPO 仍取决于生产备份频率，RTO≤2h 目标未在真实 Linux 服务器/生产数据量下验证，不能当保证。

### 2.2 staging 演练中发现并修复的问题

- 新装无 `chunks` 集合时，`QdrantWriter` 的检索与按 KB/版本删除 points 被 Qdrant 404 冒泡为 500：
  现在无集合时检索视为空结果，`delete_by_kb`/`delete_by_version` 幂等 no-op。
- 新装无集合时 `backup.sh` 的 Qdrant snapshot 创建 404：`src.ops.qdrant_backup` 用
  `DEEPRAG_QDRANT_EMPTY_COLLECTION_V1` 标记空集合；恢复该标记时删除备份之后新建的集合，避免
  孤儿 points（同轮测试：空集合备份恢复后新建/删除 KB 200）。
- Qdrant 快照恢复上传原先误用 PUT（该 API 实为 POST `/collections/{name}/snapshots/upload`，404）：
  已改正，并把 HTTP 错误响应体带入异常。
- `restore.sh` 的 ready 检查改为在 API 容器内请求 `http://127.0.0.1:8000/health/ready`，不再依赖
  宿主机 DNS/证书；中途失败会打印“服务可能停止、数据可能只恢复了一半，修复后重跑同一条命令，
  成功前不要放流量”，且不会把失败当成功。
- backup/restore 在 Windows Git-Bash/MSYS 下容器路径、`tar -f -` 被改写，GNU tar 把 `E:\...` 当
  远端归档：已加 `MSYS_NO_PATHCONV=1`，并区分 docker 参数（`cygpath -m`）与宿主机工具
  （`cygpath -u`）；Linux 上无影响。

### 2.3 账号注销与停用任务回收（真实 MySQL 集成）

- 新增管理员接口 `DELETE /api/v1/admin/users/{user_id}`：先停用账号并撤销全部会话，再逐文档清理
  Qdrant points 与对象存储（原文 / parsed / chunks / parent），清理 MySQL chunks/jobs/versions，
  最后单事务删除用户业务行。删除范围：该用户拥有的私有 KB 及其全部文档、该用户经
  `upload_tickets` 上传到公共 KB 的文档（公共 KB 保留、文档软删）、上传票据、会话/消息、
  配额覆盖与用户维度计数器、`user_facts`、`memory_write_queue`、可选 `agent_memory` 向量，
  最后删除 `users` 行。**保留** `audit_logs`（追加式 `user.delete` 审计）与 `usage_ledger`
  （成本记账证据；无正文/密码）。操作前账号先被停用，失败重试安全（外部删除幂等）。
- 保护：不能删除自己（409）；不能删除最后一个活跃管理员（409）；不存在返回 404；他人 KB、
  文档、全局费用计数器不受影响。
- 停用（`PATCH /api/v1/admin/users/{id}`，`is_active=false`）会立即把该用户作为 owner 或
  uploader 的 PENDING/RUNNING 入库任务置 `CANCELLED`、版本置 `CANCELLED`，并写审计。
  worker 的上下文加载与发布事务内都校验 owner（私有 KB）/uploader（公共 KB）的 `is_active`：
  已被停用或注销的账号即使任务已认领、甚至已到发布窗口，也会中止/回滚，不能写入
  `INDEXED`/active 版本；仍持有效租约的 worker 可清理本次部分写入。重新启用不会自动恢复
  已取消的任务。
- 实测（`tests/integration/test_v11_account_offboarding_real_mysql.py`，真实 MySQL 8.0.46）：
  删除后目标 users / 私有 KB / 文档版本 / chunks / jobs / tickets / 会话消息 / 配额覆盖 /
  用户计数器 / 记忆行均为 0，他人 KB 与文档仍在，公共 KB 保留且上传文档软删；Qdrant 按版本、
  对象存储按 key/前缀清理；`usage_ledger`、全局计数器与 `user.delete` 审计保留。停用后旧 JWT
  401、任务与版本为 CANCELLED、审计含 `jobs_cancelled=1`；worker 对已停用 owner 与公共 KB
  uploader 在预检/发布事务两个路径均不发布，`_publish_success` 返回 `OWNER_DISABLED` 并回滚。
  可选 `agent_memory` 清理只做了离线单测（默认 `MEMORY_LONG_TERM_ENABLED=false`）。

### 2.4 WP-02 运行控制补齐（迁移 006，真实 MySQL 集成）

- **全站日费用预算**：`GLOBAL_DAILY_COST_BUDGET_MICROS`（0=不启用）与全站月预算同时生效。
  预扣时同时计入 `mc:global:day:{YYYYMMDD}` 与 `mc:global:{YYYYMM}` 计数；`settle_query` 按实际
  费用多退少补，失败请求保留预扣；worker 的 `record_usage` 也计入日/月全局计数。超限在调用模型前
  返回 429 `global_daily_budget` / `global_budget`；observability 采集日费用并在达到 80% 时告警。
- **紧急停用开关**：`ops_switches` 表中 `model_calls` 行；管理员 `GET /api/v1/admin/ops-switches`、
  `PUT /api/v1/admin/ops-switches/model_calls`（`{"enabled":true,"reason":"..."}`）即时切换并写
  `ops_switch.update` 审计。`/query`、`/query/stream` 在预扣与任何模型调用之前检查：开启时返回
  503（含原因），不写账本/不扣配额；worker 的 `run_once` 在认领前检查，开启时不再认领新入库任务
  （因此不再发起 Embedding 计费）。无该行时默认开启服务。
- **查询级模型并发上限**：`MODEL_MAX_CONCURRENT_QUERIES`（0=不启用；生产模板示例为 5）。开始查询时
  在同一事务内取得全局 `sem:query` 锁并维护 `model_call_leases`（带 `expires_at`），超过上限返回
  429 `model_concurrency`；成功/失败/超时结算都会释放租约，进程崩溃遗留的过期租约在下次准入时
  自动回收。锁顺序为 `sem:query → global_day → global → user cost → user tokens → ...`，结算与
  `record_usage` 也按此顺序加锁，避免并发首次建计数器死锁。
- **管理员用量/重置**：`GET /api/v1/admin/usage?user_id=&limit=` 返回最近 `usage_ledger` 明细
  （用途/模型/输入输出 token/费用/是否估算/request_id/时间）；`POST /api/v1/admin/users/{id}/quota/reset`
  删除该用户维度的 `quota_counters`（速率/请求/token/费用）并写 `quota.reset_counters` 审计，
  不动全局计数与 `usage_ledger`（重置额度不等于改写费用历史）。
- **实测**（`tests/integration/test_v11_runtime_controls_real_mysql.py`，真实 MySQL 8.0.46）：
  紧急停用开启后 `_begin_query_accounting` 在 dev/production 两路径都 503、账本 0 行、worker
  `run_once` 返回 False 且 PENDING 任务不被认领，关闭后恢复；日预算 1500、预扣 1000 时第一笔
  500 实际费用后第二用户被 `global_daily_budget` 拒绝，结算/`record_usage` 后日、月计数一致；
  并发上限 1 时第二个 begin 被 `model_concurrency` 拒绝，结算释放、过期租约回收、两个并发 begin
  只有一个赢家；管理员重置后用户月计数归零而全局计数与账本保留，`/admin/usage` 返回明细与
  `estimated` 标记。迁移 006 在空库/存量库升级/并发迁移测试中被记录一次。

### 2.5 升级/回退与生产资源上限演练（2026-12-25，本机 staging）

环境：本机 Docker Desktop，独立 project `deeprag-v11-upgrade`，同一套 `docker-compose.prod.yml`（临时随机
密钥，未提交）。旧镜像 `deeprag-api:v1.1-stage`（`218a19b`，schema 005）→ 候选镜像
`deeprag-api:v1.1-candidate`（本轮代码，schema 006）。bootstrap 管理员、邀请注册好友、各自 KB 作为种子
数据，经 Caddy HTTPS（`rag.local`）校验。

- **升级前**：`schema_migrations` = 001..005；`GET /api/v1/admin/ops-switches` 404（旧镜像无此接口）；
  管理员/好友登录与各自 KB 正常。
- **升级**：只改 `.env.production` 的 `DEEPRAG_API_IMAGE` 后 `docker compose up -d api worker`（不重建源码、
  不手工改数据），**10.9 秒**到 `/health/ready` ready；`schema_migrations` 补上 `006`；旧数据仍在
  （好友 `Upgrade private KB`、管理员 `Upgrade admin KB` 均可查）；新接口 `GET /admin/ops-switches` 200
  （`model_calls=false`）。通过 HTTPS 打开紧急开关（reason=`upgrade drill`）后 `POST /api/v1/query`
  返回 503 且 detail 含“运维紧急停用: upgrade drill”；`GET /admin/usage` 200 且 count=0；关闭开关；
  管理员新建 `PostUpgrade KB` 成功。
- **回退**：把 `DEEPRAG_API_IMAGE` 改回旧镜像并 `up -d api worker`，**10.9 秒**到 ready；迁移记录仍为
  001..006（只前滚不回滚 schema），旧接口 404，但好友/管理员登录与 KB（含升级后新建的 `PostUpgrade KB`）
  全部仍在 —— 旧镜像忽略新增的 006 表，数据未受回退影响。这是相邻本次提交之间的回退，未做真实生产
  升级窗口/跨多版本回退演练。
- **异机 hook**：回退后的生产栈执行 backup 并设置 `BACKUP_OFFSITE_CMD='cp -t <offsite dir>'`、
  `BACKUP_REQUIRE_OFFSITE=1`：exit 0（19.4 秒），归档 4,659 B 同时出现在本机备份目录与 offsite 目录，
  两份 SHA-256 相同，`last_success.json` 更新。GPG 加密因本机无 gpg 未实测。
- **资源上限**：生产 compose 为 7 个服务设置 `mem_limit`/`cpus`/`pids_limit`（MySQL 1g/2CPU/512pids、
  Redis 256m/0.5/256、Qdrant 1g/2/512、API 1g/2/512、worker 2g/2/512、Web 128m/0.5/128、
  Caddy 128m/1/256，可用环境变量覆盖）；`docker compose config` 通过，`docker inspect` 实测这 7 个容器
  HostConfig.Memory/NanoCpus/PidsLimit 与配置一致。这是资源上限生效证据，不是容量压测
  （50 账号/5 并发/20GB 仍未压测）；容器仍以镜像默认用户（root）运行，未做非 root 切换。

### 2.6 worker 存活心跳、备份失败标记与 webhook 送达（2026-12-25）

- worker 每轮 `run_once` 把当前 unix 秒写入 `quota_counters.ops:worker:heartbeat`（写失败只告警、不影响
  任务循环）；observability/告警检查读取为 `worker_heartbeat_age_seconds`，缺失或超过
  `OPS_ALERT_WORKER_MAX_AGE_SECONDS`（默认 120s）时产生告警。
- `backup.sh` 的 EXIT trap 在任何非零退出时写 `$BACKUP_DIR/last_failure.json`
  `{"failed_at":"...","exit_code":N}`；下一次成功备份清除该标记。observability 的 `backup` 返回
  `last_failure_at`/`last_failure_newer`；失败晚于最近成功（或没有成功记录）时告警
  “最近一次备份失败…”。此前只有 `last_success.json` 年龄判断，当天失败要等到超过 36h 才告警。
- 实测（一次性本机 loopback HTTP 接收器 + 测试 MySQL）：`python -m src.ops.alert_check` 在备份目录缺失等
  条件触发下 exit 1；本地 `127.0.0.1` 接收器收到 1 次 POST（`content-type: application/json`），
  payload 含 `text`/`source=deeprag`/`alerts`/`metrics`，文本包含“备份状态异常”“worker 心跳缺失”等告警。
- 单测（`tests/unit/test_v11_ops.py`）：失败标记晚于成功标记 → `last_failure_newer=True` 并产生备份失败
  告警，删除失败标记后告警消失；心跳 600 秒前 → “worker 心跳已过期”，当前心跳 → 无心跳告警；
  `send_webhook` 将 text/alerts/source 作为 JSON POST 到配置 URL。
- 边界：实际通知服务（企业微信/钉钉/邮件网关）与 webhook 重试/静默规则未实测；当前告警检查是
  周期退出码模型（0 正常 / 1 告警 / 2 webhook 失败），需要外部 cron/调度器触发。

### 2.7 前端依赖安全升级（2026-12-25）

- 变更前 `npm audit`（官方 registry）报告 **12** 个漏洞：3 moderate / 8 high / 1 critical
  （axios、vite、react-router、follow-redirects、es-toolkit、nanoid、parse5、hast-util-raw、
  source-map-js、@tailwindcss/typography/postcss-selector-parser 等）。
- 执行 `npm audit fix` 更新 `web/package-lock.json` 到各依赖的已修复版本；对
  `@tailwindcss/typography@0.5.20` 内嵌的 `postcss-selector-parser@6.0.10` 通过 `overrides`
  固定到已修复的 `6.1.6`（与 tailwindcss 已用版本一致）。重新 `npm audit`：**0 vulnerabilities**。
- 回归：`npm run lint` 0 errors（1 既有 warning）、`npm test` **10 passed**、`npm run build` 通过。
- 说明：升级只更新锁文件与 override，未改应用源码；镜像/CI 的 `npm ci` 使用新锁文件。

### 2.8 本地开发路径回归（`docker-compose.full.yml`，2026-12-25）

- 按 README 本地路径（不启用生产模板/TLS/域名/邀请码/持久配额预扣）执行
  `docker compose -p deeprag-v11-localcheck -f docker-compose.full.yml up -d --build`：
  api / mysql / qdrant / redis / web / worker 正常启动，`GET http://127.0.0.1:8000/health/ready` 200；
  本地开放注册 `POST /api/v1/auth/register` 200（role=user），随后建私有 KB、presign → PUT → confirm →
  worker 入库 → 查询 → 预览 → 删除 全链通过。
- 2026-12-25 首次指向仓库 `.env` 中配置的真实模型服务时，EMBEDDING 与 LITELLM 都返回 401
  `{"code":30014,"message":"Token is invalid."}`（密钥已失效，非代码问题）；worker 把任务置 FAILED
 并带可读 `error_msg`，没有崩溃或静默成功。为避免把失效凭据误判成代码回归，又用一份临时 compose 覆盖
  把 EMBEDDING/LITELLM 指向本机 OpenAI 兼容假服务（不提交、不产生外部费用）重跑：
  注册 200、role=user；创建私有 KB；presign 返回本机 `http://localhost:8000` 的 URL（本地开发预期）；
  confirm 后 PENDING → worker 入库 INDEXED；`POST /api/v1/query`（mode=kb）回答
  `The DeepRAG local regression token is COBALT-7421 [1].`，citations=1、grounded=true、
  source=kb_grounded；预览 200 `application/pdf` 且以 `%PDF-` 开头（1090 B）；删除 DELETED，再取 404。
- 结论：本地开发路径（无生产模板/TLS/邀请码/预扣）可跑通。上述 401 的凭据问题已于 2026-12-27 更新
  密钥后解决，真实模型端到端结果见 §2.11。

### 2.9 备份失败路径实测与恢复场景 runbook（2026-12-25）

- 用不存在的 compose 项目实跑 `scripts/ops/backup.sh`：`docker compose stop` 之后 `exec mysql` 报
  `service "mysql" is not running`，脚本 **exit 1**；`$BACKUP_DIR/last_failure.json` 被写出
  `{"failed_at":"2026-12-25T07:07:39Z","exit_code":1}`，没有生成 `last_success.json`；失败 trap 生效，
  后续成功备份会清除该标记（脚本逻辑 + 单测覆盖）。
- `docs/V1_1_OPERATIONS.md` §5.1 新增“误删文件 / 单库 / 整机”三类恢复场景的具体命令与前置条件：
  整机恢复已在本机 staging 演练；单库 MySQL-only 与单对象/单向量恢复为使用步骤，明确标注未单独演练，
  并强调三份数据不一致时应走整机恢复。

### 2.10 运行时 HTTP / 模型 / SSE 指标（2026-12-25）

- `GET /api/v1/admin/observability` 新增 `runtime`：
  - HTTP：请求总数、`2xx/3xx/4xx/5xx/other` 分类计数、延迟的 p50/p95/p99/max（最近 2000 个样本）；
  - chat 模型：调用总数、错误数、按 purpose（generate/fast/...）的 calls/errors、在途数、延迟分位；
  - SSE：`completed` 与 `aborted_or_failed` 计数。
- 接入点：`request_id_middleware` 在 `finally` 记录状态/耗时（未捕获异常按 5xx 记）；`ModelUsageCallback`
  的 start / end / error 记录模型调用（即使没有配额 collector 也会记）；流式 `event_gen` 的 `finally`
  按是否产出 `done` 记录 SSE 完成/中断。
- 单测 `tests/unit/test_v11_telemetry.py`：状态分桶、p50/p95/max、模型成功/失败与 purpose 统计、SSE
  完成/中断、无 collector 时回调仍记录、reset；全量单测与真实服务集成回归通过（52 passed）。
- 边界：**进程内**计数，单 API 进程有效，重启清零；worker 与 `alert_check` 外部进程看不到 API 内存计数；
  没有接 Prometheus 直方图或持久化时序库，告警逻辑当前不直接消费这些 `runtime` 计数（仍用数据库/文件
  指标）。这是最小可观测性补充，不替代实际监控系统。

### 2.11 真实模型本地端到端回归（2026-12-27，密钥更新后）

`.env` 于 2026-12-27 更新后，`EMBEDDING`（`BAAI/bge-m3`，返回 1024 维）与 `LITELLM`
（`deepseek-ai/DeepSeek-V4.1-Flash`）的直接探活均 200。以 `docker-compose.full.yml` + 临时覆盖
`SEED_DEMO=false`（不提交）启动本机全栈，按 README 本地路径用**真实模型服务**重跑：

- 注册 200（role=user）→ 建私有 KB → presign/PUT/confirm（PENDING）→ **worker 真实入库
  6.0 秒到 INDEXED** → `POST /api/v1/query`（mode=kb）**6.7 秒**回答
  `The DeepRAG local regression token is COBALT-7421 [1].`，citations=1、grounded=true、
  source=kb_grounded，citation preview 为入库原文片段。
- 预览 200 `application/pdf`、以 `%PDF-` 开头、1090 B；删除返回 DELETED，再取 404。
- 这是真实 LLM/Embedding 下的本地完整链路（开放注册、无邀请码/TLS/持久配额预扣），不是假 provider。
  仍**未**覆盖：生产 profile 下的真实模型用量账本/费用对账（local 开发模式不启用持久配额），以及
  供应商账单逐调用核对。

### 2.12 生产 profile + 真实模型 staging 端到端（2026-12-27）

用 `docker-compose.prod.yml` + 临时 `.env.production`（Caddy 本地 CA、域名 `rag.local`、随机 DB/Redis/Qdrant/
JWT 密钥，模型配置取自更新后的 `.env`；镜像为本机由当前源码构建的 api/web）启动生产栈，经 Caddy HTTPS
（`curl --resolve rag.local:443:127.0.0.1 -k`）完成：

- `deeprag admin bootstrap` 管理员登录（role=admin）；管理员创建绑定邮箱的邀请码 → 好友邀请注册 200 →
  普通用户访问 `/api/v1/admin/users` **403**。
- 好友创建私有 KB → presign 返回 `https://rag.local/...`（非 localhost）→ PUT → confirm（PENDING）→
  worker 用**真实 Embedding** 入库，**6.2 秒**到 INDEXED → `POST /api/v1/query`（mode=kb）**6.3 秒**
  回答 `DeepRAG 生产 beta token 是 MAGENTA-9127 [1]。`，citations=1、grounded=true、source=kb_grounded。
- `GET /api/v1/admin/usage?user_id=...` 返回 **6 行**真实账本：purpose 为 `embedding`/`fast`/`generate`/`rerank`，
  模型为 `BAAI/bge-m3`、`deepseek-ai/DeepSeek-V4.1-Flash`、`BAAI/bge-reranker-v2-m3`；合计
  prompt_tokens=648、completion_tokens=129、cost_micros=**2328**（¥0.002328），其中 4 行 `estimated=true`
  （按设计 embedding/rerank 为文本估算，chat 优先用供应方 usage）。`/admin/observability` 的
  `global_daily/monthly_cost_micros` 同为 2328；`runtime.http.requests_total=23`、`runtime.model.calls_total=3`。
- 预览 200 `application/pdf` 且 `%PDF-` 魔数正确；删除返回 DELETED、再取 404。
- 仍未做：向真实供应商账单/usage 导出逐调用对账；以及流式/超时/工具多轮在真实模型下的账本核对。

### 2.13 API/worker 非 root 运行与恢复脚本适配（2026-12-27）

- `docker-compose.prod.yml` 新增一次性 `objects-init`（root，仅 `mkdir -p /data/objects && chown -R
  10001:10001`），api/worker 以 `user: "10001:10001"` 运行（`HOME`/`TMPDIR` 指到 `/tmp`），并依赖
  `objects-init` 成功完成；`restore.sh` 在对象卷恢复前也以 `--user 0:0` 仅修正属主。
- 本机 production staging（真实 MySQL/Qdrant/Redis、临时随机密钥与 `.env` 真实模型凭据）实测：
  - `compose ps -a`：objects-init **exited 0**、api healthy、worker running、其余服务正常；
    `exec api id -u` 与 `exec worker id -u` 均为 **10001**；`/data/objects` 属主 `10001:10001`，
    api 与 worker 都能在对象卷写/删探针文件。
  - 管理员 bootstrap+登录 → 建 KB → 上传真实 PDF → confirm → worker 以 10001 完成入库
    （**15.4 秒** INDEXED）。
  - 以 10001 运行 `backup.sh` 成功（归档 **22,200 B**）；通过 API 删除该文档后运行 `restore.sh`：
    **exit 0、32.3 秒**到 ready，日志含 `ensure object volume ownership for non-root api/worker
    (uid 10001)`；恢复后管理员登录成功，文档列表为 `nonroot (INDEXED)`、`GET /documents/{id}` 200
    INDEXED；api/worker 仍为 uid 10001，`/data/objects` 属主与可写性正常。
- 边界：非 root 只覆盖 **API/worker**；MySQL/Redis/Qdrant/Web/Caddy 仍以各自镜像默认用户运行。
  `alert_check` 若挂载宿主机备份目录（`backup.sh` 设 700），文档命令用 `--user 0:0` 只读读取（不写数据）。

### 2.14 最小管理员 Web 页（2026-12-27）

- 前端新增 `/admin` 页面（`role === "admin"` 时侧栏显示“管理后台”；直接访问但非管理员只显示
  “需要管理员权限”卡片，后端仍以 `require_admin` 403 为安全边界）：
  - 用户：搜索列表、启禁用、设/撤管理员（调用 `PATCH /admin/users/{id}`）；
  - 邀请码：创建（可选绑定邮箱/有效小时/次数，明文只展示一次并可复制）、列表、撤销；
  - 用户配额：选中用户后查看当前月查询/token/费用与全站费用，编辑
    `monthly_queries/monthly_tokens/monthly_cost_micros/max_documents/max_storage_bytes` 覆盖值
    （留空保存=恢复默认，0=不启用），并可重置该用户配额计数（`GET/PUT /admin/users/{id}/quota`、
    `POST /admin/users/{id}/quota/reset`）；
  - 运行状态：`/admin/observability` 的 alerts、全站日/月费用、最老任务、最近一小时失败、过期租约、
    worker 心跳、备份状态、HTTP 请求数；
  - 模型调用紧急开关：显示并切换 `model_calls`（写原因，调用 `PUT /admin/ops-switches/model_calls`）；
  - 最近审计列表。
- 前端验证：`npm run lint` 0 errors（1 既有 warning）；`npm test` **12 passed**（新增
  `adminErrorMessage` 2 项）；`npm run build`（tsc -b + vite build）通过。管理员 API 的权限与行为
  已有真实 MySQL 集成测试覆盖。
- **无头 Chrome 烟测（2026-12-27）**：在 local check 栈（真实后端 + `npm run dev` 的 Vite，5173 被既有
  进程占用故用 5174）上，通过 Chrome DevTools Protocol 写入管理员 token 的 localStorage 后打开
  `/admin`：页面渲染出 管理后台/运行状态/模型调用紧急开关/邀请码/最近审计/ops@rag.local/配额 等；
  用 JS click 点击某用户行“配额”按钮后出现“用户配额：”、保存配额、重置本用户计数、月 token 数等
  字段，无“加载失败”/“需要管理员权限”。页面最终 URL 为 `/admin`。非管理员访问的浏览器展示未
  单独点验（后端 403 已有集成测试）。
- 边界：页面文案硬编码中文（仅导航 `nav.admin` 有中英词条）；未做用量明细图表、注销确认弹窗
  （仍走 API/CLI）。

### 2.15 容量烟测（50 账号 + 6 并发查询，真实模型）与死锁修复（2026-12-27）

- production compose staging（真实 MySQL/Qdrant/Redis、真实模型凭据、Caddy 本地 TLS；
  `MODEL_MAX_CONCURRENT_QUERIES=5`，仅本 staging 把 `AUTH_REGISTER_MAX_PER_HOUR` 调到 500）：
  - 管理员创建 50 个一次性邀请码 → 50 个邮箱逐一注册成功（约 27 秒）；脚本运行轮次之间累计可见
    admin 用户列表 151 条（1 管理员 + 150 个容量账号）。
  - 容量用户建 KB、上传真实 PDF → worker 真实 Embedding 入库 **6.2 秒 INDEXED**。
  - 同时发 6 个不同问题的真实模型查询：**5 个 200**（回答含 `IVORY-4419`、citations=1，约 5.8–7.6 秒），
    第 6 个 **0.4 秒即返回 429**（detail“当前并发查询已满，请稍后重试”）。随后串行再发 1 个 → **200**
    （4.6 秒），证明租约释放后可继续查询。
  - 账本总计 88 行、cost_micros 合计 36,058（¥0.036058）、estimated 54 行；
    observability `global_daily/monthly_cost_micros=36058`，`runtime.http.requests_total=130`、
    `runtime.model.calls_total=21`。
- **烟测抓到的真实并发缺陷（已修复）**：修复前 6 并发中的第 6 个返回 **500**（不是 429），API 日志是
  MySQL `1213 Deadlock`：
  - `settle_query` 的计数更新顺序（tokens→cost→global→global_day）与 `begin_query`
    （global_day→global→cost→tokens）相反，且未取 `sem:query`；
  - `_lock_counter` 的 `INSERT IGNORE + SELECT ... FOR UPDATE` 在 6 路并发首次准入时多个事务对同一
    已有行先拿共享锁再升级 X 锁，同样会死锁；此前 2 并发的集成测试没有覆盖到。
  - 修复：`settle_query` 先取 `sem:query` 并按 global_day→global→user cost→user tokens 顺序更新；
    `_lock_counter` 改为 `INSERT ... ON DUPLICATE KEY UPDATE` 直接取得 X 锁。新增真实 MySQL 回归
    `test_concurrent_admission_and_settlement_do_not_deadlock`（8 轮：5 个持有租约 + 并发 begin/settle，
    无异常且租约清零）；修复后 capacity 烟测得到上述 5×200 + 1×429。
- 边界：这是 50 注册账号 + 6 并发查询的烟测，**不是**完整 50 账号/5 并发/20GB 容量基准；未测大文件
  并发、长时稳定性、20GB 存储与延迟 SLO。

### 2.16 用量对账导出入口（2026-12-27）

- 新增只读命令 `python -m src.ops.usage_report [--days N] [--format json|csv] [--user-id U]`：
  按 `day / model / purpose` 汇总 `usage_ledger` 的 calls、prompt/completion tokens、cost_micros、
  estimated_calls、estimated_ratio；JSON 输出附 totals，CSV 可直接与供应商账单/财务表对照。
- 单测 `tests/unit/test_v11_usage_report.py` 覆盖查询过滤参数（days/user_id）、聚合字段和
  estimated_ratio、CSV 表头/行格式、summarize 合计；对测试 MySQL 运行
  `python -m src.ops.usage_report --days 30` 返回 `rows: []` 与全 0 totals 正常。
- 运维手册补充调用方式（api 容器内只读执行）。边界：仍未取得供应商账单导出做逐调用核对；
  该入口让核对可执行，但不等于已完成真实账单对账。

## 3. 尚未完成、不能声称已通过的发布门禁

1. **真实公网部署**：真实域名/DNS/证书签发、外部客户端串通、端口扫描、代理真实 IP 对抗测试、Caddy+Compose 整栈启动。当前只做了配置静态校验，未在真实 Linux 服务器上起生产栈。
2. **生产环境备份恢复**：已在本机 staging 生产 compose 上完成 3 轮真实备份→改数据→恢复→登录/KB/
   Qdrant/对象文件验证（§2.1）；但仍需在真实 Linux 服务器、生产数据量、真实文档入库后完成
   “引用/原文/继续入库”的恢复验收，以及 GPG 加密与真实服务器上的升级回滚演练。生产 RPO/RTO 仍是目标，
   不是达成值。（§2.5 已在本机 staging 完成相邻版本的镜像升级/回退与 offsite hook；GPG、真实
   Linux/生产数据量与跨版本回退仍未实测。）
3. **真实模型费用对账**：Collector/Cost 计算、并发、预扣和账本落库有自动化；真实模型本地端到端已通过
   （§2.11），生产 profile 下的真实 `usage_ledger` 也已核对（§2.12：6 行、2328 微元，与 observability
   日/月计数一致），并新增按天/模型/purpose 的只读导出（§2.16）。但仍未拿真实供应商账单/usage 导出
   做逐调用对账；流式 usage 合理性校验仍可能把
   无法确认的实际用量按保守估算计；Embedding/Rerank 按文本估算、未取 API 实际 usage。
4. **镜像发布**：GHCR 工作流只在 `v*` tag 上运行；v1.1 尚未发布 tag，生产模板中的 `v1.1.0` 镜像还不存在，需先用真实版本 tag 构建或按手册提供不可变镜像。
5. **仍缺的功能**：用户自助公开注册/邮箱验证/找回密码、内容审核等 M2 能力。最小管理员 Web 页已提供
   用户/邀请/配额查看与编辑/运行状态/紧急开关/审计；重置密码、注销用户、最近用量等仍走 API/CLI。
6. **生产运行加固待实测**：compose 已设 `mem_limit`/`cpus`/`pids_limit` 且 `docker inspect` 证实生效（§2.5），
   API/worker 已切到非 root uid 10001 并在 staging 验证上传/入库/备份/恢复（§2.13）；已完成 50 注册账号 +
   6 并发查询的轻量烟测（§2.15），但未做完整 50 账号/5 并发/20GB 容量基准与长时稳定性；
   MySQL/Redis/Qdrant/Web/Caddy 仍为镜像默认用户，未做只读根文件系统。
7. **WP-02 仍需如实说明的边界**：并发闸门是查询级（一次查询内的 LLM/Embedding/Rerank 都受该
   查询租约占位约束），worker 入库的 Embedding 调用不受此闸门限制（费用照常入账）；紧急停用只拦截
   新查询与新 worker 认领，已开始的查询/任务不会强制中断；并发租约按租期（默认
   `QUERY_DEADLINE_SECONDS + 60`）过期为上限，长于该租期的停滞请求提前释放可能多放行。尚未与
   真实供应商账单做逐调用对账（§3.3）。

## 4. 当前状态

开发工作已把本地路径保留为回归门禁；本机 staging 的生产 compose 与真实备份恢复演练已通过。
真实域名/DNS/证书、真实模型用量/账单与生产环境恢复证据补齐前，状态保持为
**M0 实施完成、M1 公网验收待执行**，不创建 v1.1 Release。
