# DeepRAG v1.0 第二轮修复交接（验收未通过）

> 日期：2026-12-23
> 验收基线：`main` @ `338f5e8be12232ed5d4036664c6e3093be9798c6`
> 上一份实施说明：[V1_HANDOFF.md](V1_HANDOFF.md)（未跟踪文件，保留）
> 当前结论：**验收 FAIL，不能发布 1.0**。本轮不是加功能，而是让“已声称完成”的修复在真实 MySQL、真实 aiomysql 和真实 Docker/Linux 构建上成立。

## 0. 先看这一段

接手者不要再从零写一套新方案。已有 12 个修复 commit、333 个离线单测、8 个前端测试，其中 **WP-01 公共库只读、WP-04 MCP 吊销已通过**，其余关键工作包存在不同程度的未闭环。

**最重要的事实：离线单测用脚本化 FakeMySQL 掩盖了真实 SQL 错误。** 本轮在真实 MySQL 8.0.46 上验证时：

1. `deeprag init-db`/集成 fixture 在新库上因迁移锁 SQL 报 `TypeError: not enough arguments for format string`，根本进不了迁移后的流程。
2. worker 的 `claim_next()` 也有同类错误：SQL 有 `%s` 占位符但没传参数，真实 worker **永远认领不到任务**。
3. 绕过认领直接模拟两个租约所有者发布，真实 MySQL 复现了 **成功版本被迟到 owner 删除 chunks、active_version 仍指向该版本、job 仍为 SUCCESS** 的数据丢失问题。
4. 真实 `docker build` 失败：`requirements-lock.txt` 写着 Windows 绝对路径且含 Windows-only 包。
5. 作为 CI 关键证据的 integration smoke 使用非法 PDF，解析一定抛 `FileDataError`；而且 fixture 的 embedding 桩签名也不匹配。

因此：**不要改测试期望来迁就当前实现；不要用更多 FakeMySQL 证明 SQL 正确；不要声称 CI 会保证通过而未真正运行等价命令。**

## 1. 范围与约束（沿用上一轮决定）

- 1.0 目标仍是：**单实例、自托管、单默认租户、PDF、用户级私有知识库隔离**。
- 公共库 `owner_id IS NULL` 仍只读；不新增 RBAC/管理员体系。不要回退已通过的 WP-01。
- 长期记忆、语义缓存、双 reranker 默认值不动；不改 CRAG prompt、检索权重、生成参数。
- 仍只支持 PDF。不扩 DOCX/OCR、多租户、SSO、LongBench、长期记忆 A/B。
- 已通过且应保留的：
  - **WP-01**：`ensure_kb_writable` 拒绝公共库写入；改名/删库/presign/删文档/retry 使用写权限；列表有 `can_write`；公共库上传区引导建私有库。
  - **WP-04**：MCP 工具每次调用实时查用户及 `mcp_token_hash`，轮换/清空/过期后旧进程下一次调用失败。只保证 `typ=mcp` 的接入令牌即时吊销；普通登录 JWT 仅 exp，符合当前口径。
- 新代码遵守仓库约定：配置入 `src/core/config.py` 的 Settings；数据访问在 `src/storage/repositories.py`；不打印/提交 `.env` 的真实密钥；不 push/tag/release，除非用户另行要求。
- Golden 对照 RG-1 仍需真实凭据、费用和用户批准；本任务不伪造该结果。

## 2. 本轮已实际运行的验收结果

环境：Windows、Python 3.11.5、Node 22.16.0、Docker Desktop/server 29.9.3。使用隔离临时容器（MySQL 8.0.46、Qdrant v1.15.5、Redis 7，非默认端口和临时数据），验收后已清理；未修改业务源码。

| 检查 | 实际结果 |
|---|---|
| `python -m pytest tests -q` | 333 passed, 1 skipped（skip 是未设 `DEEPRAG_IT=1` 的集成 smoke） |
| `ruff check src apps tests` | 通过 |
| `cd web && npm run test` | 8 passed（2 个文件） |
| `cd web && npm run build` | 通过；Chat chunk ~807 kB >500 kB 警告仍在 |
| `cd web && npm run lint` | 0 errors，1 个既有 warning |
| `docker compose -f docker-compose.full.yml config --quiet` | 配置可解析 |
| `docker build -t deeprag-accept-api:review .` | **失败**，见 FIX-01 |
| 真实 MySQL/Qdrant 上 `pytest tests/integration`（`DEEPRAG_IT=1`） | **fixture 阶段 ERROR**，见 FIX-02；未执行到 smoke 主体 |
| 真实 MySQL 上调用 `IndexingJobRepository.claim_next()` | **TypeError**，见 FIX-03 |
| 真实 MySQL 上模拟第二 owner 发布 | **复现成功版本数据被删除**，见 FIX-03 |

