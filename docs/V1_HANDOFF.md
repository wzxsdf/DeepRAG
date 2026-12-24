# DeepRAG v1.0 工程交接文档

> 编写日期：2026-12-23
> 基线：`main` 分支，commit `66632ef3140789598271722bb92e6f562851be45`
> 目标读者：接手实现的下一位 AI（不需要原审查对话）
> 当前状态：完成的是只读审查；业务源码未改动。本文件是交接说明，不表示问题已修复。文中的行号以基线 commit 为准，修改后请按符号名重新定位。

## 0. 一句话任务

在**不新增 RAG 功能、不改变默认检索/生成策略**的前提下，修复多用户权限、上传、入库任务、MCP 吊销这几项 1.0 阻塞问题，再补齐发布所需的可靠性、前端会话一致性、迁移和回归验证，使 DeepRAG 达到“可交付的自托管单实例 1.0”标准。

先把 `docs/V1_HANDOFF.md`、[README.md](../README.md)、[CONTRIBUTING.md](../CONTRIBUTING.md)、[CHANGELOG.md](../CHANGELOG.md) 和本文件涉及的源码读完再动手。不要把“审查发现”当成猜测直接改：先用当前代码复核，再写最小充分修改和能失败的回归测试。

## 1. 先固定范围，不要扩需求

下面是对 1.0 的产品边界决定。若用户没有给出新指示，按此执行：

- 1.0 定位为**单实例、自托管、单默认租户、PDF 文档、用户级私有知识库隔离**。不承诺真正多租户、高可用、多实例 worker 协调、SSO。MCP 只是知识库入口，不是另一套授权模型。
- 公共库（`knowledge_bases.owner_id IS NULL`，包括 seed 的 `default` 库）在 1.0 **只读**。当前没有管理员角色，不要在本次补一套 RBAC；用户/集成系统需要通过仓储层写入演示数据。若产品方坚持“所有登录用户可编辑公共库”，先停下请求决策，不要保留现状默默上线。
- 长期记忆、语义缓存、双 reranker 等现有默认开关保持原值（长记忆关闭、语义缓存关闭等）。不要借本任务做 A/B 或调参。
- 文档解析仍只支持 PDF。不要把 DOCX/OCR/网页抓取拉进 1.0。
- 不重写 CRAG、不改 prompt、不改检索权重、不改评测口径。只有 P0 的存储/权限链路允许改变 API 交互。
- 以下事项需要**外部模型凭据、成本或产品决策**，不是普通代码改动能自动完成的：
  - 重跑 golden 对照并刷新 README 数字（见 §4 总览和 §5 的 RG-1）；
  - LongBench 全量运行、摘要类数据集策略；
  - 真正多租户/RBAC/管理员、自助找回密码、SSO、审计平台。
  这些写进“遗留/需决策”，不要伪造结果或悄悄删除原有声明。

## 2. 架构速查

```text
FastAPI (apps/api)
  ├─ auth/kb/documents/conversations/query/monitor
  ├─ user JWT → get_current_user → user_id + tenant_id
  ├─ query: kb scope 服务端解析 → LangGraph CRAG（src/agents/graph.py）
  ├─ confirm upload: 当前用 BackgroundTasks 调 apps/worker/ingestion.py
  └─ 共享资源在 src/core/lifespan.py 装配

存储
  ├─ MySQL：users / knowledge_bases / documents / versions / chunks / indexing_jobs / conversation_messages
  ├─ Qdrant：chunk dense+BM25 sparse 向量与 payload（tenant/kb/document/version/active_version_id）
  ├─ 对象存储：local 或 AliCloud OSS（原文、parsed、chunks、parent_chunks）
  └─ Redis：查询结果缓存；登录限流目前是进程内

其他入口
  ├─ src/mcp_server：stdio MCP，kb_list / kb_search / kb_ask
  └─ src/cli：init-db / seed / eval / bench / mcp-check / doctor
```

现有且应保留的正确设计：JWT secret 未配置拒绝启动；私有 KB 仅 owner 的读/写/删校验；显式 `kb_ids` 逐个校验，空列表由服务端解析为“公共库+本人私有库”；查询缓存按用户/kb 范围隔离；会话历史按 user_id 过滤；ReAct 有模型调用上限；CRAG 有重试/步数/证据预算。不要破坏这些行为。

## 3. 基线环境与已验证事实

审查时的环境：Windows、`E:\DeepRAG`、Python 3.11.5、Node 22.16.0、Docker CLI 29.9.3，但 **Docker daemon 没有运行**。因此不能声称做过真实全栈 E2E。

基线验证结果：

