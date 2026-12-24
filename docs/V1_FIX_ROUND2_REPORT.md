# DeepRAG v1.0 第二轮修复结果报告（交审查AI复验用）

> 修复执行：2026-12-24。基线 `main @ 338f5e8`（第一轮验收 FAIL 处）→ HEAD `5e14f37`，共 8 个 commit。
> 本报告对应交接文档 `docs/V1_FIX_HANDOFF.md`（下称"交接"）的 FIX-01~FIX-08 与 §6 重验、§7 格式要求。
> 所有结论均来自本机真实环境实测（真实 MySQL 8.0.46 + 真实 aiomysql + 真实 Redis 7 + 真实 Docker/Linux 构建），
> **没有**以"CI 将执行"替代实跑，**没有**用 FakeMySQL 证明 SQL 正确，**没有**改测试期望迁就实现。
> 未 push / 未打 tag / 未 release（交接约束）；未提交/打印 `.env` 真实密钥。

---

## 0. 给审查AI的使用说明

- §2 给出完整复现步骤（容器 + 环境变量 + 命令），每一条命令都是本轮实际执行过的，输出摘要在 §3 各节。
- §3 按 FIX 逐项给出：交接认定的 FAIL 点 → 修复方案 → 关键代码位置（文件 + 函数名）→ 实测结果。
- §6 是**诚实声明**（未验证项/已知非阻断问题），复验时请优先核对这些声明是否属实。
- §7 列出审查重点与已知可质疑点——这些是修复中语义最微妙、最值得挑战的地方。
- 复验基线：HEAD `5e14f37`；若你 clone 后发现与本文 commit 哈希不符，以 `git log --oneline -8` 实际为准。

## 1. 结论速览

| FIX | Commit | 一句话 | 复验方式与结果 |
|---|---|---|---|
| FIX-01 | `4e32f51` | 跨平台锁文件 + 钉基础镜像 digest + CI 同源安装 | 干净 Linux 容器安装 EXIT=0；api/web 镜像构建成功；compose config 过 |
| FIX-02 | `d428a6c` | 迁移在真实 aiomysql 上可运行：专用连接持锁/参数绑定/fail-fast/旧任务回收 | 真实 8.0.46 集成测试 6/6；本机实跑 `deeprag init-db`（001~004）exit=0 |
| FIX-03 | `18c7a62` | worker claim 真实可用 + 发布 fencing 不删成功数据 + 租约/重试 fenced | 真实 MySQL 集成测试 13/13（30 并发单赢家、双 owner 交错、接管、重试终态） |
| FIX-04 | `e548ee7` | confirm 原子化 + 确认后对象不可变 + worker 解析前重验 | 真实 MySQL 集成测试 9/9（原子/幂等/覆盖不可变/无孤儿） |
| FIX-05 | `b643324` | 缓存世代以 DB 为权威跨进程失效 + set 的 generation CAS | 真实 Redis 7 + 真实 MySQL 集成测试 3/3 |
| FIX-06 | `9363d14` | 流式对 `__anext__` 本身限时 + 限流器每次调用全量 GC | 单测覆盖（HungStreamGraph 等，含于 350 passed） |
| FIX-07 | `9ee6895` | 后端 regenerate 语义 + mode 入历史 + 加载 epoch 守卫 + 停止语义诚实化 | 后端单测（test_wp05 +3）+ 前端 vitest（+2，共 10）|
| FIX-08 | `5e14f37` | 就绪探针查可达性 + 首传目录防 500 + 集成 smoke 真实 API 化 + 文档诚实化 | 容器实启 live=200 ready=200；全套件 32/32；文档复核 |

**总回归**：`python -m pytest tests -q` → **350 passed, 32 skipped**；`ruff check src apps tests` → 全过；
`python -m pytest tests/integration -q`（真实 MySQL/Qdrant/Redis）→ **32 passed, 112.77s**；
web：`npm run test` 10 过 / `npm run build` 过 / `npm run lint` 过。

WP-01（公共库只读）、WP-04（MCP 吊销）两处第一轮 PASS **未回退**（`presign`/`confirm` 路径仅加参数绑定与原子化，鉴权逻辑未动）。1.0 范围未变（单实例/单默认租户/PDF-only/用户级 KB 隔离；无 RBAC、无 CRAG 改动）。

## 2. 环境与完整复现步骤