一个重要的验证质量事实：上述真实失败都不是“环境没起好”。MySQL 已能执行 `SELECT 1`，Qdrant 返回 200；问题发生在项目自己的 SQL/锁文件/测试 fixture 中。

## 3. 修复包总览

| 修复包 | 对应原 WP | 优先级 | 说明 |
|---|---|---|---|
| FIX-01 | WP-08/09 | P0 | 修复锁文件与 Linux Docker 构建 |
| FIX-02 | WP-08/09 | P0 | 迁移 SQL 参数、同连接持锁、真实新库/旧库升级 |
| FIX-03 | WP-03 | P0 | worker claim 可运行、发布 fencing 不删成功数据、租约/重试 |
| FIX-04 | WP-02 | P0 | 上传确认原子化；确认后内容不可变/入库前重验 |
| FIX-05 | WP-07 | P1 | 缓存跨进程失效、generation 写入竞态、就绪接线 |
| FIX-06 | WP-06 | P1 | 流式真实 deadline；登录/注册限流内存有界 |
| FIX-07 | WP-05 | P1 | 重试不重复历史、恢复原模式、历史加载竞态、停止语义 |
| FIX-08 | WP-09/10 | P1/发布门 | 让 integration smoke 真有用；修文档矛盾与验证口径 |

建议顺序：**FIX-01 → FIX-02 → FIX-03 → FIX-04 → 真实集成测试 → FIX-05/06/07 → FIX-08**。FIX-02 不修，真实集成测试和完整启动都会被更早拦住，无法验证后续。

---

## 4. P0 修复包

### FIX-01：锁文件与 Docker 构建

**证据**

- `requirements-lock.txt:16`：`deeprag @ file:///E:/DeepRAG`。`Dockerfile:20-21` 在 Linux 容器执行 `pip install -r requirements-lock.txt`，报：
  ```text
  Processing /E:/DeepRAG (from -r requirements-lock.txt (line 16))
  OSError: [Errno 2] No such file or directory: '/E:/DeepRAG'
  ```
- `requirements-lock.txt:86` 还有无 marker 的 `pywin32==312`，Linux 不能安装；锁文件由本机环境和 editable 安装直接 `pip freeze`，带入了本机路径/平台包。
- `Dockerfile:4` 基础镜像仍写 `python:3.12-slim`（浮动标签）。原交接要求的“可复现”至少要从能构建开始。

**必须达到**

- 重新生成跨平台可用的锁文件：**不要把 deeprag 项目自身放进依赖锁**，项目本体继续由 `pip install --no-deps .` 安装；不要把某个机器绝对路径写入仓库。
- 平台专属依赖必须带 environment marker（例如仅 Windows），或者采用真正跨平台的锁方案。CI 的 Linux/Windows 安装路径都要能解析同一套锁文件。
- Docker 镜像采用锁定来源、确认 Linux 构建成功。不要把 macOS/Windows 的 editable 元数据带入镜像依赖。
- CI 的 unit jobs 目前仍手工安装一小组未钉版依赖；至少确保 integration/docker job 用的锁定安装真实可用，尽量让各 job 与锁保持一致。

**验收**

- 在仓库根目录 `docker build -t deeprag-api:review .` **实际成功**；`docker build -t deeprag-web:review ./web` 成功（web 若已单独验证可注明）。
- 锁文件无 `file:///E:/...`、无本机 `D:\...` 路径、无裸的 Windows-only 包。
- 用锁定文件在干净的 Linux Python 3.12 环境安装成功；CI 的 integration-smoke job 不再在安装阶段失败。

### FIX-02：迁移在真实 aiomysql 上可运行，并且锁/升级正确

**证据**

- `src/storage/migrations.py:91`：`SELECT GET_LOCK(%s, 0)` 调 `mysql.fetchrow(query)`，没有传 SQL 参数。`MySQLStore.fetchrow()` 总是 `cursor.execute(query, args)`，空 tuple 也会触发 `%` 格式化，真实 MySQL 上得到：
  ```text
  TypeError: not enough arguments for format string
  ```
