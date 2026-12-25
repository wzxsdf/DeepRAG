# DeepRAG v1.1 实施与验收记录（草案）

> 记录日期：2026-12-25
> 代码基线：`main`（v1.0.1 之后的对公网硬化改动；尚未打 v1.1 tag）
> 结论：**六个 P0 工作包已完成代码与本机自动化验证；M1 邀请制公网验收尚未通过，不能把本页当作正式发布验收。**

## 1. 已实现

| 工作包 | 实现 |
|---|---|
| WP-01 公网入口与配置 | 独立 `docker-compose.prod.yml` + Caddy（自动 TLS、HSTS/CSP、仅 80/443、内部网络）；`PUBLIC_BASE_URL` 驱动本地上传 URL；可信代理头按生产 profile 开启；`APP_ENV=production` 启动校验拒绝占位密钥/默认口令/开放注册/localhost/演示数据/无预算或价格表；CI 校验生产 compose；tag 触发的 GHCR 镜像发布工作流。本地 `docker-compose.full.yml` 不改。 |
| WP-02 持久配额与成本 | 迁移 `005`：`user_quota_overrides`、`quota_counters`、`usage_ledger`；生产查询按用户/全局预扣月 token/费用与请求数，结束按实际 usage 结算，失败保留预扣；流式/非流式/重试/Agent/Embedding/Rerank 接入采集；管理员可查看/覆盖额度；全站月费用硬顶与 80% 告警。 |
| WP-03 上传/解析边界 | 每用户存储/文档/待处理任务/KB 配额与磁盘水位；presign 检查，confirm 在每用户 MySQL 命名锁内复检；本地预览 `FileResponse` 流式/Range；PDF 在可杀子进程解析（墙钟超时、页数/提取字符上限、POSIX CPU/内存 rlimit）；worker 可配并发与每用户活跃任务上限。 |
| WP-04 账号/管理员/审计 | `users.role/is_active/token_version`；邀请码哈希存储、邮件绑定、过期/次数/撤销、并发单赢家；`invite_codes`、`audit_logs`；管理员 API 用户列表/启禁用/角色/重置密码/邀请/审计/配额；`deeprag admin bootstrap`；禁用/重置/改密撤销旧 JWT 与 MCP；普通用户不能访问 `/metrics` 或 `/admin/*`。 |
| WP-05 备份恢复 | `src.ops.qdrant_backup` 原生快照流；`scripts/ops/backup.sh` 停写一致点备份 MySQL/Qdrant/对象卷并生成清单/SHA256、可选 GPG 加密、异机 hook、保留清理、成功标记；`scripts/ops/restore.sh` 校验、恢复三份数据、清 Redis、启动并等 ready。 |
| WP-06 可观测性与 runbook | `src.ops.metrics` 采集队列/最老任务/失败/过期租约/月费用/磁盘/备份；`python -m src.ops.alert_check` 输出告警并可 POST webhook；管理员 `GET /api/v1/admin/observability`；Caddy/容器日志轮转、no-new-privileges；[部署与运维手册](V1_1_OPERATIONS.md)。 |

## 2. 本机实测

| 检查 | 结果 |
|---|---|
| `ruff check src apps tests` | 通过 |
| `python -m pytest tests -q` | **379 passed, 44 skipped**（集成按 `DEEPRAG_IT` 门控） |
| `DEEPRAG_IT=1 pytest tests/integration -q` | **43 passed**；真实 MySQL 8.0.46、Qdrant 1.15.5、Redis 7。包含迁移 005 升级/并发、邀请码并发兑换、JWT 撤销、配额并发预扣/重启持久、存储配额释放、每用户 worker 认领上限、完整上传入库 smoke（走真实 PDF 隔离子进程） |
| 前端 `npm run lint / test / build` | 0 errors（1 既有 warning）、10 passed、构建通过 |
| `docker compose ... config --quiet` | 本地全栈与生产模板均通过（生产模板用 `.env.production.example` 做静态解析） |
| `bash -n scripts/ops/{backup,restore}.sh` | 通过 |

新增自动化主要见：`tests/unit/test_v11_*.py`、`tests/integration/test_v11_*_real_mysql.py`。

## 3. 尚未完成、不能声称已通过的发布门禁

1. **真实公网部署**：真实域名/DNS/证书签发、外部客户端串通、端口扫描、代理真实 IP 对抗测试、Caddy+Compose 整栈启动。当前只做了配置静态校验，未在真实 Linux 服务器上起生产栈。
2. **备份恢复演练**：脚本语法检查与快照流单测通过，但未在真实生产 compose 上完成一次“删除环境→恢复→登录/检索/引用/继续入库”的 RPO/RTO 实测。当前 24h/2h 是目标，不是达成值。
3. **真实模型费用对账**：Collector/Cost 计算、并发、预扣和账本落库有自动化；尚未拿真实供应商账单/usage 做逐调用对账。流式 usage 合理性校验仍可能把无法确认的实际用量按保守估算计。Embedding 入库按文本估算、未取 API 实际 usage。
4. **镜像发布**：GHCR 工作流只在 `v*` tag 上运行；v1.1 尚未发布 tag，生产模板中的 `v1.1.0` 镜像还不存在，需先用真实版本 tag 构建或按手册提供不可变镜像。
5. **仍缺的功能**：管理员 Web UI（当前仅 API/CLI）、管理员删除用户及全量数据、用户自助公开注册/邮箱验证/找回密码、内容审核；这些不冒充 v1.1 已完成。
6. **生产运行加固待实测**：资源限制/非 root/只读根文件系统等仅做了基础 `no-new-privileges`/日志限制，未在生产容器做资源压测；容量目标 50 账号/5 并发/20GB 尚未实际压测。

## 4. 当前状态

开发工作已把本地路径保留为回归门禁；任何真实公网账号/域名与恢复演练证据补齐前，状态保持为 **M0 实施完成、M1 公网验收待执行**，不创建 v1.1 Release。
