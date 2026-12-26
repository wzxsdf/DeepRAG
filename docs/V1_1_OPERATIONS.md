# DeepRAG v1.1 部署与运维手册

> 适用：`docker-compose.prod.yml` 的单机邀请制公网 Beta。首次上线前请阅读
> [v1.1 规划](V1_1_PUBLIC_DEPLOYMENT_PLAN.md)；本手册中的“建议值”需在真实服务器验收时确认。

## 1. 本地开发不受影响

`docker-compose.full.yml`、`.env.example` 与 `README.md` 的本地流程保持不变（新注册/改密
最少 8 位，已有账号登录不受影响）。`APP_ENV` 默认是 `development`，不会启用生产模板的
TLS、邀请码、费用预算硬门槛或管理员 bootstrap；本地仍可开放注册、灌演示数据、用 localhost
启动。生产校验只在显式 `APP_ENV=production` 时生效。

## 2. 首次生产部署

前置：一台 Linux 服务器，公网域名 A/AAAA 记录指向它；安全组/防火墙只放行 SSH 和 80/443。
安装 Docker Engine 与 Compose v2，并给仓库目录留足磁盘。

```bash
git clone https://github.com/wzxsdf/DeepRAG && cd DeepRAG
cp .env.production.example .env.production
chmod 600 .env.production
```

编辑 `.env.production`：

- `DEEP_RAG_DOMAIN`、`PUBLIC_BASE_URL`、`API_CORS_ORIGINS` 指向真实 HTTPS 域名；`ACME_EMAIL` 能收证书通知。
- 用密码管理器/`openssl rand -base64 36` 生成 `JWT_SECRET`、`MYSQL_PASSWORD`、`MYSQL_ROOT_PASSWORD`、`REDIS_PASSWORD`、`QDRANT_API_KEY`。示例中的 `replace-*` 占位值会被生产启动校验拒绝。
- 填真实模型端点/密钥与 `USAGE_PRICE_TABLE_JSON`（单位是“微元/百万 token”）；按预算调整 `QUERY_MONTHLY_COST_BUDGET_MICROS` / `GLOBAL_MONTHLY_COST_BUDGET_MICROS`。
- `DEEPRAG_API_IMAGE` / `DEEPRAG_WEB_IMAGE` 填要发布的镜像（建议带版本 tag 或 registry digest）。打了 `v*` tag 时 `.github/workflows/release-images.yml` 会构建并推送到 GHCR；试点测试也可先由本地 `docker build` 生成同仓库名的镜像再填 tag。

启动：

```bash
docker compose --env-file .env.production -f docker-compose.prod.yml up -d
docker compose --env-file .env.production -f docker-compose.prod.yml ps
curl -fsS https://rag.example.com/health/ready
```

入口链路：Caddy 接收 80/443 并自动申请/续期证书，`/api/*` 与健康/文档路径直连 API，其余静态资源
交给 Web nginx。API/Web/MySQL/Redis/Qdrant 端口都不发布到宿主机公网。Caddy 覆盖/追加
`X-Forwarded-For`；只有生产模板设置 `TRUST_PROXY_HEADERS=true`，因此限流才能取到真实客户端 IP。
**不要把 API 端口重新暴露给公网**：此开关依赖“只有可信代理能直连 API”的网络边界。

应用启动会校验生产配置：默认数据库口令、localhost 公网地址、开放注册、演示数据、无费用预算
或无价格表都会拒绝启动。

## 3. 创建管理员与邀请用户

容器内一次性 bootstrap（`--password` 省略时随机生成，只打印一次）：

```bash
docker compose --env-file .env.production -f docker-compose.prod.yml exec api \
  deeprag admin bootstrap --email ops@example.com
```

管理员 API 均为 `/api/v1/admin/*`，普通用户返回 403。先登录取 Token，再发邀请码（明文只在创建时返回一次）：

```bash
TOKEN=$(curl -s -X POST https://rag.example.com/api/v1/auth/login \
  -H 'Content-Type: application/json' -d '{"email":"ops@example.com","password":"<管理密码>"}' \
  | python -c "import sys,json;print(json.load(sys.stdin)['token'])")

curl -s -X POST https://rag.example.com/api/v1/admin/invites \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"email":"friend@example.com","expires_in_hours":24,"max_uses":1}'
```