- 同一个 `apply_pending_migrations()` 中 `GET_LOCK`（fetchrow）、DDL/INSERT（execute）、`RELEASE_LOCK`（execute）经由连接池可能各用不同连接；MySQL 命名锁是会话级的，必须在同一连接上获取、迁移、释放。
- 锁拿不到（91-94）仅返回空列表；其它副本/worker 带着未升级 schema 继续运行且不重试，滚动升级会留下旧结构运行。
- `mysql_schema.sql` 已包含新表/新列，迁移仍必须把版本记入 `schema_migrations`，否则每个实例重复对待已存在结构。全新库和存量 0.4.0 库都要验收。
- 旧库升级时，迁移前崩溃遗留的 `indexing_jobs.status='RUNNING'` 且 `lease_expires_at IS NULL` 不会被 `repositories.py:352` 的认领条件扫描，任务会永久卡住。迁移需把它重置为 PENDING（或认领把 NULL 租约视为过期，二者至少一个并解释幂等性）。

**必须达到**

- 修正 SQL 参数（真实绑定），更重要的是重写 `apply_pending_migrations`：**从池中取一条专用连接**，在该连接上 `GET_LOCK(name, timeout)`，等待而非“拿不到就跳过”；拿锁后**重新读取**已应用版本；在同一连接上执行所有 DDL/记录；最后在同一连接 `RELEASE_LOCK`，并在 `finally` 释放连接。锁超时应让启动/初始化失败并留下清楚日志，而不是继续带旧 schema 服务。
- `GET_LOCK` 返回 NULL/0 与 1 分别处理；不要让 `RELEASE_LOCK` 失败掩盖原始迁移异常，也不要把会话锁留在池连接上。
- DDL 在 MySQL 隐式提交，不能假定整套 DDL 可 rollback。每个迁移必须幂等；只有成功后才 INSERT `schema_migrations`；部分完成可安全重跑。所有实际执行迁移的初始化入口（当前包括 `deeprag init-db`、API lifespan）应共享同一安全实现，不并发各自改表；若 worker 启动也执行迁移，必须接入同一实现并明确部署启动顺序。
- 新库、存量旧库、重复执行三种情况都真实跑通。旧库用例应构造旧结构（没有 upload_tickets/租约列/ metadata）再升级。

**验收测试（必须用真实 MySQL，不能用 FakeMySQL）**

- 空库 `init_db` 成功：`schema_migrations` 有 001/002/003；能继续 worker/检索流程。
- 旧结构库升级成功且数据不丢；重复 init 幂等。
- 两个独立 MySQL 连接/任务并发调用迁移：一个持锁，另一个等待；最终所有迁移都成功且各版本仅记录一次；任意异常后锁被释放、连接可继续使用。
- 升级前遗留的 RUNNING + NULL lease 任务能自动回收为可认领状态。

### FIX-03：worker claim、发布 fencing、租约与重试

**证据 1：真实认领直接抛错**

`src/storage/repositories.py:345-353` 的 `claim_next()` 生成带 `%s` 的更新 SQL（worker_id、租约秒数），但调用 `self._m.execute(sql)` 没传参数。真实 aiomysql 抛 `TypeError: not enough arguments for format string`，调用在 `runner.py:203` 被循环捕获后不断重试/休眠，**任务永远停在 PENDING**。仅把参数补上还不够，下面的并发/发布问题必须一起修。

**证据 2：真实 MySQL 复现数据丢失（已执行）**

在真实 MySQL 造一个文档/版本/job（workerA，RUNNING，有租约）和一个 chunk，直接调用 `_publish_success`：

```text
A（第一所有者）发布返回：           [1, 1, 1]
把 job 改为 workerB RUNNING 再发布：[0, 0, 1]
runner 当前分支进入             _cancel_job
结果 job.status=SUCCESS，active_version 仍指向该版本，chunks 被删除为 0
```

根因：

- `src/storage/mysql.py:67-83` 未启用 FOUND_ROWS，`cursor.rowcount` 是“实际变化行数”。第二次把 version 设 INDEXED、把 active 指向版本值都没变化，自然返回 0；job 因 worker 改了导致 1。
- `apps/worker/runner.py:152-163` 把 `[0,0,1]` 落入最后一条“发布冲突→取消并清数据”分支，没有先证明自己仍持有 job 租约、更没有证明文档已删除。
- `_cancel_job`（66-74）先 `mark_failed`（可能 0 行）然后**无条件**删 Qdrant 和 MySQL chunks；即使 job 已 SUCCESS 也会删。
- `_publish_success` 的第一条 version UPDATE 没有租约 guard；只有最后 job UPDATE 带 `worker_id`。任何一次接管/重试交错都可能两个都写了前置数据。

**必须达到**