**本轮实测环境**：Windows 10.0.26300 x64（Git Bash）；Docker 29.9.3；宿主 Python 3.11.5、Node v22.16.0。
**服务容器**：`mysql:8.0.46` @127.0.0.1:13306、`qdrant/qdrant:v1.15.5` @16333、`redis:7` @16379。
**镜像基础**：`python:3.12-slim@sha256:5b5fe805…`（FIX-01 钉 digest）。

```bash
# (1) 依赖/构建（§6.1）
docker run --rm -v "$(pwd)":/w -w /w python:3.12-slim sh -c "pip install -r requirements-lock.txt"   # 干净Linux安装
docker build -t deeprag-api:review .
docker build -t deeprag-web:review ./web
docker compose -f docker-compose.full.yml config --quiet

# (2) 起真实服务（集成测试文件头有同款命令）
docker run -d --name deeprag-it-mysql -e MYSQL_ROOT_PASSWORD=root -p 13306:3306 mysql:8.0.46
docker run -d --name deeprag-it-qdrant -p 16333:6333 qdrant/qdrant:v1.15.5
docker run -d --name deeprag-it-redis -p 16379:6379 redis:7

# (3) 全部集成测试（真实 MySQL/Qdrant/Redis；DEEPRAG_IT=1 是总闸，缺了会 skip）
DEEPRAG_IT=1 MYSQL_HOST=127.0.0.1 MYSQL_PORT=13306 MYSQL_DB=deeprag_it \
MYSQL_IT_ROOT_USER=root MYSQL_IT_ROOT_PASSWORD=root \
QDRANT_HOST=http://127.0.0.1 QDRANT_PORT=16333 \
REDIS_IT_URL=redis://127.0.0.1:16379/5 \
python -m pytest tests/integration -q     # 本轮实测: 32 passed, 112.77s

# (4) 全量回归 + lint（§6.8）
python -m pytest tests -q                  # 350 passed, 32 skipped(集成测试在无DEEPRAG_IT时跳过)
ruff check src apps tests                  # All checks passed

# (5) 迁移 CLI 实跑（随机独立库之外的真实库口径）
deeprag init-db                            # 幂等；本轮对真实 MySQL 实跑 exit=0（001~004）

# (6) 容器实启（§3.8 描述的 ready 探针验证）
docker run -d --name deeprag-api-boot -p 18000:8000 \
  -e MYSQL_HOST=host.docker.internal -e MYSQL_PORT=13306 -e MYSQL_DATABASE=deeprag_it \
  -e MYSQL_USER=root -e MYSQL_PASSWORD=root \
  -e QDRANT_HOST=http://host.docker.internal -e QDRANT_PORT=16333 \
  -e REDIS_HOST=host.docker.internal -e REDIS_PORT=16379 \
  -e STORAGE_BACKEND=local -e LOCAL_STORAGE_DIR=D:/Temp/objects \
  -e JWT_SECRET=boot-secret-not-prod deeprag-api:review
curl -s http://localhost:18000/health/live ; curl -s http://localhost:18000/health/ready
```

注意：`tests/integration` 是包（有 `__init__` 语义上的夹具依赖），夹具一律走 conftest（`it_root_connect` / `it_fresh_db` / `it_downgrade_040` / `fenced_store` / `make_real_pdf`），不要从 `tests.integration.conftest` 直接 import（`tests/` 不是包，会 ModuleNotFoundError——第一轮 FAIL 原因之一）。

## 3. 逐 FIX 详情

### FIX-01 `4e32f51` 依赖与构建
- **FAIL 点（交接）**：锁文件含 `deeprag @ file:///E:/DeepRAG`（Windows 绝对路径，Linux 装不上）；`pywin32` 无平台条件；手工清单与锁漂移；基础镜像漂移。
- **修复**：`requirements-lock.txt` 去掉本地路径依赖与 `pywin32`（win32-only，且加 `sys_platform` 条件已不必要——直接移除，单测不依赖）；`Dockerfile` 基础镜像钉 digest；`.github/workflows/ci.yml` 单测/集成 job 统一 `pip install -r requirements-lock.txt`。
- **实测**：干净 Linux 容器安装 EXIT=0；两镜像构建成功（API 构建前 2 次 PyPI SSL 瞬断失败——如实记录，重试成功，非代码问题）；compose config 过。