被邀请人调用 `/api/v1/auth/register` 时在 body 增加 `"invite_code":"<返回的 code>"`。生产默认
`REGISTRATION_MODE=invite`；`closed` 可停止新注册。管理员接口还支持：

- `GET/PATCH /admin/users/{id}`：列出/启禁用/改角色；不能停用或降级最后一个活跃管理员。
  停用会立即取消该用户名下（owner 或 uploader）PENDING/RUNNING 入库任务、撤销 JWT/MCP，
  worker 也会在预检与发布事务中拒绝已停用的账号；重新启用不会自动恢复被取消的任务。
- `POST /admin/users/{id}/reset-password`：撤销旧 JWT/MCP 令牌；不带新密码时返回一次性临时密码。
- `DELETE /admin/users/{id}`：注销用户及其数据。删除其私有 KB/文档/向量/对象、上传到公共 KB
  的文档（公共 KB 保留）、上传票据、会话/消息、配额覆盖、用户级计数器、记忆写队列与可选长期
  记忆向量，最后删除用户行；`audit_logs` 与 `usage_ledger`（成本/审计证据）保留。不能删除
  自己或最后一个活跃管理员。账号先停用，中途失败后重试安全。
- `GET/PUT /admin/users/{id}/quota`：查看用量/覆盖 `updates_per_minute,daily_queries,monthly_queries,monthly_tokens,monthly_cost_micros,max_storage_bytes,max_documents,max_kbs,max_pending_jobs`；PUT 中省略保留，`null` 恢复默认，`0` 表示停用该上限。
- `POST /admin/users/{id}/quota/reset`：删除该用户的速率/日/月请求、token、费用计数器（授予新额度），
  不动全局计数与 `usage_ledger`；写 `quota.reset_counters` 审计。
- `GET /admin/usage?user_id=<可选>&limit=100`：最近 `usage_ledger` 明细（用途/模型/token/费用/是否估算）。
- `GET /admin/ops-switches`、`PUT /admin/ops-switches/model_calls`：
  `{"enabled":true,"reason":"..."}` 立即停用全部付费模型调用（`/query`、`/query/stream` 在预扣与调用前
  返回 503；worker 不再认领新入库任务），`enabled:false` 恢复；写入 `ops_switch.update` 审计。
  已开始的查询/任务不会强制中断，必要时同时停用相关账号。
- `DELETE /admin/invites/{id}`、`GET /admin/audit`、`GET /admin/observability`。

## 4. 配额与成本行为

- 本地 `APP_ENV=development` 仍使用 v1.0 的进程内查询次数限流；`production` 改用 MySQL
  `quota_counters` + `usage_ledger`。服务重启不丢计数，多请求通过事务预扣/结算。
- 查询开始按 `QUERY_RESERVE_TOKENS` / `QUERY_RESERVE_COST_MICROS` 预扣，结束按实际
  LLM（流式按供应方 usage 的合理性校验，异常时保守估算）与 Embedding/Rerank 估算结算。
  请求异常且没有采集到事件时保留预扣，避免超支；结算失败只告警，不回滚已经给出的答案。
- 费用以“微元”为单位（`1_000_000 = ¥1`）。`USAGE_PRICE_TABLE_JSON` 的精确模型名或 `*` 兜底价生效；模型名不在表中时费用按 0 记录，因此请配置 `*` 并定期核对供应商账单。
- 对账导出（只读）：`docker compose ... exec -T api python -m src.ops.usage_report --days 30`
  （`--format csv` 可直接给财务/供应商账单对照，`--user-id` 可过滤用户）；按天/模型/purpose 输出
  calls、tokens、cost_micros 与 estimated 比例。
- 全站预算：`GLOBAL_MONTHLY_COST_BUDGET_MICROS` 与 `GLOBAL_DAILY_COST_BUDGET_MICROS`（0=不启用）
  同时生效；预扣与实际结算都计入日/月全局计数器，超限在调用模型前返回 429
  `global_daily_budget`/`global_budget`。observability 在日或月费用达到预算 80% 时告警。
- 并发：`MODEL_MAX_CONCURRENT_QUERIES`（0=不启用；生产模板示例 5）是查询级全局闸门。每个查询持有一条
  MySQL 租约（默认 `QUERY_DEADLINE_SECONDS + 60` 秒到期），超限返回 429 `model_concurrency`；
  结算/失败/超时都会释放。worker 的入库 Embedding 不占该查询闸门但费用照常入账。