- **认领必须真互斥且返回被认领的精确 job**。推荐事务内 `SELECT ... FOR UPDATE SKIP LOCKED LIMIT 1` 取 id，再以同连接更新并返回该 id；或使用等价且已由真实并发测试证明正确的语句。不能只靠一致性读子查询再按 `worker_id ORDER BY updated_at` 猜最新行（当前 `356-358` 的返回也有歧义）。
- **发布前先做 fenced 所有权认领/校验**：在同一事务中，以 `id + worker_id + status='RUNNING' + lease_expires_at > NOW()` 条件更新 job 取得发布权（或 SELECT ... FOR UPDATE 后再判定），0 行立刻 rollback 并返回 `LEASE_LOST`，绝不能进入清理/删除。不要用“某条 UPDATE rowcount=0”推断租约丢失或文档删除，因为无变化更新也会是 0。
- 发布事务内部要正确处理“已是 INDEXED/已指向当前版本”的幂等场景：有有效租约的当前所有者应能收敛为 SUCCESS；过期所有者必须 LEASE_LOST 且不改任何数据。仅当**确认文档被删除且自己仍持有有效租约**时才取消并清理。
- `_cancel_job` 必须先原子取得取消/失败的所有权（例如成功把 RUNNING 且本 worker 的 job 置为 CANCELLED/FAILED；当前 schema 可沿用状态），只有真正修改了任务状态才可删 Qdrant/OSS/chunks。若状态已是 SUCCESS 或已被别人接管，禁止删除。
- 心跳续租失败（0 行）或连续异常必须尽快让主处理任务感知并中止（共享 lease_lost 标志/取消 event）；写 chunk 的循环/批次期间也要做 fencing 检查，不能只在三个大阶段之间查一次。减少长阻塞写入时租约过期后旧 worker 仍能覆盖/清理的机会。
- 重试记账同理：`schedule_retry`、终态 `FAILED`、版本状态 UPDATE 必须由“本 worker 仍拥有 job”的守卫决定；guard 命中 0 行时不能把 version 改成 PENDING/FAILED（当前 `runner.py:170-183` 无条件改 version，会干扰新 owner）。
- `_db()` 首次连接失败不能留下半初始化 `self._mysql`（当前先赋值后 connect，connect 抛错后 pool=None 永不重连）。
- Qdrant 写入/清理的 `to_thread` 保持异步不阻塞；所有连接 finally 关闭；重试仍保持确定性 chunk/parent ID、只清本 version 数据、失败不切旧活跃指针。

**验收测试（真实 MySQL，至少两项需并发）**

1. 创建 PENDING 任务后真实 `IngestionWorker.claim_next()` 返回 job 且 DB 中 attempts=1、owner/租约正确；30 个并发调用争 1 个任务只有一个成功；连续任务不会返回错 job。
2. 双 owner 交错：A 租约过期被 B 接管，B 先发布成功，A 随后尝试发布得到 LEASE_LOST，最终 chunks/Qdrant/active_version/job 都保持 B 的成功状态。反向（A 先提交、B 后到）同样不删数据。至少要包含已复现的 `[1,1,1] → [0,0,1]` 路径。
3. 心跳续租返回 0 后主处理中途停止；旧 owner 的终态/重试更新不影响新 owner 的版本。
4. 文档确实删除时，只有当前 owner 执行取消并清理，迟到旧 owner 不写入/不复活；旧活跃版本在替换失败时仍可检索。
5. `_db()` 首次连接失败后下一轮能重连成功；有上限重试最终 FAILED，手动 retry 成功。
6. 全新库和升级旧库各走一遍 claim→process→发布。

现有 `tests/unit/test_wp03_worker.py` 的脚本化 FakeMySQL 只能保留作局部单测，**不能作为这些验收的唯一证据**；新增测试要直连测试 MySQL（可用独立随机库/collection）。

### FIX-04：确认上传必须原子，确认后的对象不可换

**证据 1：票据先 CONFIRMED，文档/版本/任务后建，且全为 autocommit**

- `apps/api/documents.py:164-178`：校验对象后生成 IDs，`tickets.claim()` 独立提交 `PENDING→CONFIRMED`，然后才分别 `DocumentRepository.create`、`DocumentVersionRepository.create`、`IndexingJobRepository.create`。
- `src/storage/repositories.py:537-543` 的 claim 是单条 autocommit UPDATE；`src/storage/mysql.py:46-51` 每次 execute 可能用不同连接/自动提交。
- 在 claim 后、三行 INSERT 前崩溃：票据永久 CONFIRMED，但 document/version/job 不存在；重放走到 `_idempotent_confirm_response`（210-214），`get_detail` 无记录却返回 PENDING，测试还把“无文档的回放返回 PENDING”当成功固定下来。
- 若第二条 INSERT 失败，异常分支 `tickets.mark_failed`（176-177）把票据置 FAILED，但第一条 document 或 version 已提交不会回滚；`collect_expired`（`repositories.py:550-557`）只处理 PENDING，FAILED 票据的孤儿原文不会清理。
- 并发另一确认可能在赢家提交三行前读到 CONFIRMED，立即返回尚未落库的 IDs。