| 检查 | 结果 |
|---|---|
| `python -m pytest tests -q` | 243 passed, 1 failed。失败是 `tests/unit/test_cli.py::test_legacy_scripts_forward_to_cli` 在中文 Windows 用 UTF-8 解码子进程 stdout 时失败；设 `PYTHONUTF8=1` 后该测试通过 |
| `ruff check src apps tests` | 通过（不加 `--no-cache` 时当前窗口可能遇到缓存目录权限告警） |
| `cd web && npm ci` | 可安装；该 Windows 工作区可能要求放宽文件沙箱权限才能创建 `node_modules` |
| `cd web && npm run build` | 通过（tsc -b + Vite）；有 >500 kB chunk 警告，Chat chunk 约 806 kB（未压缩） |
| `cd web && npm run lint` | 0 errors，1 warning（`button.tsx` fast-refresh） |
| `docker compose -f docker-compose.full.yml config --quiet` | 配置可解析；因 daemon 未运行，没有启动容器 |

Git 在审查开始/结束时都是干净的；读取并安装依赖/构建只留下忽略的文件。实际改动前重新 `git status --short`，不要覆盖用户未提交的修改。

## 4. 工作包总览

| ID | 结果 | 优先级 | 依赖/说明 |
|---|---|---|---|
| WP-01 | 公共知识库只读，所有写入口统一 owner 校验 | P0 | 先做，风险最大且改动小 |
| WP-04 | MCP 已吊销 token 下一次调用立即失败 | P0 | 与 WP-01/02/03 独立，可并行理解 |
| WP-02 | 上传票据绑定用户/对象，确认时验证真实内容 | P0 | 涉及 schema/API/前端，需幂等 |
| WP-03 | 入库任务持久化、可恢复、重试幂等、可发布 | P0 | 最大工作包，建议独立 worker |
| WP-05 | 聊天流式/登出/新对话不串状态，重试与历史元数据 | P1 | 前端+会话存储 |
| WP-06 | 查询/上传有输入、频率、总量、内存保护 | P1 | 成本与滥用边界 |
| WP-07 | 缓存故障不拖垮问答，健康/就绪与监控准确 | P1 | 包含 Redis 故障与探针 |
| WP-08 | 可复现构建、版本化数据库迁移、部署面加固 | P1 | 锁依赖、迁移、compose 暴露面 |
| WP-09 | 自动化覆盖关键回归，Windows 与前端 lint 进 CI | 发布门 | P0/P1 的测试在这些验收中落位 |
| WP-10 | 版本和文档口径一致 | P1/收尾 | 最后统一更新，避免继续夸大 |
| RG-1 | 重跑 golden，确认/更正质量数字 | 发布门/需人决策 | 需要凭据、费用和用户批准 |

推荐顺序：**WP-01 → WP-04 → WP-02 → WP-03 → WP-07 → WP-06 → WP-05 → WP-08 → WP-09 → WP-10**。WP-08 的迁移基础可提前到 WP-02/WP-03 前，避免先加临时 DDL 再迁移。每完成一个独立逻辑变更就提交一次，不要混入全仓 `ruff format` 噪声。

---

## 5. 必做工作包（P0）

### WP-01：公共知识库必须只读

**现状/证据（已由源码确认）**

- `apps/api/access.py:8-19`：`ensure_kb_readable` 对 `owner_id` 为空放行；`ensure_kb_writable` 只是它的别名，注释明确说公共库登录即可写。
- `apps/api/kb.py:44-51`、`54-78`：重命名、删除 KB 走 `ensure_kb_writable`。
- `apps/api/documents.py:89-110`：确认上传实际用 `ensure_kb_readable`，与“可写”不符；`157-173` 删除文档也只做可读校验。
- `src/storage/repositories.py:173` 创建 `default` 为 `owner_id=NULL`，所以任意注册用户都能改默认库名、清空 seed 文档或往公共库上传。`default` 仅禁删不能阻止这些问题。
- 现有 `tests/unit/test_p3_tenant.py` 只覆盖私有库非 owner 被拒，没有覆盖公共库写请求。

**必须达到的行为**

- 公共库对任意已登录用户：列表、读取、文档预览、检索照旧；`PATCH/DELETE /kbs`、确认上传、删除文档等**所有写入**返回 403（不存在的 KB 仍 404，私有他人库 403，状态冲突仍 409/相应 4xx）。
- 私有库只有 owner 可读写删；owner 本人操作保持正常。不要新增角色系统；这是 v1 的明确简化。
- 路由层统一回到 `ensure_kb_writable`（或更好的单一授权服务），不要让“看起来是写”的端点再走 readable。检查所有 `ensure_kb_readable` 调用点，区分只读页面与写操作。
- API 的 KB 列表增加可供前端判断的 `can_write`（或等价字段），前端对公共库隐藏/禁用改名、删除、上传控件；若用户当前选中的是公共库，上传入口应引导先创建私有库，不能只留下一个 403 死路。不要仅靠隐藏按钮，后端必须是安全边界。
- 保持 seed 的内部写入可用：seed 通过 Repository 写入，不绕回 HTTP 路由。

**测试与验收**