- 紧急停用：管理员把 `ops_switches.model_calls` 置 1 即停用新查询与新 worker 认领（无需重启），
  恢复时置 0 并写明 reason；`GET /admin/ops-switches` 可查看当前状态与审计。
- 入库 worker 的 Embedding 用量记入知识库 owner 的账本；它不占用查询预扣，但会消耗用户月度
  token/费用预算，影响后续问答。
- 用户存储/文档/待处理任务配额在 `production` 生效，presign 与 confirm 都检查；confirm 用
  每用户 MySQL 命名锁串行化检查与建档，避免并发确认穿透文档/存储上限。知识库数在创建时检查。
- 全局磁盘水位到达 `LOCAL_DISK_HIGH_WATERMARK_PERCENT`（默认 90%）时新上传预签/确认返回 507；
  已入库数据仍可读。

## 5. 备份、恢复与升级

`scripts/ops/backup.sh` 会短暂停止 `caddy api worker`，保证三份数据处于同一静止点：
MySQL 逻辑备份、Qdrant 原生快照、对象卷 tar。它不会自动恢复服务以外的任何东西；执行机需有
Docker Compose v2、`sha256sum`、`tar`。Linux 宿主机是目标环境；在 Windows 上用 Git-Bash/MSYS
执行时脚本会自动处理 `cygpath`/路径转换。新装且尚未入库时 Qdrant 没有 `chunks` 集合，备份里
用一个小标记表示“空集合”，恢复空集合备份时会清掉备份之后新建的集合。

```bash
# 每日备份；BACKUP_DIR 按需改到独立磁盘
BACKUP_DIR=/var/backups/deeprag bash scripts/ops/backup.sh

# 生产建议：GPG 公钥已导入后加密，再通过自写 wrapper 复制到远端（wrapper 接收归档路径为 $1）
BACKUP_DIR=/var/backups/deeprag \
BACKUP_ENCRYPTION_RECIPIENT=ops@example.com \
BACKUP_OFFSITE_CMD=/usr/local/sbin/deeprag-offsite \
BACKUP_REQUIRE_OFFSITE=1 \
bash scripts/ops/backup.sh
```

成功后写入 `$BACKUP_DIR/last_success.json`；任何一步失败会写入 `$BACKUP_DIR/last_failure.json`
（`failed_at`/`exit_code`），下一次成功备份会清除它。保留天数由 `BACKUP_RETENTION_DAYS` 控制。
备份不含 `.env.production`/证书私钥（将密钥放入独立密码管理器）；Redis 是可选缓存，不备份，
恢复时清空即可。Caddy 的 `caddy_data` 证书卷可按需由 ACME 自动重签。

恢复**会覆盖当前数据**，只在确认要回滚时使用：

```bash
RESTORE_CONFIRM=YES bash scripts/ops/restore.sh /var/backups/deeprag/<timestamp>.tar.gz[.gpg]
```

脚本先校验 `SHA256SUMS`，依次恢复 MySQL（含 DROP/CREATE 表的 dump）、Qdrant 快照上传、
对象卷、清 Redis，再启动服务并等待 `/health/ready`。恢复到一个全新服务器前要先准备同样的
`.env.production`、镜像与 Compose 项目名；恢复后必须跑“登录 → 知识库列表 → 引用/原文 →
worker 入库新文档”验收并记录 RPO/RTO 实测值。ready 探针在 API 容器内向
`http://127.0.0.1:8000/health/ready` 发起，不依赖宿主机 DNS/证书。恢复中途失败时脚本以非零
码退出并提示：服务可能保持停止、数据可能只恢复了一半；修好原因后重跑同一条恢复命令，成功前
不要放流量。当前 RPO≤24h / RTO≤2h 是建议目标；本机 staging 小数据量演练到 ready 为
22–28 秒（[验收记录](V1_1_ACCEPTANCE.md) §2.1），不能当作生产容量承诺。

升级：

```bash
# 1) 先做一致性备份并确认 last_success.json 与异机副本
BACKUP_DIR=/var/backups/deeprag bash scripts/ops/backup.sh
# 2) 拉取新镜像版本并改 .env.production 的 image tag/digest
docker compose --env-file .env.production -f docker-compose.prod.yml pull api worker web
docker compose --env-file .env.production -f docker-compose.prod.yml up -d
# 3) 查看 API ready/迁移日志并跑关键链路
curl -fsS https://rag.example.com/health/ready
```