**证据 2：确认后原对象仍可覆盖，worker 不重验**

- `src/storage/oss.py:29-32` 的 presigned PUT URL 在有效期内可重复 PUT；`apps/api/uploads_local.py` 的本地签名 URL 同理。`/documents/confirm` 在 `documents.py:154-162` 只校验确认瞬间；确认后 worker 从同一个 `raw/{upload_id}/...` key 取文件（`apps/worker/ingestion_core.py:146` 等），不再核校验和/大小/魔数。
- 因此：presign→PUT 合法 PDF→confirm 通过→在 URL 过期前用同一 URL 覆盖成非 PDF/超大内容→worker 解析被替换的对象。可绕过 WP-02 验证与 WP-06 上传上限。`OssStore.get()` 整包读取还会放大内存风险。

**必须达到**

- `ticket claim + documents + document_versions + indexing_jobs` 必须在**同一数据库事务**内完成：要么票据 CONFIRMED 且三行都存在，要么全部回滚且票据仍 PENDING/可重试。用真实 MySQL 验证并发确认只产生一条文档/版本/任务，两个请求获得同一组 ID/状态。
- 不能再出现“CONFIRMED 但无 document/version/job”的可观察状态；幂等回放只返回已提交的完整记录，不把缺失记录当 PENDING 成功。若保留 FAILED 状态，必须能清理其对象且不能破坏重试/幂等。
- 校验通过后，执行入库的字节必须不可被客户端再改：例如把已验证内容复制/移动到不在上传 URL 路径下的内部确认区（`confirmed/...` 或内容寻址 key），或使上传 URL 单次/确认后失效；如果你选择“worker 再校验”作为唯一防线，也必须能在解析前拒绝被替换内容，并提供用户可理解的失败/重试路径。最稳妥是两者都做：确认时复制到不可写命名空间，worker 解析前再校验 size/SHA-256/PDF 魔数。
- OSS 与 local 两种后端都要成立；不为校验/复制无界整包内存，沿用流式/分块能力（遵循现有 `inspect`/`put_file` 风格，按协议扩展并在 fake 中实现）。
- 保持 WP-01：确认/presign 目标 KB 必须可写；公共库或非 owner 返回 403，语义与现有测试一致。

**验收测试（真实 MySQL，加对象存储集成）**

- 在每个 INSERT 点注入/模拟失败，验证事务回滚后无孤儿 document/version/job，票据可重试或明确失败；重放不会返回假成功。
- 两个并发 confirm 同票据：只有一个凭证赢，DB 恰好一条 doc/version/job，两者返回相同结果。
- 确认后再次用原始 presigned URL PUT 另一个文件：最终被解析/索引的仍是确认时校验过的字节；若实现选择 worker 重验，则 job 必须明确失败且不改变旧活跃版本。
- local 用真实磁盘、OSS 用假/模拟对象实现相应语义；所有失败都不泄露其他用户票据/对象是否存在。

---

## 5. P1 修复包

### FIX-05：缓存正确性（跨进程失效与 generation 竞态）和就绪接线

**证据**

- `src/cache/query_cache.py:99-118` 的 `_disabled_until` 只是一个 QueryCache 实例属性。真正执行 `invalidate_scope` 的是独立 worker（`apps/worker/runner.py:153-156`）；worker 的 Redis 失效失败不会让 API 进程停用缓存，Redis 恢复后 API 仍可命中旧答案至 TTL。
- `query_cache.py:203-216` 的 `set()` 在计算完成后重新读取当前 generation，并把旧请求的结果写进新世代 key。场景：query 开始时 gen=0；上传/删除把 gen→1；旧请求随后完成，`set` 读到 gen=1并写入旧答；新查询用 gen=1 命中被污染的答案。必须把“开始计算时的 generation”带到写入，只有当前 generation 未变时才写（或采用等价 compare-and-swap）。
- `docker-compose.full.yml:69-76,116-122`：API healthcheck 调 `/health/live`（仅进程），web 只等该 healthy。因此 MySQL/Qdrant/对象存储故障时 web 仍被启动，违背“就绪依赖”的目标；API 容器的 healthcheck 也不应该把 live 当 ready。分别保留 liveness/readiness 语义，并让 web 等 ready（或其它安全方案）。
- `apps/api/monitor.py:36-45` 把计数查询全部放在一个 `try/except: pass` 中；一个统计失败会返回部分 0，HTTP 200 让新前端显示绿色“实时”。计数应能整体失败返回可识别状态/503，或每项带 error，不要静默 0。