- 纯函数测试：公共可读不可写；私有 owner 可写；私有非 owner 不可读写；None 404。
- 路由级测试（或依赖覆盖的边界测试）：用户 B 对公共库重命名/删除/确认上传/删除文档全部被拒，owner A 对自己的私有库全部成功。
- 更新前端类型/调用测试（若有）。新增测试必须能在修复前失败。

### WP-02：上传归属、内容校验与幂等确认

**现状/证据**

- `apps/api/documents.py:49-110`：`/uploads/presign` 只生成 UUID key 和 URL，不记录用户/目标库；`/documents/confirm` 直接信任请求里的 `oss_key/file_size/sha256`，没验证 key 是否属于当前用户、对象是否存在、实际大小和哈希。
- `src/storage/oss.py:29-32` 的 presign 仅签名 PUT，不限制大小/类型；`apps/api/uploads_local.py:37-44` 先整包 `request.body()` 进内存再判上限。
- 对象 key 是 UUID 不好猜，但“难猜”不是授权边界；key 泄露时 B 可把 A 的对象确认成自己的文档，并通过预览读到、删除时删除该对象。文件大小、哈希和 PDF 类型目前只是客户端声明。

**建议设计（可按现有风格调整，但安全性质不能降级）**

- 建一张上传票表（推荐，便于过期/幂等/审计）或使用服务端签名的不可伪造票据。保存：上传 ID、user_id、目标 kb_id、对象 key、期望大小/MIME、创建与过期时间、状态；确认接口只接受上传 ID/票据，不再把裸 `oss_key` 当授权凭据。
- presign 阶段就校验目标 KB 可写、文件大小/类型（PDF-only）并记录归属。确认时按当前用户查票、校验未过期且未消费/已消费返回同一结果；实际读取对象元数据确认存在、实际大小相符，并确认 SHA-256 与声明相符，检查 PDF 魔数（不要只信 `Content-Type`）。可给对象存储协议增加 `head/stat` 或流式哈希能力，避免为校验把大文件整个复制多份。
- 版本/文档/任务 ID 由服务端在首次确认时生成并绑定票据。重复提交同一票据返回相同 `document_id/version_id`；不能让并发两次确认生成两份文档。
- 所有失败响应不泄露其他用户对象是否存在：统一 4xx 即可。失败上传产生的孤儿对象要有过期清理或补偿路径。
- 前端 `web/src/api/documents.ts`、KnowledgeBase 上传流程同步新字段/错误；上传前做合理大小提示，但不作为安全校验。
- 更新 API 文档与 README 的 MCP/上传示例（若有）。删除/替代旧的裸 key 确认契约时，在 CHANGELOG 注明兼容性变化。

**测试与验收**

- A 的票据/key 给 B 用：B 被拒，A 的对象不被 B 确认或删除。
- 篡改 key/user_id/kb_id、过期票、错误大小、错误哈希、不存在对象、非 PDF 魔数全部拒绝。
- 正规 A 上传成功并进入队列；同一确认重放/并发只产生一条 document/version/job，返回幂等结果。
- 本地存储和 OSS 存储通过假对象存储/假 MySQL 的离线测试覆盖（不要连真实云）。

### WP-03：持久化入库 worker、崩溃恢复、幂等重试

**现状/证据**

- `apps/api/documents.py:103-109` 先分别 INSERT document/version/job，再 `background_tasks.add_task(ingest_document, ...)`；没有持久调度、重试或重启回扫。
- `apps/worker/ingestion.py:27-53` 整个流程活在 API 进程；异常只尝试 `_update_status(FAILED)`，若进程被杀或更新失败，版本/任务状态可能永久停在 PENDING/PARSING/INDEXING/RUNNING。
- `apps/worker/ingestion_core.py:59-102` 用随机 UUID 作 child/parent ID；失败后的再次尝试不会幂等。`133-227` 先 upsert Qdrant，再逐条写 OSS 和 MySQL chunks；任何中间失败会留下孤儿，连接也不是 `finally` 关闭。`qdrant_store.py` 的同步调用还会阻塞事件循环。
- `src/storage/repositories.py:214-220` 的 active_version 切换只接受 `INDEXED/READY`，这点要保留。
- API 启动时没有扫描未完成任务；`apps/worker` 只有模块文件，没有独立 runner。

**必须达到的行为**