迁移只前滚不自动回滚；如新版本失败，先保留日志/数据，优先回滚镜像后前滚修复 schema，必要时
用备份恢复整库（会丢失备份时间点后的数据）。升级窗口与回滚决定由运维负责人记录。

### 5.1 误删文件 / 单库 / 整机三类恢复场景

归档解包后含 `mysql.sql`、`qdrant.snapshot`、`objects.tar.gz`、`SHA256SUMS`。先解包并校验：

```bash
mkdir -p /tmp/deeprag-restore && tar -C /tmp/deeprag-restore -xzf /var/backups/deeprag/<ts>.tar.gz
cd /tmp/deeprag-restore/<ts> && sha256sum -c SHA256SUMS
```

**A. 整机恢复（已验证）**：换新主机或三份数据都不可信时用整机脚本。新主机先准备同样的
`.env.production`、镜像与 Compose 项目名（Caddy 证书由 ACME 重签），只启动数据服务，然后执行恢复：

```bash
docker compose --env-file .env.production -f docker-compose.prod.yml up -d mysql redis qdrant
RESTORE_CONFIRM=YES bash scripts/ops/restore.sh /var/backups/deeprag/<ts>.tar.gz
```

脚本会停写、恢复三份数据、清 Redis、启动全部服务并等 `/health/ready`；随后按“登录 → KB 列表 →
预览/原文 → 查询引用 → worker 继续入库”验收。本机 staging 已完成 `restore.sh` 整机演练（§2.1）。

**B. 单库恢复（仅 MySQL 元数据损坏，且可确认 Qdrant/对象卷未变化）**：若备份时间点之后有新上传，
三份数据已不一致，应改用整机恢复。仅恢复 MySQL 时：

```bash
docker compose --env-file .env.production -f docker-compose.prod.yml stop caddy api worker
docker compose --env-file .env.production -f docker-compose.prod.yml exec -T mysql \
  sh -lc 'exec mysql -uroot -p"$MYSQL_ROOT_PASSWORD" "$MYSQL_DATABASE"' < /tmp/deeprag-restore/<ts>/mysql.sql
docker compose --env-file .env.production -f docker-compose.prod.yml exec -T redis \
  sh -lc 'redis-cli --no-auth-warning -a "$REDIS_PASSWORD" FLUSHALL'
docker compose --env-file .env.production -f docker-compose.prod.yml up -d api worker web caddy
```

等 ready 后抽查文档/引用；`mysql.sql` 含 `DROP/CREATE TABLE`，会丢失备份点后的 MySQL 变更，不能
与更新的 Qdrant/对象混用。此场景**未单独演练**。

**C. 误删单个对象/向量文件（MySQL 仍完好）**：

- 先用 `/api/v1/documents/{id}` 确认状态，检查对象卷 `/data/objects` 对应 key、Qdrant 对应 version
  的 points 是否存在。
- 单文档坏：让 owner 在 API 删除该文档后重新上传（软删会清理 points/objects/chunks，worker 重建）。
  若元数据坏到无法删除，退回整机恢复。
- 仅对象卷个别 key 缺失：停 `api`/`worker`，从解包目录只解出缺失文件到 `/data/objects`；注意
  `tar -C /data -xzf objects.tar.gz` 会把整个对象卷恢复到备份时间点，备份点后新增的对象需由用户
  重传。清 Redis、启服务、抽查预览/引用。
- 仅 Qdrant 损坏或集合被误删：停 `api`/`worker`，在 API 容器内执行
  `python -m src.ops.qdrant_backup restore < /tmp/deeprag-restore/<ts>/qdrant.snapshot`，清 Redis、
  启服务；备份点之后的文档需要重新入库。
- 任一部分恢复无法确认三份数据一致时，使用 A 的整机恢复。场景 C 与 B 为操作步骤，未单独演练。

## 6. 监控与告警

管理员可读 `GET /api/v1/admin/observability`（需管理员 JWT），返回队列状态、最老任务年龄、
最近一小时失败数、过期租约、全局月费用、磁盘/备份状态与 `alerts` 列表。普通用户无权访问。

周期检查可在 API 镜像内运行（不发布额外端口；备份目录以只读方式带入）：

```bash
docker compose --env-file .env.production -f docker-compose.prod.yml \
  run --rm --no-deps -T --user 0:0 -v /var/backups/deeprag:/backups:ro \
  api python -m src.ops.alert_check
```