**必须达到**

- 缓存失效失败必须是**跨进程可感知**的：可以引入数据库里的单调 epoch/pending invalidation、可验证的持久版本、或在失效未成功期间全局停用缓存；不能只设当前对象的 `_disabled_until`。Redis 是可选加速项：不可用/超时不能阻断问答。
- `set()` 不得把旧计算写入新 generation。保留 `set/get` 的 scope 隔离、用户隔离、现有 no-cache 多轮语义。
- compose 的 API healthcheck/web depends_on 使用正确的 ready 探针（liveness 另供编排使用）；不要让健康检查把服务打成重启循环（合理 start_period）。`/health` 兼容旧调用。
- Monitor 后端真实错误能被前端识别并显示失败/重试，不再返回假 0。

**验收测试**

- 用真实 Redis 或实现 INCR/GET/SET/DEL 的共享假 Redis，两个独立 `HybridCache`/两个进程：A 缓存答案→B 执行失效且模拟 Redis 失败→Redis 恢复→A 不能再读到旧结果。
- 竞态测试：query 在 gen=0 计算；失效变 gen=1；旧 query 完成尝试 set；gen=1 的查询必须 miss 并返回新结果。
- Redis 连接拒绝/命令超时不影响非流式与流式查询。
- 至少用真实 compose 或等价配置断言 API healthcheck 指向 `/health/ready`，依赖故障 ready=503、恢复=200；本地存储监控正常。

### FIX-06：流式总时限与限流器内存

**证据**

- `apps/api/query.py:302-311` 的 `async for ... in graph.astream(...)` 只有在**下一个事件到达后**才比较 `time.monotonic() - started > deadline`。图/模型调用真正挂起不产出时，循环卡在 `__anext__`，不会发 `error`，连接无限占；与 CHANGELOG 中“流式以 error 事件收尾不挂死”不符。`tests/unit/test_wp06_limits.py` 只测了“先 yield 再 sleep”，漏了永不产出。
- `apps/api/ratelimit.py` 的滑动窗口只对 query 路径调用 `limiter.gc()`（178）。`enforce_login_rate`/`enforce_register_rate` 89-112 只修剪当前 key，匿名请求用不同 email/IP 可以无限累积 `_events` 字典键，造成长期内存增长。

**必须达到**

- 流式 deadline 必须对“无事件等待”和“生成中”同时生效：用 `asyncio.timeout`/`wait_for(anext(...), remaining)`/独立 watchdog 对 `astream` 的迭代做真正超时，在超时或客户端断开时关闭生成器并 finalize 资源；对已经开始发送 SSE 的响应，产出明确 `error` 事件后结束，不挂起；不要吞掉取消。
- 登录/注册与查询限流器都需要周期性全局清理或容量有界策略；不要只清当前 key。保持单实例语义说明，不新增跨实例 Redis 限流作为本任务必需项。
- 不把“单个模型调用的 120s timeout”当作流式总时限；保留现有 query_deadline 配置。

**验收测试**

- fake graph 的 `astream` 永不产出（`await asyncio.Event().wait()`），测试在 deadline+合理余量内收到 error/结束，事件循环不被挂死；另测正常流不受影响。
- 模拟数千个不同 email/IP 登录请求后 limiter 内部 key 数有界/被清理；注册限流同理。

### FIX-07：前端重试历史、加载竞态与停止语义

**证据**

- `web/src/components/ChatInterface.tsx:509-520` 的“重新生成”只删除本地 assistant 气泡，然后调用发送逻辑且 `skipUserMessage`，但后端 [`apps/api/query.py` 的 `_persist`] 每次保存 **user+assistant 两条**。所以重新生成后刷新，服务端有重复 user 和多个 assistant；与 CHANGELOG “不重复用户消息”不符。历史恢复的 message 也不带 mode（`web/src/store/chatStore.ts:292-305`），此时 lastUser.mode 缺失，`handleRetry` 回退 `'kb'`，原来 quick/agent 问题会被拿 kb 重跑。
- `chatStore.ts:288-308` 的 `loadConversation` 在 await `chatApi.messages(id)` 后直接覆盖 messages/currentSession，不验证期间用户是否已发送新消息/切换请求。刷新后立即发送，迟到的历史响应能盖掉新消息；后续 token 回填到已不存在的 assistantId，界面丢答案。
- SSE 中后端在发 done **之前**就已执行 `_persist`（`apps/api/query.py:323-334`）。若服务端已持久化但客户端在 done 到达/消费前 abort，前端 479-486 标为“未保存到会话历史”，刷新后又出现完整回答；UI 与服务端下一轮上下文不一致。