### FIX-02 `d428a6c` 迁移真实 MySQL 可用
- **FAIL 点**：`GET_LOCK` 用字面量 SQL（aiomysql 强制参数绑定直接报错）；锁从连接池借还（锁是**会话级**的，还池即丢）；拿不到锁静默继续；002 在缺表库上带 FK 建表失败；旧库孤儿 RUNNING 任务永不回收。
- **修复**（`src/storage/migrations.py: apply_pending_migrations`）：
  - **专用连接**：`src/storage/mysql.py` 新增 `dedicated_conn()` 异步上下文管理器 + `DedicatedConn`（begin/commit/rollback）——GET_LOCK/DDL/RELEASE_LOCK 全在同一物理连接上，`finally` 里 RELEASE_LOCK；
  - `GET_LOCK(%s, %s)` 参数绑定，超时可配：`src/core/config.py: migration_lock_timeout_seconds=60`；
  - 拿锁后**重读**待应用清单（双副本竞态下不重复应用）；拿不到锁抛 `MigrationLockError` → `src/cli/db.py` 打印并以 exit 1 退出；`src/core/lifespan.py` 启动迁移同样接住并记日志；
  - 002 迁移自建 `indexing_jobs`（**无 FK**，canonical 定义在 `mysql_schema.sql`）并把 `RUNNING + lease NULL` 的孤儿重置 PENDING；
  - 新增迁移 004：`cache_epochs` 表（FIX-05 用）。
- **实测**：`tests/integration/test_migrations_real_mysql.py` **6/6**（随机独立库、真实 8.0.46）：全新库 001~004 顺序应用 / 0.4.0 旧库升级（`it_downgrade_040` 夹具还原旧 schema）/ 并发锁（一方持锁另一方 fail-fast）/ 幂等重跑 / 孤儿回收 / `deeprag init-db` 全流程。本机实跑 `deeprag init-db` exit=0。

### FIX-03 `18c7a62` worker claim / fencing / 租约与重试
- **FAIL 点**：claim 的 SQL 在真实 aiomysql 上不可用（参数绑定/rowcount 语义错）；发布成功后会删数据（接管者先发布、迟到旧 owner 收尾时把成功结果删了 `[1,1,1]→[0,0,1]`）；租约过期后处理继续跑；失败重试在失 fencing 下仍清数据。
- **修复**：
  - `src/storage/repositories.py: claim_next` — 事务内 `SELECT … FOR UPDATE SKIP LOCKED`，只认领真实可用行；aiomysql 的 `execute` 必带 args、`rowcount` 按"受影响行数"语义使用（NOW() 同秒 UPDATE rowcount=0 的坑以显式状态读校验规避）；
  - `repositories.py: _owns_job_row` — 所有权判定为显式 `SELECT FOR UPDATE`（行存在 + worker_id 匹配 + RUNNING + `lease > DB NOW()`），**时钟用 DB 的**；
  - `apps/worker/runner.py` — `_heartbeat_loop` 事务内复核所有权，失守置共享 `asyncio.Event`（`lease_lost`）；`_check_fence` 在关键点检查；Qdrant 分块写循环带 `should_abort`（`apps/worker/ingestion_core.py: index_chunks_to_qdrant`，4 个 fence 检查点）；失 fencing → `LeaseLostError`（`apps/worker/errors.py`）→ **回滚且不清理**；
  - `_publish_success` / `_finalize_failed` / 取消路径全部先过 ownership gate；`connect-before-assign`：`_db()` 连接失效时下轮重连；
  - 发布 SUCCESS 后按 scope 失效混合缓存（`get_hybrid_cache(mysql=…).invalidate_scope`）。
- **实测**：`tests/integration/test_worker_fencing_real_mysql.py` **13/13**，全部直连真实 MySQL（离线 fake 只换 embedding/Qdrant 记录器/OSS）：30 并发争 1 任务单赢家；双 owner 交错两方向（含原 `[1,1,1]→[0,0,1]` 复现路径）都不删成功数据；心跳失守中止处理；文档删除仅当前 owner 可执行、迟到旧 owner 不复活；重试上限 → FAILED、手动 retry → 重新认领 → SUCCESS；全新库与 0.4.0 升级库各走全流程。