- MySQL 中的 `indexing_jobs` 成为任务真相源。引入独立 worker 入口（例如 `python -m apps.worker.runner` 和/或 `deeprag worker`），Docker 全栈增加专用 worker 服务，复用同一镜像/环境/卷；宿主机启动脚本也要启动它。不要让 API 再依赖进程内 BackgroundTasks 作为唯一执行者。
- worker 用原子 claim（推荐 `SELECT ... FOR UPDATE SKIP LOCKED`，或等价单条更新）取得 PENDING/到期租约任务；记录 attempts、worker/lease、lease_expires_at。进程崩溃/被杀后，过期租约必须在重启后能被重新认领。至少达到 “at-least-once 调度 + 幂等执行”，不要声称 exactly-once。
- 可配置最大尝试次数和指数退避；暂时失败最终可自动成功，超过上限明确将 version/job 置 FAILED 并保存安全、可读的 error_msg。授权 owner 能在原因修复后重试同一任务（API/CLI 至少一种明确入口）；若未加手动重试，也必须能解释并让用户无需重建 KB。
- 执行幂等：child/parent 的 ID 至少按 `(version_id, 稳定序号)` 确定性生成，或每次尝试清理该 version 的旧数据再写入；重放不会增加可见重复点/重复 chunks。所有写入要对中途失败可恢复，失败补偿不能删除其他版本/文档的数据。
- 发布原子性：Qdrant、OSS、MySQL chunks 全部成功后才把版本置 INDEXED 并切换文档 active_version；未完成/失败的版本不得被检索。建议最后用单事务完成“version 状态 + active pointer + job SUCCESS”；否则明确事务边界并测试。失败/新版本切换后旧活跃版本继续可检索的语义不要改变。
- 连接、客户端和任务锁必须用 `try/finally` 释放；所有配置走 `Settings`，不要在新代码中继续裸 `os.getenv`（`ingestion.py`/`ingestion_core.py` 可一并收口）。同步 Qdrant/文件 IO 要 `to_thread` 或改异步客户端；解析、embedding 要有合理上限，避免单个坏任务永远占租约，heartbeat 续租或限制单次处理时间。
- 任何 schema 变更同时更新 `src/storage/mysql_schema.sql` 与升级路径；不要只写“启动时自动 ALTER”而没迁移说明（见 WP-08）。

**测试与验收**

- 至少覆盖：正常入队→worker 处理→INDEXED/SUCCESS；worker 在写完部分 chunks 后失败→重试成功且无重复可见 chunks；租约持有者崩溃/租约过期→新 worker 接管；超过最大尝试→FAILED 可见且不会无限重试；旧活跃版本在替换失败时仍可用；删除文档后 worker 迟到写入不会复活数据（若有取消/租约 fencing）。
- 用可替换的 embedding/parser/OSS/Qdrant 假对象做快速单测；如果环境有 Docker，再补真实 MySQL/Qdrant/Redis 的集成测试。不能用“只 mock 状态字符串”的测试来证明恢复逻辑。

### WP-04：MCP token 轮换必须立即生效

**现状/证据**

- `src/mcp_server/server.py:25-48` 的 `_deps_cache` 首次解析 token 后缓存 `McpDeps(user_id, ...)`，以后所有工具直接复用；`59-99` 三个工具都只 `await _deps()`。
- `src/mcp_server/core.py:27-62` 的 `resolve_token_user_async` 本来会比较 `users.mcp_token_hash`，但只在首次构造 deps 时调用。README 承诺重新生成后旧令牌立即失效，实际旧进程直到重启仍可调用。

**必须达到的行为**

- 只缓存 Settings/MySQL 池/Qdrant/Retriever 等服务对象，**不缓存授权结果**。每次 `kb_list/kb_search/kb_ask` 调用前都验证当前 token：签名/exp/sub 用户存在、`mcp_token_hash` 与当前数据库值一致。不要每次重新建连接池；复用 deps.mysql 做轻量查询即可（如觉得每调用一次 DB 重，可短 TTL 缓存，但 TTL 必须很短且测试轮换在 TTL 内生效；为 1.0 直接每调用查更简单）。
- 令牌被重新生成、清空、用户被删/无 hash、token 过期时，下一次工具调用返回结构化 `auth_error`，不能继续执行检索。进程不需要重启。
- 登录 JWT（typ 非 mcp）仍按原 24h exp 工作，不要声称普通 JWT 有服务端即时吊销。MCP 长效 token 的哈希/过期检查不能漏；轮换/过期后清掉误缓存的用户身份。
- 不改 MCP 工具入参/返回形状（除错误文案），更新相关单测和 README 若原来有误导性描述。

**测试与验收**

- 先以 token T 调用成功；在假 users 表覆盖 hash 为 T2（或清空、过期），同一 server 进程 `_deps_cache` 仍存在的状态下调用三个工具均得到 `auth_error`；恢复 T 后才能成功（若测试需要）。
- 覆盖缺失 token、无效签名、用户不存在、typ 不对、MCP hash 不匹配。

### RG-1：黄金评测与质量口径（发布门，需人工批准）

- `CHANGELOG.md:27-31` 写着：CJK token 估算校准、kb 片段截断 150→600、plan 并行三项改变运行时行为，但“未跑 golden 对照”；README Roadmap 也把它列为高优先级。golden v5 的 0.950 是旧估算口径，不能装作当前口径还成立。
- 若用户提供可用模型端点和明确预算批准：在独立工作区/评测集合运行 `deeprag eval run --only crag`（或仓库当前等价命令），保留全部 trial 记录，报告 mean±std、样本量、模型/端点、日期；不要只贴单个最好数字。
- 若无法运行：保持原有数字但标注“历史口径，待在当前版本复核”，更新 README/CHANGELOG 的验证说明；不得编造或把未运行写成已验证。LongBench 全量、摘要类策略仍是单独决策，不在本任务内。

