# ponytail: 集中配置(pydantic-settings) — 消除散落os.getenv, 一处定义/类型校验/环境隔离
# 阶段1聚焦 MySQL/Qdrant/OSS/API + LLM; Redis/Celery/Langfuse 后续阶段收口
# 字段名对应ENV key(case_sensitive=False, mysql_host ↔ MYSQL_HOST); 新purpose路由字段阶段2启用

from dataclasses import dataclass

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


# === 子配置 dataclass(给存储类构造注入, 阶段1.2) ===
@dataclass
class MySQLCfg:
    host: str = "localhost"
    port: int = 3306
    db: str = "deeprag"
    user: str = "deeprag"
    password: str = ""


@dataclass
class QdrantCfg:
    host: str = "http://localhost"
    port: int = 6333
    api_key: str = ""
    collection_name: str = "chunks"  # ponytail: 曾失联—env QDRANT_COLLECTION_NAME从未被消费, 生产集合默认落"chunks"
    vector_size: int = 1024  # ponytail: 建集合维度接embedding_dimensions(原写死1024, 换嵌入模型必须改代码)


@dataclass
class OSSCfg:
    endpoint: str = ""
    bucket: str = "deeprag-dev"
    access_key_id: str = ""
    access_key_secret: str = ""


@dataclass
class ProviderCfg:
    # ponytail: provider连接信息; 由 providers property 从扁平env派生, 加新provider=加字段+映射
    api_key: str = ""
    base_url: str = ""