### FIX-04 `e548ee7` confirm 原子化与确认后不可变
- **FAIL 点**：confirm 分多条非事务语句（中途失败留半截：有 ticket 无 document 等）；确认后 raw 对象可被覆盖（客户端仍握有 raw key 的写语义）；worker 不重验字节；过期判定用 Python 本地时钟。
- **修复**：
  - `apps/api/documents.py: confirm` — 先 `copy_object` 到不可变命名空间 `confirmed/{version_id}/`（客户端不可写），再 `repositories.py: confirm_atomic` **单事务**：ticket `FOR UPDATE` → 置 CONFIRMED + document/version/job 三行 INSERT（同一事务同生共死）；DB 异常包装 503；提交成功后才删 raw；重复 confirm 幂等返回同一组 ID（`_idempotent_confirm_response`）；
  - `src/storage/protocol.py` 增加 `inspect`/`copy_object` 能力；`src/storage/oss.py`、`local_store.py` 各自实现（local 为原子换名落盘）；
  - `apps/worker/runner.py: process_job` 解析前 `ensure_object_matches`（`ingestion_core.py`）：大小/SHA-256/PDF 魔数，流式 inspect，不符 → FAILED（不解析被换过的字节）；
  - **过期判定** `repositories.py: is_expired` 用 `SELECT NOW()` 的 DB 时钟——修复过程中实测发现原 `_ticket_expired` 拿 MySQL UTC `expires_at` 对 Python 本地 UTC+8 时钟比，新票据全部瞬失效（这是本轮真实 MySQL 实测抓出的时区 bug，交接未点名）。
- **实测**：`tests/integration/test_upload_confirm_real_mysql.py` **9/9**：confirm 原子（失败无半截）/ 并发幂等（同 upload_id 双请求同一组 ID）/ 确认后覆盖 raw 对象不影响所入库内容 / 票据过期·失败·大小不符无孤儿对象泄露 / DB 时钟过期。

### FIX-05 `b643324` 缓存正确性与就绪接线
- **FAIL 点**：缓存失效靠 Redis pub-sub/本地事件，跨进程不生效；generation 竞态（set 读-写世代无 CAS）；就绪探针接错依赖语义。
- **修复**：
  - `src/storage/repositories.py: CacheEpochRepository`（get_epoch/bump）；`src/cache/query_cache.py`：`current_generation` **DB 优先**，bump 走 DB 单行原子 UPDATE（`cache_epochs`，迁移 004）——跨进程、不依赖 Redis 可用性；`set()` 的 generation 用 **CAS**（Redis WATCH 或等价原子路径，防丢更新）；Redis 故障 fail-open 降级（`_is_disabled` 仅兜底路径）；
  - `apps/api/query.py` / `monitor.py` 接线：查询路径与 `/api/v1/metrics` 均走 DB 权威世代；
  - `docker-compose.full.yml`：API 健康检查改 `/health/ready`（`start_period 30s`），web `depends_on: api: service_healthy`。
- **实测**：`tests/integration/test_cache_real_redis.py` **3/3**——两个独立 QueryCache 实例模拟两进程，共享同一 Redis + 同一 DB 世代：A 进程 bump 后 B 进程读世代立变、旧条目不再命中；并发 set 不丢世代。

### FIX-06 `9363d14` 流式总时限与限流器内存
- **FAIL 点**：流式 deadline 只罩"取事件"间隙，图/模型在事件内部挂死则永不超时；限流 dict 无 GC（每次登录注册尝试常驻内存）。
- **修复**：`apps/api/query.py` — deadline 挂在 `__anext__` **本身**（`asyncio.wait_for(remaining)`，剩余预算跨迭代扣减），Timeout/Cancelled 均 `aclose` 上游生成器后以 `error` 事件收尾；`apps/api/ratelimit.py` — `gc()` 全量清扫过期 key + 最旧 key 上限，`enforce_login_rate`/`enforce_register_rate` 每次调用先 GC。
- **实测**：`tests/unit/test_wp06_limits.py` 新增 3 例（含 HungStreamGraph：事件流挂死也能按 deadline 以 error 收尾；限流 key 有界），含于总回归 350 passed。