---

## 6. 发布加固工作包（P1）

### WP-05：前端会话生命周期与恢复能力

**已确认问题**

- `web/src/components/ChatInterface.tsx:499-528`：新对话按钮在流式时未禁用，`handleNewChat` 不 abort 旧请求；旧流的 `done`（447-457）之后仍 `updateMessage/setCurrentSession`，会把欢迎页重新绑回旧 session，`isStreaming` 也可能残留。
- `ChatInterface.tsx:470-474` 处理 401 只 logout，不结束当前 assistant 消息/清理 chatStore；`RootLayout.tsx:108-111` 的登出只清 auth 并整页跳转。`chatStore.ts` 的 zustand persist key `ChatStore` 和 `chat-current-session` 可能保留，重登换号会看到旧会话/旧流状态。
- `ChatInterface.tsx:610` 的加载指示条件是 `isLoading && !isStreaming`，但两者在 409-412 同时置真、478-482 同时置假，等待态永远不显示。
- `chatStore.ts:259-277` 从后端历史回填时每条的 `sources: []`；后端 `apps/api/conversations.py:20-24` 只返回 role/content/created_at；`src/storage/repositories.py:382-396,411-421` 没存 citations/source。刷新后历史和引用丢失。当前也没有用户可见的重试/重生成。

**必须达到的行为**

- 会话/请求生命周期有显式 request id 或 generation 检查：切换新对话、加载另一个会话、登出、卸载或开始新请求时，abort 活动流并让迟到事件失效；`done/error/finally` 只能更新当前请求，不允许把旧 session 写回。流式中要么禁用切换，要么 abort 后保证旧事件不再影响 UI；两者不要只做半套。
- 登出和 401 集中清理 auth、chat store、`chat-current-session` 及活动流；重登另一个账号不会看到前一个人的聊天状态，也不会显示永久 streaming 的气泡。
- 当用户停止生成：UI 与服务端对“部分答案是否属于正式历史”保持一致。可选方案：停止后把带 stopped 标记的部分回答与元数据补存服务端，或者将停止轮明确视为瞬态并从后续上下文排除；不能让界面显示一段服务端下一轮不知道的内容。
- 用户可对最后一条/失败消息发起重试或重新生成（保持原问题、会话归属和模式），不会生成重复的用户消息/重复计费请求而未提示。401/网络错误/SSE 中断都不能变成静默挂起。
- 会话历史保存 assistant 的 `source/grounded/retry_count/citations` 等现有 done 已有字段（建议 `conversation_messages.metadata JSON` 或明确列），历史接口返回，前端回填后引用卡片/来源徽章可恢复。保持 user_id 隔离，不能把 metadata 跨用户泄露。
- 修掉永不显示的 loading 条件：在首个 step/token 到来前有可见等待态，有轨迹后由轨迹接管。

**测试与验收**

- 前端目前没有单测。建议引入 Vitest（或仓库当时已有等价工具）至少覆盖 chatStore、SSE 解析/事件流关闭与乱序语义；测“流中新建对话”“流中登出/401”“切换会话后旧 done”“停止后历史一致性”“历史 citations 恢复”。组件交互用轻量测试或 E2E 补。
- 后端测试 metadata 的保存/读取/归属过滤，重试不产生跨用户历史。

### WP-06：查询/上传的输入、频率、总时限与内存保护

**证据**

- `apps/api/query.py:91-96` 的 `QueryRequest` 无长度/枚举约束；`apps/api/ratelimit.py:1-3,70-80` 只有登录/注册限流且是进程内；`apps/api/query.py:153-280` 的 `/query`、`/query/stream` 没有用户级配额，`question`/`conversation_id`/`kb_ids` 无上限；整次图执行只有单次模型超时（`chat_request_timeout`），没有端到端 deadline。任何注册用户可烧 LLM 预算。
- `apps/api/uploads_local.py:37-44` 先读整个 body；`PresignRequest.file_size` 不参与校验；OSS presign 也无大小约束。现有 `react_agent_max_model_calls` 上限要保留，不要用配额替代它。

**必须达到的行为**