class Settings(BaseSettings):
    """全局配置(从 .env 加载). 替代散落各处的 os.getenv。"""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore", case_sensitive=False)

    # --- MySQL (兼容 MYSQL_DATABASE 与 MYSQL_DB 两种key) ---
    mysql_host: str = "localhost"
    mysql_port: int = 3306
    mysql_database: str = ""
    mysql_db: str = "deeprag"
    mysql_user: str = "deeprag"
    mysql_password: str = ""

    # --- Qdrant ---
    qdrant_host: str = "http://localhost"
    qdrant_port: int = 6333
    qdrant_api_key: str = ""
    qdrant_collection_name: str = "chunks"  # env: QDRANT_COLLECTION_NAME

    # --- 阿里云 OSS ---
    oss_endpoint: str = ""
    oss_bucket: str = "deeprag-dev"
    oss_access_key_id: str = ""
    oss_access_key_secret: str = ""

    # --- API ---
    api_host: str = "0.0.0.0"
    api_port: int = 8000
    # 运行环境：development 保留本地开放体验；production 强制邀请制/无演示数据/无默认口令.
    # v1.1: 生产模板显式设置 APP_ENV=production；不要把生产策略变成本地开发的前置条件.
    app_env: str = "development"
    # CORS允许来源(逗号分隔; 原写死localhost于main.py, 部署到其他域名必须改代码)
    api_cors_origins: str = "http://localhost:5173,http://127.0.0.1:5173,http://localhost:3000"
    # 对外站点根 URL（如 https://rag.example.com）: 本地签名上传/预览 URL 以它为准;
    # 留空则回退 local_storage_base_url（本地 v1.0 行为不变）。
    public_base_url: str = ""
    # API 只经受信任反向代理暴露时开启: 从 X-Forwarded-For 取真实客户端 IP。
    # 本地开发 API 可能直接暴露到 localhost, 默认关闭, 防止客户端伪造转发头绕过限流。
    trust_proxy_headers: bool = False

    # --- 对象存储(20261204: 新增local后端, 拆掉阿里云OSS硬依赖) ---
    # oss=阿里云OSS(原唯一选项) | local=本地磁盘(零云账号可跑; 预签名语义由API自托管的签名路由承接)
    storage_backend: str = "oss"
    # local后端: 对象落盘目录(容器内挂volume, 如/data/objects)
    local_storage_dir: str = "data/objects"
    # local后端: 预签名URL的绝对基地址(前端XHR PUT/新标签预览直达API; 与API端口映射一致)
    local_storage_base_url: str = "http://localhost:8000"
    # local后端: 单文件上传上限MB
    local_upload_max_mb: int = 100
    # WP-02: 上传统一上限MB(presign即校验, 所有存储后端一致; PDF-only由路由强制)
    upload_max_mb: int = 100
    # WP-02: 上传票据有效期分钟(presign→PUT→confirm须在此窗口内完成, 超时票据作废)
    upload_ticket_ttl_minutes: int = 60
    # WP-02: 过期票据/孤儿对象清理循环间隔秒(0=关闭清理)
    upload_cleanup_interval_seconds: int = 600
    # --- v1.1 每用户资源配额默认值（0=不启用该上限；管理员可按用户覆盖）---
    user_storage_limit_mb: int = 2048
    user_document_limit: int = 200
    user_kb_limit: int = 50
    user_pending_job_limit: int = 10
    local_disk_high_watermark_percent: int = 90

    # --- WP-03: 独立入库worker(python -m apps.worker.runner / deeprag worker) ---
    # 任务租约秒: worker认领后持续heartbeat续租; 进程崩溃后超过该时长的RUNNING任务可被重新认领
    worker_lease_seconds: int = 600
    # heartbeat续租间隔秒(必须小于租约; 处理期间定时续, 租约丢失则中止当前任务防双写)
    worker_heartbeat_seconds: int = 60
    # 无任务时的轮询间隔秒
    worker_poll_interval_seconds: int = 2
    # v1.1: worker并发槽位数（默认1保持旧语义；生产模板可配2+，需同时限制每用户占用）.
    worker_concurrency: int = 1
    worker_max_running_per_user: int = 1
    # 单任务最大尝试次数(含首次): 超过则version/job置FAILED, 需owner手动重试
    job_max_attempts: int = 3
    # 重试退避基数秒(指数: base * 2^(attempts-1), 上限1小时)
    job_backoff_base_seconds: int = 5
    # 单文档切块数上限(防坏文档无限切块占用租约/烧embedding预算; 超限任务失败并给可读error)
    worker_max_chunks: int = 5000
    # v1.1: PDF解析隔离进程的硬边界（父进程超时杀子进程；POSIX 子进程另设 CPU/内存 rlimit）.
    pdf_parse_timeout_seconds: int = 30
    pdf_parse_cpu_seconds: int = 30
    pdf_parse_memory_mb: int = 1024
    pdf_max_pages: int = 500
    pdf_max_text_chars: int = 2_000_000
    # FIX-02: 迁移锁等待秒(init-db/API lifespan; 另一副本持锁时等待, 超时fail-fast拒绝带旧schema启动)
    migration_lock_timeout_seconds: int = 60

    # --- WP-06: 查询输入/频率/配额/总时限(成本与滥用边界; 1.0单实例进程内实现) ---
    # 问题最大字符数(超限422, 在调LLM/embedding前拒绝)
    query_max_question_chars: int = 4000
    # 单次查询kb_ids数量上限
    query_max_kb_ids: int = 10
    # 每用户查询频率(次/分钟滑动窗口), 0=不限
    query_rate_per_minute: int = 20
    # 每用户每日查询预算(烧LLM成本的硬顶), 0=不限
    query_daily_budget: int = 500
    # 单次查询端到端总时限秒(含全部图节点; 流式超时以error事件收尾), 0=不限
    query_deadline_seconds: int = 120
    # --- v1.1 持久配额/成本账本 ---
    # 每用户默认的月请求数/token/费用上限（0=不启用对应上限；管理员可逐用户覆盖）.
    query_monthly_budget: int = 0
    query_monthly_tokens_budget: int = 0
    query_monthly_cost_budget_micros: int = 0
    # 全站月费用硬上限（0=不启用）. 微元: 1_000_000 = ¥1.
    global_monthly_cost_budget_micros: int = 0
    # 全站每日费用硬上限（0=不启用）. 对每用户月额度和全站月预算形成更快的熔断.
    global_daily_cost_budget_micros: int = 0
    # 查询级模型并发上限（0=不启用）: 用 MySQL 租约计数, 进程崩溃后租约到期自动释放.
    model_max_concurrent_queries: int = 0
    # 查询开始时预扣的 token/费用预算，结束后按实际用量多退少补；异常时保留预扣防止超支.
    query_reserve_tokens: int = 20000
    query_reserve_cost_micros: int = 500000
    # 模型单价表: {模型名或"*": {"input_micros_per_million": ..., "output_micros_per_million": ...}}
    # 未配置价格时仍记录 token，费用按 0 计；生产 profile 要求显式配置费用上限和价格表.
    usage_price_table_json: str = ""
    # --- v1.1 运维告警（scripts/ops/alert_check.py）---
    ops_backup_dir: str = "backups"
    ops_alert_webhook_url: str = ""
    ops_alert_pending_age_seconds: int = 1800
    ops_alert_failed_jobs_last_hour: int = 5
    ops_alert_disk_percent: int = 85
    ops_alert_backup_max_age_hours: int = 36
    # worker 每轮轮询写 ops:worker:heartbeat；超过该秒数无心跳即告警
    ops_alert_worker_max_age_seconds: int = 120

    # --- 演示语料(20261204: 首启自动灌入golden语料到default库, 让用户上传前就能看到CRAG全过程) ---
    seed_demo: bool = False

    # --- JWT(鉴权; 20261204安全修复: 未配置时API启动即失败, 不再静默回落公开默认密钥) ---
    jwt_secret: str = ""

    # --- 登录/注册限流(20261204, 进程内滑动窗口; 防止公开部署后暴力破解/批量注册) ---
    auth_login_max_fails: int = 5          # 窗口内同一(邮箱,IP)最大失败次数, 超限429
    auth_login_window_seconds: int = 300   # 失败计数窗口秒
    auth_register_max_per_hour: int = 20   # 同一IP每小时最大注册数
    auth_min_password_length: int = 8      # v1.1 新注册/设置密码的最短长度；老账号登录不受影响
    # v1.1 准入模式: open=本地开发兼容的开放注册; invite=必须邀请码; closed=禁止自助注册.
    # production 启动校验拒绝 open；本地默认保持 open，不要求邀请码或额外服务。
    registration_mode: str = "open"
    # MCP接入令牌有效期天(20261206): 登录JWT只活24h, 照原方式配MCP第二天必auth_error; 单独签发长效令牌
    mcp_token_expire_days: int = 90

    # --- LLM 扁平key(chat走litellm/juaiapi, embed/rerank走embedding/siliconflow; 存储类+ModelGateway共用) ---
    litellm_base_url: str = ""
    litellm_api_key: str = ""
    litellm_model: str = "gpt-4o-mini"
    embedding_base_url: str = "https://api.siliconflow.cn/v1"
    embedding_api_key: str = ""
    embedding_model: str = "BAAI/bge-m3"
    embedding_dimensions: int = 1024
    tavily_api_key: str = ""

    # --- LLM purpose路由(阶段2 ModelGateway); 空→回退 openai:{litellm_model} 兼容现有单端点 ---
    chat_generate_model: str = ""   # CRAG生成(强); 配 "provider:model" 启用多模型路由
    chat_fast_model: str = ""       # grade/judge/rewrite(快省)
    chat_reason_model: str = ""     # plan规划(推理)
    # ponytail: 评测独立judge模型(评审P1②) — 必须与generate/fast异模型才有独立效度; 空=judge关闭(评测回退自评口径)
    chat_judge_model: str = ""

    # --- purpose级输出token封顶; 0=不封顶(旧行为) ---
    # ponytail: CRAG回答为短事实+引用, 长输出只在长尾出现, 封顶直接压p95(golden v2实测长尾generate单节点最长12.5s)
    chat_generate_max_tokens: int = 0
    chat_fast_max_tokens: int = 0

    # --- purpose级采样温度(20261208贯通; 默认全0 = 与旧全局固定0行为完全一致) ---
    # 0温度对事实类任务(grade/verify/带引用生成)是正确默认; rewrite/规划类任务需要多样性时调高
    # (如RETRIEVAL_QUERY_REWRITE改写用fast, plan步骤分解用reason)。judge评测链路不接温度(评测必须
    # 确定性, 恒0)。值域0~2, 经ModelGateway构造chat model时生效, 消融后定值。
    chat_temperature_generate: float = 0.0
    chat_temperature_fast: float = 0.0
    chat_temperature_reason: float = 0.0

    # --- Langfuse(LLM trace, 阶段2接ModelGateway); 三key齐全即启用 ---
    langfuse_host: str = ""
    langfuse_public_key: str = ""
    langfuse_secret_key: str = ""

    # --- Redis(记忆模块+缓存系统, 阶段W4) ---
    redis_host: str = "localhost"
    redis_port: int = 6379
    redis_password: str = ""
    redis_db: int = 0  # ponytail: 记忆db0/查询缓存db1/文档缓存db2, 实例级单URL按用途分库

    # --- 查询缓存(评审修复20261126) ---
    # 语义缓存默认关闭: 词袋重叠方案词序/否定词盲("支持X吗"vs"不支持X"误命中实测0.95);
    # 精确缓存不受影响照常生效。确认升级为向量相似度后再开启。
    cache_semantic_enabled: bool = False

    # --- 检索拒答校准(20261126, P1②负样本实测) ---
    # kb模式grade前阈值短路: rerank分数低于此值→直接判无证据降级(不过grader LLM)。
    # 标定: golden 32问top1中位0.927 / 不可答10问中位0.012, 双峰分布0.03~0.8有空隙, 0.30取中点。
    # 0=关闭短路(旧行为)。
    retrieval_min_score: float = 0.30

    # --- hybrid稀疏路权重(20261126扫参后下调) ---
    # RRf扫参(golden v3 62问): sparse权重0.15与纯dense逐位持平; 0.35(旧默认)R@1 -1.6pt;
    # 0.5/0.7 -3.2pt — 单调恶化, 无任何权重赢dense。短文档语料精确token即主题词, dense足够。
    # 默认0.15: 生产≈dense(实证最优), 稀疏路保留应对真实长文档语料; 0=纯dense。
    retrieval_sparse_weight: float = 0.15

    # --- kb模式检索前query预改写(20261127, golden v3量化缺口) ---
    # 口语化问题(62问中12问)首轮检索无法以score>0.30召回证据→被拒答阈值误降级; 根因是口语表达
    # 与文档关键词化表述(术语/专名)向量不匹配。kb模式检索前先经fast模型改写为检索友好表达
    # (口语→关键词化+指代消解), 成本1次fast调用(~1s)。False=关闭(旧行为)。
    retrieval_query_rewrite: bool = True
    # 门控(P1延迟回收): 口语标记/多轮指代才改写, 关键词式(含ASCII精确token)直通跳过。
    # 离线验证golden v4: 跳过23/100且全部为关键词式问(golden上口语问已占多数, 生产kb查询
    # 关键词式占比更高→省得更多)。False=每问都改写(20261127治疗组口径)。
    retrieval_query_rewrite_gate: bool = True

    # --- LLM请求超时(20261127) ---
    # 单次LLM HTTP调用的硬超时(秒): openai SDK默认600s且chat_json有3套兜底方案×max_retries,
    # 端点黑洞(无RST的挂起连接)时单问可挂~30min(20261127实测评测卡死13min+)。120s兜底足够
    # 覆盖正常调用(flash模型p99<30s), 超时走异常路径(自愈重试/评测可疑计数)。
    chat_request_timeout: int = 120

    # --- tool agent model-call cap ---
    # create_agent has no model-call limit by default: a model that keeps asking for tools runs
    # until LangGraph's recursion limit (~2,500 model calls), which then raises GraphRecursionError
    # (HTTP 500 from /query). Applies to the tool agent used by "quick" and "agent" modes; routing
    # or summarization can make separate model calls. Must be at least 1.
    react_agent_max_model_calls: int = Field(default=20, ge=1)

    # --- rerank模型(20261127, P0精排优化A/B) ---
    # SiliconFlow同端点可换: BAAI/bge-reranker-v2-m3(现役) / Qwen/Qwen3-Reranker-0.6B|4B|8B /
    # Pro/BAAI/bge-reranker-v2-m3(独享档, 漂移稳定性待查)。分数分布随模型变 — 换模型必须
    # 重标定 retrieval_min_score 与 rerank_selfheal_min(标定命令: deeprag eval calibrate-rerank)。
    rerank_model: str = "BAAI/bge-reranker-v2-m3"
    # 自愈重试触发线(原硬编码0.30, 与bge-v2-m3分数分布标定; 换模型后随retrieval_min_score一起重标)
    rerank_selfheal_min: float = 0.30
    # 精排后端(20261127 P0): api=SiliconFlow /rerank(默认, 零依赖) | local_onnx=本地int8量化
    # (确定性无跨窗漂移; 需 optional-deps[local-rerank] + scripts/export_reranker_onnx.py 导出权重)
    rerank_backend: str = "api"
    # 双模型集成(20261129, P0 A/B定论的后续): 排序权交给rerank_model(如Qwen4B, 检索增益),
    # 拒答门控交给refuser模型对同批top-N重打分并覆写score(bge负样本近零分=安全资产, A/B实测
    # Qwen单飞会击穿拒答防线18/18→17/18)。True=启用, 代价每问+1次rerank API(~1-3s)。
    rerank_ensemble_refuser: bool = False
    rerank_refuser_model: str = "BAAI/bge-reranker-v2-m3"

    # --- 短期记忆治理(P0, 即插即用) ---
    memory_enabled: bool = True              # 总开关; False=组件直通(不裁剪不摘要, 兼容旧行为)
    memory_max_context_tokens: int = 2000    # 历史占用token预算; 超过才触发摘要+窗口
    memory_keep_recent_turns: int = 4        # 触发压缩时, 近期保留的原文轮数
    memory_enable_summary: bool = True       # 是否启用LLM摘要; False=超预算时仅硬截断(纯窗口)

    # --- 长期记忆(P1, 即插即用) ---
    # 20261126封存决定: 长期记忆链路(P1/P2/P3)代码保留但默认关断 — 从未做过质量A/B(注入的记忆
    # 可能增益也可能污染, 未验证答案也会沉淀), 且与DESIGN.md"长期记忆全砍"章程冲突; 检索/Agent优化
    # 优先, 记忆量化验证与重开列入后续agent/记忆优化阶段。置true可整体重开。
    memory_long_term_enabled: bool = False   # 长期记忆读闭环开关; False=不建agent_memory, _entry_node跳过检索

    # --- 实体记忆 + 写闭环(P2, 即插即用) ---
    memory_auto_write: bool = False          # 写闭环开关; False=不沉淀记忆(query.py跳过writer)
    memory_write_interval: int = 5           # A1 写队列worker轮询间隔秒; 0=不启动worker(仅入队不消费)

    # --- 记忆整合(P3, 即插即用) ---
    memory_consolidate_interval: int = 0     # 后台整合间隔秒; 0=不启用后台定时(API手动触发); 如86400=每日
    memory_dedup_threshold: float = 0.88     # 去重相似度阈值; BGE-M3中文短文本cosine偏低, 0.92过严(实测几乎不触发)
    memory_decay_lambda: float = 0.05        # 时间衰减系数 exp(-λ×天); 0.05≈14天半衰, 大者衰减更快
    memory_max_per_user: int = 0             # E1 单用户记忆上限(0=不限); 超限LRU淘汰(access_count低+老)
    memory_context_max_chars: int = 500      # E3 注入prompt的memory_context最大字符(防token膨胀)

    @property
    def mysql_cfg(self) -> MySQLCfg:
        return MySQLCfg(host=self.mysql_host, port=self.mysql_port,
                        db=self.mysql_database or self.mysql_db,
                        user=self.mysql_user, password=self.mysql_password)

    @property
    def qdrant_cfg(self) -> QdrantCfg:
        return QdrantCfg(host=self.qdrant_host, port=self.qdrant_port, api_key=self.qdrant_api_key,
                         collection_name=self.qdrant_collection_name,
                         vector_size=self.embedding_dimensions)

    @property
    def oss_cfg(self) -> OSSCfg:
        return OSSCfg(endpoint=self.oss_endpoint, bucket=self.oss_bucket,
                      access_key_id=self.oss_access_key_id, access_key_secret=self.oss_access_key_secret)

    @property
    def providers(self) -> dict[str, ProviderCfg]:
        """provider前缀→连接信息. ponytail: 从扁平字段派生(零.env迁移); 加新provider=加env字段+此处映射."""
        return {
            "openai": ProviderCfg(api_key=self.litellm_api_key, base_url=self.litellm_base_url),
            "siliconflow": ProviderCfg(api_key=self.embedding_api_key, base_url=self.embedding_base_url),
        }

    @property
    def langfuse_enabled(self) -> bool:
        return bool(self.langfuse_host and self.langfuse_public_key and self.langfuse_secret_key)

    @property
    def redis_url(self) -> str:
        """Redis连接URL. ponytail: 按用途分库(db0记忆/db1查询缓存/db2文档缓存), 密码可选."""
        auth = f":{self.redis_password}@" if self.redis_password else ""
        return f"redis://{auth}{self.redis_host}:{self.redis_port}"

    @property
    def memory_config(self):
        """短期记忆治理配置(P0). ponytail: 懒导入避免core循环依赖memory."""
        from src.memory.short_term import MemoryConfig
        return MemoryConfig(
            enabled=self.memory_enabled,
            max_context_tokens=self.memory_max_context_tokens,
            keep_recent_turns=self.memory_keep_recent_turns,
            enable_summary=self.memory_enable_summary,
        )


_settings: Settings | None = None


def get_settings() -> Settings:
    """全局 Settings 单例(懒加载). 所有配置经此取, 不再散落 os.getenv。"""
    global _settings
    if _settings is None:
        # ponytail: DEEPRAG_ENV_FILE显式指定env文件(20261206, MCP server从任意目录启动); 先载入os.environ再交给
        # Settings(_env_file=...) — 两条路取同一文件, "环境变量>文件"优先级不变; 未配置时与原行为逐字节一致
        from src.core.env import env_file_path, load_project_env
        load_project_env()
        _settings = Settings(_env_file=env_file_path() or ".env")
    return _settings


if __name__ == "__main__":  # ponytail: 配置加载自检(minimal runnable check)
    s = get_settings()
    assert s.mysql_cfg.port == 3306
    assert s.qdrant_cfg.host  # scheme由QdrantWriter._normalize_host补, settings只载配置
    assert s.litellm_model and s.providers["openai"].base_url
    print(f"settings ok: mysql={s.mysql_cfg.host}:{s.mysql_cfg.port}/{s.mysql_cfg.db} "
          f"qdrant={s.qdrant_cfg.host} llm={s.litellm_model} langfuse={s.langfuse_enabled} "
          f"redis={s.redis_url}")