### FIX-07 `9ee6895` regenerate / mode 历史 / 加载竞态 / 停止语义
- **FAIL 点**：前端重试重发整轮导致历史重复（旧回答还在，新回答追加）；query mode 不入历史（刷新后丢失）；历史加载竞态（旧请求后到覆盖新会话）；"停止"文案谎称已回滚。
- **修复**：
  - 后端 `apps/api/query.py`：`QueryRequest.regenerate` 校验（必须携带本人会话 `conversation_id`，`repositories.py: owns_conversation` 判owner）；`_load_history` 前 `trim_trailing_assistant`（被替换的旧回答不进上下文）；持久化走 `repositories.py: replace_last_assistant`（**派生表 LIMIT 子查询**，MySQL 可安全 UPDATE+LIMIT：先物后改，原子替换最后一条 assistant）且不重复存 user 消息；mode 写入 message metadata；
  - 前端 `web/src/store/chatStore.ts`：加载会话带 epoch 守卫（旧请求后到不覆盖）；`ChatInterface.tsx` 最后一条是本人 assistant 才显示重试；`lib/i18n.ts` 停止语义诚实化；`api/chat.ts` regenerate 参数。
- **实测**：后端 `tests/unit/test_wp05_history_metadata.py` +3（persist 语义/替换/trim）；前端 `web/src/store/chatStore.test.ts` +2（共 10 过）。

### FIX-08 `5e14f37` 测试、CI、文档与验证声明
- **内容**：
  - `apps/api/main.py: _check_qdrant` — 就绪探针改查 `get_collections`（**服务可达**）而非 `get_collection`（**collection 存在**）：collection 由首次入库懒创建，全新部署在此前永远 503，而 compose 的 web 按 ready 等待 → 死锁（web 永不起）。**这是容器实启实测发现的**（详见 §4）；
  - `apps/api/uploads_local.py` — 直传前对存储基目录 `makedirs(exist_ok=True)`：数据目录不存在时 `mkstemp` 先于 `put_file` 失败 → 首传必 500（集成 smoke 实测发现，详见 §4）；
  - `.github/workflows/ci.yml` — integration-smoke 加 `redis:7` service + `REDIS_IT_URL`（db 5）+ 迁移测试 root 凭据；
  - `tests/integration/test_smoke_pipeline.py` — 重写为**真实 API 全流程**（httpx 对 ASGI：注册/登录/建库/签名直传/confirm/worker 入库/检索命中/删除/迟到不复活）；
  - 文档：`README.md`/`README_EN.md`/`docs/API_REFERENCE.md`/`CHANGELOG.md` 删夸大表述（如"CI 保证""同步入库"），验证口径改实测记录 + 明确未验证项；README 迁移说明更新为 001~004。
- **实测**：容器实启 `live=200 ready=200`（§2 命令 (6)）；全套件 32/32；单测对齐（`FakeOss.inspect` 罐头、探针桩 `get_collections`）。

## 4. 真实环境实测额外发现并修复的两个 bug

这两个不在交接清单内，均为"真环境才暴露"的问题，修在 FIX-08：

1. **就绪探针死锁**：旧镜像实启 `ready=503`（qdrant 项）——探针查 collection 存在性，而 collection 懒创建，全新部署永远不 ready，compose 的 web `service_healthy` 等待永挂。复现命令见 §2(6)：修复后镜像 `ready=200 {"status":"ready"}`。
2. **首传必 500**：`LOCAL_STORAGE_DIR` 指向不存在目录时，PUT 直传的 `mkstemp` 先于 `LocalObjectStore.put_file`（落位才建目录）→ `FileNotFoundError` → 首次上传 500。集成 smoke 真实 API 流程抓到，已加 `makedirs`。

## 5. 新增/改动的测试清单

| 文件 | 数量 | 覆盖 |
|---|---|---|
| `tests/integration/test_migrations_real_mysql.py` | 6 | 001~004 应用/旧库升级/并发锁 fail-fast/幂等/孤儿回收/init-db |
| `tests/integration/test_worker_fencing_real_mysql.py` | 13 | claim 单赢家/双 owner 两方向/租约接管/迟到不删成功数据/取消唯一性/重试终态/新旧库全流程 |
| `tests/integration/test_upload_confirm_real_mysql.py` | 9 | confirm 原子/幂等/不可变/无孤儿/DB 时钟过期 |
| `tests/integration/test_cache_real_redis.py` | 3 | 跨进程失效/generation CAS/降级 |
| `tests/integration/test_smoke_pipeline.py` | 1 | 真实 API 全流程（含 worker 认领入库与检索命中） |
| `tests/unit/` 若干 | — | FIX-02~07 单测（`test_wp02/03/05/06/07`、`test_fix05_cache_epoch`、`test_cli` 对齐） |
| `web/src/store/chatStore.test.ts` | +2 | epoch 守卫/mode 恢复 |