- 在 API 模型/服务层加有上限且可配置的输入约束（长度、数量、`mode` 白名单），无效请求返回稳定 4xx，不把脏数据交给 LLM。上限默认值要有合理理由并写入 `.env.example`/README。
- 对 `/query` 和 `/query/stream` 加每用户（必要时再叠加每 IP）并发/短时频率/日预算配额，429 带可理解的错误和 Retry-After；不要让每个服务器实例内存里的键无界增长。1.0 单实例可以用有清理的进程内实现，但把多实例限制写清楚；若用 Redis，Redis 故障策略要跟 WP-07 一致，不能因限流器故障误伤正常用户或放行无限配额。
- 查询设置总时限并在超时后返回明确错误（流式要有可收尾的 error 事件而不是挂死）；保留现有子任务/步数/模型调用上限。大型输入应在调 LLM/embedding 前拒绝。
- 本地 PUT 按块读取/临时文件落盘并超限中止，不能整包进内存；总上限与对象存储限制一致。确认阶段（WP-02）校验真实大小/类型/哈希，不能只靠 Content-Length。
- 写测试：超长 question、非法 mode、超大/超多 kb_ids、重复并发触发 429、流式超时收尾、缺失/伪造 Content-Length 的本地超大请求被限制且已发放上传票被正确处理。不要真的调用付费模型；注入 fake graph/gateway 并在调用计数上断言。

### WP-07：缓存降级、健康/就绪和监控准确性

**证据**

- `src/cache/query_cache.py:91-94` 的 `_get_generation` 在 `get()` 的 try 之外被调用（行 128），Redis 连接失败/挂起会成为查询 500/长时间阻塞；构造 Redis 客户端未设置短连接/读写超时。缓存是加速项，不应成为强依赖。
- `bump_generation`（96-106）失败只告警返回 0；文档更新/删除后若失效失败，旧答案还能命中直到 TTL 3600s。这是正确性问题。
- `apps/api/main.py:96-112` 的 `/health` 永远 HTTP 200，只查 MySQL/Qdrant；`docker-compose.full.yml` 的 API 没有 healthcheck，Redis/Qdrant 只有 `service_started` 而 MySQL 有健康条件。
- `apps/api/monitor.py:53-62` 写死 `get_collection("chunks")`，不尊重 `QDRANT_COLLECTION_NAME`；对默认 local 存储直接 `oss.bucket.get_bucket_info()`，而 `LocalObjectStore` 没有 bucket 属性；同步 IO 在 async handler 中直接调用，可能卡事件循环。前端 `Monitor.tsx:15-36` 只要数据没来就显示 0 和绿色“实时”。

**必须达到的行为**

- 缓存所有 Redis 调用（包括 generation 读取、连接初始化、setex、失效）都有短超时并**失败开放**：Redis 不可用/慢时问答照常走真实链路。确保失效失败不会让已删/已改内容从旧缓存继续命中：至少在被污染的 TTL 内停用缓存或在 DB 侧保存可验证版本，不能只 log 后返回 0 继续服务旧结果。
- 提供清晰的存活/就绪语义：例如 `/health/live` 仅进程，`/health/ready` 在必要依赖（MySQL、Qdrant、当前对象存储）不可用时返回 503，不泄露凭据/堆栈；Redis 按可选加速项处理。保留 `/health` 兼容旧监控或明确版本兼容；健康检查要短超时、异步不阻塞。
- 监控/健康使用配置的 collection 和统一 ObjectStore 能力（给 LocalObjectStore/OSS 增加 `health/stat` 或等价抽象），本地存储不能误报 OSS 错误。Docker/Compose 为 API 加合适的 healthcheck，web/api 启动依赖就绪；不把健康检查做成每次深度扫描拖垮服务。
- 前端 Monitor 显示加载/失败/重试，不用 0+绿色实时伪装成功（可和 WP-05 的通用错误态一起做）。

**测试与验收**

- 假 Redis 抛连接/超时异常时 `/query` 仍成功、缓存 miss；失效失败后的读取不会返回已过期/已删除的旧答案。
- 用假 MySQL/Qdrant/ObjectStore 测 ready 在依赖故障时 503、恢复后 200；覆盖 local 后端正常和配置非默认 collection。
- 检查 Docker healthcheck 配置有效（`docker compose config`）；在真实栈可用时验证 503/200 转换。

### WP-08：依赖锁定、版本化迁移、部署面加固

**证据**

- `Dockerfile:1-18` 用浮动 `python:3.12-slim` 和无锁的 `pip install .[mcp]`；`pyproject.toml:14-40` 是范围下界，没有锁文件；Compose 使用 `mysql:8.0`、`redis:7-alpine` 等可漂移标签。
- schema 依赖 `src/storage/mysql_schema.sql` 首次建表和 `lifespan.py:61-64` 的 `ensure_schema()` 运行时 ALTER；没有版本号、迁移顺序、回滚/备份说明。新增 WP-02/03 的表/列必须可重复升级。
- `docker-compose.full.yml:19-20,34-36,44-46` 把 MySQL/Redis/Qdrant 端口发布到所有网卡；开发默认密码（`deeprag_dev`、MySQL root=`root`）直接写死在 Compose，公网自托管会出事。`API_HOST=0.0.0.0` 与开发凭据组合需要明确边界。
- `src/core/config.py:48` `extra="ignore"` 会吞掉拼错的配置、很多字段没有校验；`apps/worker/ingestion.py:15-17,39-42` 等仍直接读 env。`deeprag doctor` 也未覆盖全部新依赖/路径（以实际检查为准）。