`alert_check` 用 `--user 0:0` 只读挂载宿主机 `700` 的备份目录（不写数据）；API/worker 服务本身
以非 root uid `10001` 运行。

退出码：`0` 正常、`1` 有告警（打印文本；若 `OPS_ALERT_WEBHOOK_URL` 非空会 POST 通用 JSON）、
`2` 告警已产生但 webhook 投递失败。Webhook payload 含 `text`、`alerts`、`metrics`，可按所用
通知服务做一层转发。建议 cron 每 5 分钟执行，备份每天执行。告警项包括：队列最老任务年龄、
最近一小时失败任务、过期运行租约、磁盘水位、全站月/日费用达到 80%、备份缺失/过期/
最近一次备份失败未被后续成功覆盖、worker 心跳缺失或超过 `OPS_ALERT_WORKER_MAX_AGE_SECONDS`。
worker 每轮轮询会把当前 unix 秒写入 `quota_counters` 的 `ops:worker:heartbeat` 行，
这也是 worker 存活的判据；该行缺失时告警同样触发。

日志由 Docker `json-file` 限制为每服务 10MB × 5 个；请同时将日志转发到宿主机/集中系统。
`request_id`、`user_id` 与状态会出现在日志中，但不要打开 provider 原始请求正文日志。
生产 Compose 还为每个容器设置了 `mem_limit` / `cpus` / `pids_limit` 默认值（MySQL 1g、
Redis 256m、Qdrant 1g、API 1g、worker 2g、Web 128m、Caddy 128m；worker 的 2g 用于容下
PDF 隔离解析子进程 `PDF_PARSE_MEMORY_MB=1024` 与父进程）。可按主机容量用 `API_MEMORY_LIMIT`、
`WORKER_MEMORY_LIMIT` 等变量覆盖。API/worker 以 uid `10001` 非 root 运行（`objects-init` 一次性
服务负责把命名卷 `/data/objects` chown 给该 uid；升级/恢复由 `restore.sh` 重新确保属主）；MySQL/
Redis/Qdrant/Web/Caddy 仍以各自镜像默认用户运行。

## 7. 运维处置速查

| 现象 | 先做什么 | 止损/恢复 |
|---|---|---|
| `/health/ready` 503 | 读 API/MySQL/Qdrant/对象卷日志 | 依赖恢复后会自动 ready；确认磁盘/凭据/容器状态，不盲目重启循环 |
| 入库队列积压 | 看 `/admin/observability` 最老年龄与失败数 | worker 崩溃就重启；坏 PDF 看任务 error；临时提高 worker 并发前先核对资源 |
| 全局费用到 80% | 看账本与供应商用量 | 调低用户额度或暂停非必要用户；不删除用量证据；费用硬顶会阻止新查询 |
| 供应商故障/成本失控需立刻止损 | `PUT /admin/ops-switches/model_calls` 置 `enabled:true` 并写原因 | 新查询 503、worker 不再认领新任务；已开始的请求/任务不会中断，必要时同时停用账号；恢复时置 false |
| 存储水位告警 | 释放旧上传/备份，确认 no orphan | 90% 后新上传被拒；已入库仍可读；不要把阈值设为 0 |
| 用户疑似滥用 | 管理员停用该账号（立即撤销 JWT/MCP） | 保留审计日志；必要时取消/清理其待处理任务；按事件流程通报 |
| 用户要求注销/需彻底删除数据 | 先备份，再由另一名管理员 `DELETE /admin/users/{id}` | 任务随停用取消；私有 KB/上传文档/向量/对象/会话/配额覆盖/记忆被删除；审计与用量账本保留；不能删自己或最后活跃管理员 |
| 备份失败/过期 | 看 backup 输出与 `last_success.json` | 修复后立即补备份；RPO 已不满足；不要在没有备份时升级 |

## 8. 当前边界

- 单节点、单默认租户、个人私有知识库；无团队共享、无 HA/多副本。
- 本版本管理员 UI 尚未实现，管理操作通过 `/admin/*` API 与 `deeprag admin bootstrap`；自助注册/邮箱找回/内容审核仍是 M2。
- 未知模型价格不会自动推断；备份脚本、告警与生产 Compose 需要真实 Linux 服务器/域名做最终验收。未经实测的数字（RPO/RTO、真实公网吞吐）不得写进发布说明当作已达成指标。