集成测试 **不 mock MySQL**（交接禁令）：fake 只替换 embedding（确定性 1024 维桩）、Qdrant（记录器）、对象存储（内存/local），SQL 全真。随机 per-test 建库（root）保证互不污染，测试结束 drop。

## 6. 诚实声明：未验证与已知非阻断项

1. **GitHub Actions 远程 CI 未跑**（未获 push 授权）。CI 各 job（lint/单测/Windows 单测/web 三检/integration-smoke/docker-build）的**等价命令已全部本机实跑通过**；但 CI 自身（矩阵、service 装配、缓存）未实跑。
2. **RG-1 golden**：未运行——按交接需你批准后才执行并如实记录，未伪造任何 golden 结果。
3. **LongBench 基准**：未运行。
4. **阿里云 OSS 真云桶**：`copy_object`/`inspect` 服务端语义以协议同构内存实现 + local 后端验证；真桶（跨区复制、权限、分片）行为待部署验证。
5. **全栈 compose E2E**（web+api+worker 一体实跑）未执行。已验证：两镜像构建成功、API 容器实启 ready=200、compose config 合法。
6. **已知非阻断**：
   - 单测 32 skipped = 集成测试在无 `DEEPRAG_IT=1` 时按设计跳过；
   - 集成套件 147 条 warning，主体为 MySQL 8.0.46 对 `idx_cm_user` 的弃用告警：`mysql_schema.sql:154` 的 `idx_cm_user (user_id)` 与表内嵌 `idx_user (user_id)` **同列重复**（MySQL 对同名重复报错 1061，对同列不同名重复仅告警并静默建出）。系上一轮既有 schema 问题，功能无影响（仅冗余索引写放大），本轮不改已验证 schema——建议后续单独删除 `mysql_schema.sql:154` 一行；
   - API 构建前 2 次失败为 PyPI SSL 瞬断（`from versions: none`），第 3 次成功，非代码问题。

## 7. 给审查AI的重点建议（值得挑战的语义）

1. **迁移锁的会话绑定**：`apply_pending_migrations` 全程必须同连接（GET_LOCK/DDL/RELEASE）。看 `dedicated_conn()` 的 `finally` 是否覆盖所有异常路径（含 DDL 中途抛错时 RELEASE 是否执行、连接是否归还即毁）。
2. **fencing 的竞态窗口**：`_owns_job_row` 判定与后续写之间理论上仍有微小窗口（检查后、写入前被接管）；本轮的防线是"分块写循环每块前 `should_abort` + 发布前再 fence + 心跳事务内复核"。若要更严，可讨论 Qdrant 侧按 job_id 版本化的写幂等——本轮未做（1.0 单实例语义下风险可控），请评估是否可接受。
3. **rowcount 语义**：所有"改没改成功"的判断都避免依赖 UPDATE rowcount（NOW() 同秒必为 0），改用显式状态读校验。审查 `repositories.py` 中 heartbeat/claim/cancel 的判定路径是否残留 rowcount 依赖。
4. **confirm 原子性的边界**：事务只罩 DB；对象存储复制在事务外、删 raw 在提交后。崩溃窗口分析：复制成功但事务失败 → 留下 `confirmed/` 孤儿（无 DB 行引用，可 GC，不泄密）；事务成功但删 raw 失败 → raw 残留（key 不可再写语义，无碍正确性）。请审查该窗口是否与交接要求（"无孤儿泄露"）冲突——测试断言的是"票据失败/过期路径无孤儿"，非崩溃恢复路径。
5. **is_expired 的 DB 时钟**：所有过期/租约判定统一 DB NOW()。查是否有遗漏点仍在用 Python 本地时间（本轮已修 presign confirm 与租约两处）。
6. **regenerate 的 SQL**：`replace_last_assistant` 用派生表 LIMIT 子查询（MySQL UPDATE+LIMIT 安全写法）。请验证多轮会话下替换的确实是"最后一条 assistant"且不误伤更早轮次。
7. **集成测试的独立性**：随机建库 + 独立 Qdrant collection + Redis db 5；确认无跨文件共享状态（conftest 夹具作用域）。