**必须达到的行为**

- 选定一个可复现锁定方式（如 `uv.lock`/requirements lock/哈希约束，沿用团队工具优先），锁住 Python 运行时依赖；Docker 使用锁定安装和固定基础镜像/服务补丁版本（或 digest，至少不要 floating minor）。CI 用同一锁定来源。不要为了锁文件引入一个不必要的大型框架。
- 引入最小可用的版本化迁移机制（如 `migrations/` + `schema_migrations` 表，或 Alembic 若团队接受），把目前依赖启动时 DDL 的关键表/列统一纳入；`deeprag init-db` 幂等，重复执行/半失败可检测，升级前备份/恢复步骤写进 README。确保新装与从 0.4.0 已有 schema 升级都能走通；API 多副本启动不能同时抢做 DDL。
- Compose 的 full（自托管）默认不向宿主机公开 MySQL/Redis/Qdrant（内部网络即可），只暴露 web/API 所需端口；开发 Compose 若为了宿主机开发要绑定 127.0.0.1。非开发环境不得使用默认口令/默认 JWT secret，用必填 env/secret 文件或启动检查明确拒绝；README 给出开发 vs 生产配置。不要破坏 `docker-compose.full.yml up` 的零云账号快速体验（默认 local 存储、可 seed），但要在生产说明中关掉 seed/默认凭据。
- 配置：新增字段给类型/值域默认并把未知键策略处理到能发现拼写错误（同时考虑 backward-compatible env 别名）；新代码不新增散落 env 读取。更新 `.env.example`，不要输出真实 `.env` 内容。

**测试与验收**

- 在全新空库执行迁移/初始化成功；已有旧结构升级成功；重复执行幂等；至少验证一个中间失败不留下半迁移状态（能回滚或标失败并说明恢复）。
- 锁文件安装后 CI 可复现，`docker build`（API、web）成功；`docker compose config` 通过；确认非开发口径没有公开数据库端口或硬编码生产凭据。
- 若当前环境没有 Docker，记录为未实跑项并让用户/CI 完成，不要把静态检查写成已验证。

### WP-09：回归覆盖与 CI 发布门

**当前缺口**

- `.github/workflows/ci.yml` 有 Ubuntu Python 3.12 的 lint/单测、Node build、Docker build；但没有 Windows，不全跑 `npm run lint`，没有关键流程集成测试。`scripts/test_*.py` 是人工真实服务脚本，不在 CI；现有 244 个单测多为离线假对象，不能证明崩溃恢复、真实 MySQL 事务、权限路由端到端。
- 本地已验证的 Windows CLI 编码失败（`tests/unit/test_cli.py:178-186`）说明跨平台断言未在 CI 覆盖。ruff 配置了 strict mypy 但 CI 没跑 mypy；不要盲目把全仓 mypy 一次加入而不修报告，可以作为后续项。

**必须达到的行为**

- 修 Windows 下帮助文本测试：让测试子进程统一 UTF-8（传 env 或检查 `stdout or ""` 等），或让脚本明确 UTF-8 输出；不要删除断言来“变绿”。
- CI 增加前端 `npm run lint`；在 Node 版本与 README 一致后构建。至少一个 Windows job 跑 Python 单测（或仓库现有最窄可靠矩阵），覆盖率不是目标，跨平台不回归才是。
- 在单测中落位各 WP 的回归（WP-01/02/04/07 等）。加一组**关键路径集成 smoke**：真实 MySQL/Qdrant/Redis（可用 GitHub Actions services）+ 本地对象存储 + fake LLM/embedding/reranker（不花 API 钱）；注册/登录 → 建私有库 → 预签上传/确认 → worker 入库 → 状态可见 → kb 检索/问答 → 删除；另加一条崩溃恢复/重试场景。若当前工具不能运行容器，至少把测试写成可运行的 CI job 并明确本地未执行，不要伪造绿灯。
- 测试不能依赖用户真实 `.env`、公网模型、真实 OSS bucket；用临时 DB/schema、隔离端口/卷，结束后清理。保留现有单测/脚本入口兼容。

**验收**

- 逐条运行并记录：原单测、ruff、前端 build/lint、新增关键集成测试、Docker build/compose config。新增的每个 P0 测试在未修复代码上应当失败，修复后通过；对没有实际运行的部分明确写“未运行，原因/下一步”。

### WP-10：版本、文档与发布说明统一

**已确认漂移（基线）**