**必须达到**

- “重新生成”是后端可认知的语义（例如显式 `regenerate` 参数/端点），要么替换最后一轮 assistant、要么不重复存 user，且只允许当前用户在当前会话上操作；失败/重试不产生重复历史。历史要记录原始 mode/问题范围并正确回放，至少重新生成使用原模式。
- 异步历史加载带 epoch：await 前后都校验当前会话/请求代次；用户发送、切换、新对话后，迟到历史响应完全被丢弃。
- 停止生成的 UI 文案/状态与服务端真实持久化一致。可选：停止后显式补存带 stopped 标记的部分回答；或服务端在发送完 done 前不视为正式历史，并在客户端停止时撤销/明确标记为可能已经保存的状态。不要无证据声称“未保存”。
- 保留已通过的部分：流式/新对话/登出/401 的 abort+epoch 守卫；历史 citations/source/grounded 的 metadata 恢复；SSE 分帧解析；loading 空泡判断。不要回退。

**验收测试**

- 重试后后端 SQL 中 user 消息数不增加；刷新回填的 citations/source 与原 done 一致；原 mode=agent 重试仍为 agent。
- 延迟 `chatApi.messages` promise，在等待中发送新消息；resolve 旧历史后，新消息与 assistant 仍存在，sessionId 不被覆盖。
- 在 done 发出后/持久化后立即 abort 的时序下，UI 声明与服务端历史一致；刷新后状态可核对。

### FIX-08：测试、CI、文档与验证声明

**FIX-08A：integration smoke 必须真能运行且有验收价值**

- 当前 `tests/integration/test_smoke_pipeline.py:46-47` 造的是 `%PDF-1.4 {json}` 假文件。真实 `_extract_pdf_texts()` 直接 `fitz.open` 对同样字节稳定抛 `FileDataError: Failed to open stream`。请用 PyMuPDF 在测试里生成合法单页 PDF（含文本）或放一个合法 fixture PDF，并断言解析后的文本。
- `tests/integration/conftest.py:70-80` 的 `fake_embed(texts)` 同步单参，而当前 `ingestion_core.embed_chunks` 走异步 embedder 及 settings 参数；确认替换签名/调用方式一致，否则即使 PDF 合法下一步也 TypeError。
- 当前 smoke 直接 Repository 插入 document/version/job、完全不经过注册/登录、presign、HTTP PUT、confirm 票据校验、API/worker 认领的真实组合；它只能证明“手工造行后 index 函数可用”（而且还跑不过）。请拆成有价值的分层集成：
  1. **真实 API 流程**：注册/登录 → 建私有库 → presign → 上传合法 PDF → confirm → worker claim/process → 文档 INDEXED/ready → 检索命中/必要时的问答桩 → 删除 → 迟到任务不复活。
  2. **真实 worker 并发/恢复**：独占库或随机 collection，按 FIX-03 的租约过期接管、双发布、失败重试测试。
  3. **迁移测试**：FIX-02 的新库/旧库/并发锁。
- 这些测试要真实 MySQL/Qdrant/Redis（CI services 或本地隔离容器），不调付费 LLM/embedding。当前 CI 的 integration job 可执行它们，但必须先修 FIX-01 的锁文件。没有 Docker 环境时要能明确 skip 并如实报“未运行”，不得声称 CI 已绿（当前 HEAD 也没有可确认的远程 CI 结果）。
- 测试中的 fake/mock 只能用于外部模型或隔离的组件；不得再用脚本化 FakeMySQL 的 rowcount 模拟替代需要验证的事务/锁/SQL。测试要覆盖真实 aiomysql 参数化、affected rows、并发/回滚语义。

**FIX-08B：文档与验证声明**

