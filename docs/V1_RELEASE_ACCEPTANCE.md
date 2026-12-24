# DeepRAG v1.0 发布验收记录

> 验收日期：2026-12-24
> 验收基线：`5e14f37`
> 范围：单实例、自托管、单默认租户、PDF、本地对象存储主路径
> 结论：**通过，可按流程发布 1.0；无新的发布阻断项。**

## 实际复验

| 检查 | 结果 |
|---|---|
| `python -m pytest tests -q` | 350 passed, 32 skipped（未设 `DEEPRAG_IT=1` 时集成测试按设计跳过） |
| `ruff check src apps tests` | 通过 |
| 真实 MySQL 8.0.46 / Qdrant 1.15.5 / Redis 7 集成测试 | 32 passed（约 142.5 秒） |
| `cd web && npm run test` | 10 passed |
| `cd web && npm run build` | 通过（既有 >500 kB chunk 警告） |
| `cd web && npm run lint` | 0 errors，1 个既有 warning |
| `docker build` API / Web 镜像 | 均成功 |
| 容器内 API 启动 | `/health/live` 与 `/health/ready` 均返回 200 |
| `docker compose -f docker-compose.full.yml config --quiet` | 通过 |

集成测试复跑时需同时设置 `MYSQL_DATABASE` 与 `MYSQL_DB`（或确保 `.env` 不覆盖前者）；`Settings` 优先读取 `MYSQL_DATABASE`。这是测试命令的环境变量注意事项，不是产品缺陷。

## 上一轮阻断项

- FIX-01 锁文件与 Docker 构建：通过。
- FIX-02 真实 MySQL 迁移、并发锁、旧库升级：通过。
- FIX-03 worker 认领、租约/发布 fencing、重试：通过。
- FIX-04 上传确认原子性、确认后内容不可变、入库前重验：通过。
- FIX-05 跨进程缓存失效、generation 防串写、就绪探针：通过。
- FIX-06 流式真实总时限、限流器内存有界：通过。
- FIX-07 重新生成语义、模式恢复、历史加载竞态、停止语义：通过，另有一项非阻断边界缺陷如下。
- FIX-08 真实 API 集成 smoke、文档与版本口径：通过。

## 已知非阻断缺陷（已在 1.0.1 修复）

`ConversationRepository.replace_last_assistant()` 依赖 `UPDATE` 的 rowcount 判断是否替换了最后一条 assistant 消息。MySQL 未启用 FOUND_ROWS，若“重新生成”得到与原回答、元数据完全相同的值，rowcount 为 0，`_persist()` 会走追加分支，刷新后出现重复 assistant 消息。

已在真实 MySQL 复现。影响仅限“重新生成结果恰好完全相同”的场景，不涉及权限、上传、任务可靠性、检索链路或数据丢失，不阻止 1.0 发布。1.0.1 已改为在同一事务内显式锁定最后一条消息 ID 并按 ID 更新，并添加相同内容重新生成的单元与真实 MySQL 回归用例。

## 仍属范围外或未实测

- Golden 对照 RG-1、LongBench 全量：未运行，需要真实模型凭据、预算与用户批准，不作为当前质量依据。
- 阿里云 OSS 真实云桶：协议同构实现已测；使用可选 OSS 后端前需单独做真实桶验收。1.0 默认本地存储路径已验证。
- `web + api + worker` 完整 Compose 起栈：未整体实跑；镜像构建、API 容器启动、Compose 解析及真实数据库/队列/检索集成链路已验证。
- 远端 GitHub Actions：本地等价命令已通过；推送后由仓库工作流实际执行。