- `apps/api/main.py:50` 写 API version `1.0.0`，`pyproject.toml:3` 是 `0.4.0`。
- `README.md` 写 Node.js 18+，但 `web/package.json:48` 的 Vite 8.2 实际要求较新 Node（以 Vite 官方 engine 为准，约 ^20.19 或 >=22.12）；README 的 MCP 安装命令写 `v0.4.0`，`web/src/components/McpDialog.tsx:14` 和 `src/cli/mcp_check.py:51,151` 仍钉 `v0.3.1`。
- `apps/api/main.py:31` / OpenAPI 仍宣称“多租户隔离”，而 README/设计口径是单默认租户+用户级知识库隔离。README 称界面“默认中文”，`web/src/lib/i18n.ts` 实际按 navigator.language 初值决定；要么改实现真正默认中文，要么改文案。
- 还有大量历史文档/注释提到 Celery、Docling、旧版本等；仅修与本版发布相关的、影响用户/贡献者的，不要一次全仓重写。

**收尾要求**

- 1.0 版本号在运行时/包/README/安装示例/测试中统一，用单一来源或至少发布检查防漂移；更正 Node/安装命令/多租户和多轮引用等说明。保留 README 已有的“已实现/未复跑/未全量”诚实标注。
- 更新 CHANGELOG（Unreleased 或 1.0.0）记录行为/API 兼容性变化、迁移、默认限制、仍未验证的项。不要删除对旧数字的限定。
- 如新增配置/命令（worker 启动、迁移、配额、健康端点），更新 README 快速启动/配置表/.env.example。不要让新手因为新增 worker 服务而启动失败。
- 不自动 push、打 tag 或创建 release；除非用户明确要求。保持提交可评审，不要夹带无关格式化。

---

## 7. 最终验收清单（交回时必须逐项打勾/解释）

### 7.1 必须自动化验证

- [ ] 公共库：任意非 owner 写入全部 403；私有 owner 正常；只读路径/检索不受影响。
- [ ] 上传：票据归属、对象存在、实际大小/SHA-256/PDF 类型校验；重放幂等；恶意跨用户 key 拒绝。
- [ ] 入库：worker 重启/租约过期可恢复；临时失败可重试最终成功；永久失败可见且不会无限重试；重试无重复可见 chunks；发布前旧版本/未完成版本检索语义正确。
- [ ] MCP：轮换/清空 token 后，已启动进程下一次工具调用即 auth_error。
- [ ] Redis 不可用时问答仍成功；缓存失效失败不返回旧数据；就绪探针在必选依赖故障时 503、恢复 200；local 后端监控正常且使用配置 collection。
- [ ] 前端流式/新对话/登出/401/停止/重试/加载态回归测试；会话历史恢复来源和引用且不跨用户。
- [ ] 输入上限、配额 429、查询超时、超大本地上传有界内存（或至少可验证的流式上限）。
- [ ] 新库/旧库迁移均成功且幂等；锁文件/镜像/Compose 配置验证。

### 7.2 命令（按仓库最终实现调整）

```powershell
# 在仓库根目录；环境为 Windows 时可用 PowerShell
python -m pytest tests -q
ruff check src apps tests
docker compose -f docker-compose.full.yml config --quiet

cd web
npm ci
npm run build
npm run lint
cd ..

# 新增的集成/迁移/worker 测试按 README 中记录的实际命令运行并附输出摘要
```

Golden 重跑（需要用户批准、凭据和预算）：使用仓库最终 CLI 的等价命令，保留 trial 记录。不要把“未运行”标成通过。

### 7.3 汇报格式（下一位 AI 完成时）

1. 已完成 WP 列表及对应 commit hash；每个列改了什么、为什么。
2. 逐项验收结果，引用测试名/命令和实际输出（通过/失败/未运行三态）。
3. API/schema/配置/部署兼容性变化与迁移步骤。
4. 仍未完成/未验证/需产品决策的清单，尤其 RG-1 golden、真实 Docker/E2E 是否跑过。
5. 不要只说“已完成/已修复”；不能确认的必须写“代码级完成但未实跑”。

## 8. 明确不做（P2/不要被分散）

- 真正多租户隔离、RBAC、管理员/审计、企业 SSO、邀请/找回密码/邮箱验证。
- 向量缓存升级、长期记忆自动写入/整合的质量实验、A/B 重调、rerank 双模型策略修改。
- OCR/DOCX/网页抓取、多模态、复杂文档拆分改进、Agent 规划能力大改。
- LongBench 全量成绩、摘要类数据集处理方案（先等产品/成本决策）。
- 全站视觉改版、i18n 全量补漏、键盘可访问性、bundle 拆包；除 WP-05/07 明确要求外不做。

## 9. 接手第一步

1. `git status --short` 与 `git log -1` 确认基线，通读相关模块和本文件。
2. 先运行基线单测（记录结果），再从 WP-01 开一个能复现公共库越权的测试。
3. 每完成 WP 做该 WP 的测试/静态检查，提交小 diff；不要一次把所有问题混进一个大改。
4. 遇到与本文冲突的当前实现，以可复现测试/用户最新要求为准，并在回报里说明与交接文档的偏差。