- `README.md:39,84,320,327` 仍描述“入库流水线进程内异步/BackgroundTasks”，实际 1.0 修复后要求独立 worker；必须统一为真实启动方式（API + worker），否则用户按 quick start 启动上传会停 PENDING。`README_EN.md:73` 仍写 Node.js 18+（Vite 8 要求更高），`:115` 安装命令仍钉 `v0.4.0`，需同步中文/英文README。
- 检查 `docs/API_REFERENCE.md` 的上传接口是否仍是旧 presign/confirm 契约；同步 `upload_id` 必填、presign `kb_id/file_size`、confirm 只需 upload_id/sha256，并说明 worker/迁移/健康端点。
- **不要在未实际运行时保留“全部通过/CI会执行即验证”的暗示**。修完后更新 `CHANGELOG.md` 的验证口径，列出真实跑过的命令/结果、仍没跑的项（例如真实 LLM golden、完整 CI 无网络环境）。本次验收已证明仅靠 333 unit + 8 front tests 不等于可交付。
- CHANGELOG 若称某测试覆盖某行为，要有对应测试；当前描述（如“8项覆盖迟到事件”）与实际测试内容不一致，需补测试或收紧文字。不要以删掉问题说明来制造“全部完成”的观感。

---

## 6. 重验顺序（下一位 AI 完成时必须实际执行）

以下每一项都要在修完后实际跑并记录结果；截图或原始摘要均可。建议每一步先写一个能复现旧问题的测试，再改实现。

1. **依赖/构建**：干净环境/容器执行 `pip install -r requirements-lock.txt`（Linux 语义）成功；根目录 `docker build -t deeprag-api:review .` 成功；`docker build -t deeprag-web:review ./web` 成功；`docker compose -f docker-compose.full.yml config --quiet` 成功。
2. **迁移**：在全新 MySQL 8.0.46 空库执行 `init-db` 成功且有 001-003；旧 schema 升级成功；并发迁移锁测试通过。不能再用 FakeMySQL 代替。
3. **worker**：真实 MySQL 上 claim 成功、并发只有一个赢家、租约接管/双发布不删成功数据、失败重试最终状态正确、旧 RUNNING 可回收。
4. **上传 API**：真实 MySQL + local/Qdrant 流程走通；confirm 原子/并发幂等；确认后覆盖对象不影响所入库内容；票据失败/过期无孤儿泄露。
5. **缓存/健康**：真实 Redis/共享 fake 的跨实例失效与代次竞态测试通过；没有事件到达的流式 deadline 能结束；限流 key 有界；就绪探针/Compose 配置正确。
6. **前端**：重试不重复历史、模式恢复、历史加载竞态、停止语义测试；`npm run test`、`npm run build`、`npm run lint` 通过。
7. **集成 smoke/CI**：合法 PDF，真实 API/worker，用真实 MySQL/Qdrant/Redis，全部实际通过；如果有任何未跑项（例如没有 Docker），明确写“未运行”。
8. **全量回归**：`python -m pytest tests -q`、`ruff check src apps tests` 全过；报告仍保留的已知非阻断 warning/未验证项。

### 当前已确认验收结论（用于防止误签收）

| 项目 | 当前 |
|---|---|
| WP-01 公共库只读 | PASS，勿回退 |
| WP-04 MCP 轮换 | PASS，勿回退 |
| WP-02 上传 | FAIL（确认非事务 + 对象可换） |
| WP-03 worker | FAIL（真实 SQL 不可用 + 发布删数据） |
| WP-05 前端会话 | FAIL（重试重复历史/加载竞态/停止语义） |
| WP-06 输入配额 | FAIL（流式超时失效、限流内存） |
| WP-07 缓存/健康 | FAIL（跨进程缓存失效与 generation 竞态、探针接错） |
| WP-08 可复现/迁移 | FAIL（Docker 构建失败、迁移锁/参数错误） |
| WP-09 测试与 CI | FAIL（integration fixture 错误且未实际跑通） |
| WP-10 文档 | FAIL（README 中英文/API_REFERENCE 仍有旧描述） |
| RG-1 golden | 未运行/待用户批准 |

## 7. 交回结果时的格式

完成修复后请给用户一份“验收结果”，不要只给总结：

1. 每个 FIX 的 commit 和改动摘要；特别说明事务边界、锁连接、worker fencing 的具体实现。
2. 实际运行命令、时间/环境（MySQL 8.0、Docker、Python/Node 版本）和结果（通过/失败/未运行）；把关键 traceback/输出摘要附上，失败如实报告。
3. 新增的真实 MySQL/Redis 测试位置和覆盖场景（尤其 FIX-02/03/04/05/06/07）。
4. Docker/集成 smoke/全量单测/前端检查分别是否实际通过；不要只说“CI 将执行”。
5. 仍未验证或需产品的决策：golden RG-1、LongBench 等，及为什么。

只有 FIX-01~04 的 P0 在真实环境通过、FIX-05~08 的验收结果明确后，才可讨论是否给 1.0 签收。
