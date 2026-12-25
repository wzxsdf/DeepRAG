-- ponytail: W1最小表结构,MySQL语法

-- 租户与用户
CREATE TABLE IF NOT EXISTS tenants (
    id VARCHAR(50) PRIMARY KEY,
    name VARCHAR(100) NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS users (
    id VARCHAR(50) PRIMARY KEY,
    tenant_id VARCHAR(50),
    email VARCHAR(100) UNIQUE NOT NULL,
    name VARCHAR(100) DEFAULT '',               -- v1.1注册名（旧库由ensure_schema补列）
    password_hash VARCHAR(100) NULL,            -- bcrypt摘要（旧库由ensure_schema补列）
    role VARCHAR(20) NOT NULL DEFAULT 'user',   -- user/admin（v1.1）
    is_active TINYINT(1) NOT NULL DEFAULT 1,    -- 管理员禁用后旧JWT下一请求失效
    token_version INT NOT NULL DEFAULT 0,       -- 改密/重置/禁用时递增，撤销旧会话
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    mcp_token_hash CHAR(64) NULL,        -- MCP接入令牌指纹(20261206): 单活, 重新生成即覆盖=旧令牌立即失效
    mcp_token_expires_at DATETIME NULL,  -- 接入令牌到期时间(UTC)
    FOREIGN KEY (tenant_id) REFERENCES tenants(id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- v1.1 邀请制准入: 库中只存邀请码SHA-256指纹，明文只在创建时显示一次.
CREATE TABLE IF NOT EXISTS invite_codes (
    id VARCHAR(50) PRIMARY KEY,
    code_hash CHAR(64) NOT NULL UNIQUE,
    email VARCHAR(100) NULL,                     -- 非空时只允许该邮箱兑换
    role VARCHAR(20) NOT NULL DEFAULT 'user',
    expires_at DATETIME NOT NULL,
    max_uses INT NOT NULL DEFAULT 1,
    used_count INT NOT NULL DEFAULT 0,
    revoked_at DATETIME NULL,
    created_by VARCHAR(50) NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    INDEX idx_invite_summary (revoked_at, expires_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- v1.1 管理员审计: 只追加；谁在何时对哪个对象执行什么操作（不记录密码/JWT）.
CREATE TABLE IF NOT EXISTS audit_logs (
    id BIGINT AUTO_INCREMENT PRIMARY KEY,
    actor_user_id VARCHAR(50) NOT NULL,
    action VARCHAR(80) NOT NULL,
    target_type VARCHAR(40) NULL,
    target_id VARCHAR(100) NULL,
    details JSON NULL,
    request_id VARCHAR(64) NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    INDEX idx_audit_actor (actor_user_id, created_at),
    INDEX idx_audit_target (target_type, target_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- v1.1 用户配额覆盖: NULL=使用全局默认，管理员可逐项覆盖/清零.
CREATE TABLE IF NOT EXISTS user_quota_overrides (
    user_id VARCHAR(50) PRIMARY KEY,
    updates_per_minute INT NULL,
    daily_queries INT NULL,
    monthly_queries INT NULL,
    monthly_tokens BIGINT NULL,
    monthly_cost_micros BIGINT NULL,
    max_storage_bytes BIGINT NULL,
    max_documents INT NULL,
    max_kbs INT NULL,
    max_pending_jobs INT NULL,
    updated_by VARCHAR(50) NULL,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- v1.1 按用户/用途/模型逐次记录模型用量与估算费用（实际 usage 或标注估算）.
CREATE TABLE IF NOT EXISTS usage_ledger (
    id BIGINT AUTO_INCREMENT PRIMARY KEY,
    request_id VARCHAR(64) NULL,
    user_id VARCHAR(50) NOT NULL,
    purpose VARCHAR(30) NOT NULL,
    model VARCHAR(160) NOT NULL,
    prompt_tokens BIGINT NOT NULL DEFAULT 0,
    completion_tokens BIGINT NOT NULL DEFAULT 0,
    cost_micros BIGINT NOT NULL DEFAULT 0,
    estimated TINYINT(1) NOT NULL DEFAULT 0,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    INDEX idx_usage_user_time (user_id, created_at),
    INDEX idx_usage_request (request_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- v1.1 查询配额/成本预算的持久计数: period_key 如 '20261224'/'202612' 或 'minute:...'.
CREATE TABLE IF NOT EXISTS quota_counters (
    counter_key VARCHAR(191) PRIMARY KEY,
    used_value BIGINT NOT NULL DEFAULT 0,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- v1.1 运维紧急停用开关（迁移006）：管理员 API 可即时切换，无需重启.
CREATE TABLE IF NOT EXISTS ops_switches (
    name VARCHAR(64) PRIMARY KEY,
    enabled TINYINT(1) NOT NULL DEFAULT 0,
    reason VARCHAR(255) NULL,
    updated_by VARCHAR(50) NULL,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- v1.1 查询级模型并发租约（迁移006）：计数串行化 + 到期自动回收.
CREATE TABLE IF NOT EXISTS model_call_leases (
    lease_id VARCHAR(64) PRIMARY KEY,
    user_id VARCHAR(50) NULL,
    kind VARCHAR(20) NOT NULL DEFAULT 'query',
    acquired_at DATETIME NOT NULL,
    expires_at DATETIME NOT NULL,
    INDEX idx_model_lease_expires (expires_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- 知识库
CREATE TABLE IF NOT EXISTS knowledge_bases (
    id VARCHAR(50) PRIMARY KEY,
    tenant_id VARCHAR(50),
    owner_id VARCHAR(50) NULL,             -- P3归属: NULL=公共库(legacy兼容), 非NULL=私有(仅owner可见/可操作)
    name VARCHAR(100) NOT NULL,
    embedding_model VARCHAR(50) DEFAULT 'BGE-M3',
    config_json JSON,
    status VARCHAR(20) DEFAULT 'ACTIVE',  -- ponytail: 生命周期 ACTIVE/DELETING/DELETED, 并发保护
    deleted_at TIMESTAMP NULL,             -- 软删时间(NULL=未删), 列表/检索过滤
    deleted_by VARCHAR(50),                -- 软删操作者user_id(审计)
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (tenant_id) REFERENCES tenants(id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- 文档
CREATE TABLE IF NOT EXISTS documents (
    id VARCHAR(50) PRIMARY KEY,
    kb_id VARCHAR(50),
    title VARCHAR(200) NOT NULL,
    active_version_id VARCHAR(50),
    acl_policy JSON,
    deleted_at TIMESTAMP NULL,   -- ponytail: 软删时间(NULL=未删)
    deleted_by VARCHAR(50),      -- 软删操作者(审计)
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (kb_id) REFERENCES knowledge_bases(id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- 文档版本
CREATE TABLE IF NOT EXISTS document_versions (
    id VARCHAR(50) PRIMARY KEY,
    document_id VARCHAR(50),
    oss_key VARCHAR(500) NOT NULL,
    sha256 VARCHAR(64),
    file_size BIGINT,
    status VARCHAR(20) DEFAULT 'UPLOADED',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (document_id) REFERENCES documents(id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- Chunk元数据
CREATE TABLE IF NOT EXISTS chunks (
    id VARCHAR(50) PRIMARY KEY,
    version_id VARCHAR(50),
    parent_id VARCHAR(50),
    page INTEGER,
    heading_path TEXT,  -- ponytail: MySQL没有数组,用JSON或TEXT
    content_hash VARCHAR(64),
    oss_key TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (version_id) REFERENCES document_versions(id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- 入库任务(WP-03: 独立worker真相源 — attempts/worker_id/lease_expires_at供原子claim与崩溃恢复;
-- next_run_at为退避重试调度时间. 存量库由迁移002补列)
CREATE TABLE IF NOT EXISTS indexing_jobs (
    id VARCHAR(50) PRIMARY KEY,
    version_id VARCHAR(50),
    stage VARCHAR(50) DEFAULT 'PARSING',
    status VARCHAR(20) DEFAULT 'PENDING',
    retry_count INTEGER DEFAULT 0,
    attempts INT NOT NULL DEFAULT 0,
    worker_id VARCHAR(80) NULL,
    lease_expires_at DATETIME NULL,
    next_run_at DATETIME NULL,
    error_msg TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    FOREIGN KEY (version_id) REFERENCES document_versions(id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- 上传票据(WP-02, 20261223): presign绑定user/kb/key/大小, confirm凭票校验(归属/过期/幂等),
-- 不再把裸oss_key当授权凭据. 存量库由迁移001补建(src/storage/migrations.py).
CREATE TABLE IF NOT EXISTS upload_tickets (
    id VARCHAR(50) PRIMARY KEY,
    user_id VARCHAR(50) NOT NULL,
    kb_id VARCHAR(50) NOT NULL,
    title VARCHAR(200) NOT NULL,
    oss_key VARCHAR(500) NOT NULL,
    file_size BIGINT NOT NULL,
    status VARCHAR(20) NOT NULL DEFAULT 'PENDING',  -- PENDING/CONFIRMED/EXPIRED/FAILED
    document_id VARCHAR(50) NULL,                    -- 首次confirm时绑定(幂等回放返回同一结果)
    version_id VARCHAR(50) NULL,
    job_id VARCHAR(50) NULL,
    error_msg TEXT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    expires_at DATETIME NOT NULL,
    confirmed_at DATETIME NULL,
    INDEX idx_ut_user (user_id, status),
    INDEX idx_ut_expires (expires_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- 会话与消息
CREATE TABLE IF NOT EXISTS conversations (
    id VARCHAR(50) PRIMARY KEY,
    user_id VARCHAR(50),
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS messages (
    id VARCHAR(50) PRIMARY KEY,
    conversation_id VARCHAR(50),
    role VARCHAR(20) NOT NULL,
    content TEXT NOT NULL,
    citations JSON,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (conversation_id) REFERENCES conversations(id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- 会话消息(运行时主用表; 20261204自包含化 — 原仅由ConversationRepository.ensure_schema运行时建,
-- 导致本文件作为docker-entrypoint-initdb.d挂载时其上的CREATE INDEX因表不存在而使初始化失败)
CREATE TABLE IF NOT EXISTS conversation_messages (
    id BIGINT AUTO_INCREMENT PRIMARY KEY,
    conversation_id VARCHAR(64) NOT NULL,
    user_id VARCHAR(50) DEFAULT 'default',
    role VARCHAR(16) NOT NULL,
    content TEXT NOT NULL,
    -- WP-05(20261223): assistant回答元数据JSON(source/grounded/citations) — 历史恢复引用卡片; 存量库由迁移003补列
    metadata TEXT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    INDEX idx_conv (conversation_id),
    INDEX idx_user (user_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- 二级索引(架构优化③, 20261129): 所有非PK的WHERE/JOIN列全部无索引=全表扫, 数据量增长后线性劣化。
-- 存量库由 repositories 的 ensure_indexes 幂等补建(SHOW INDEX→CREATE INDEX, MySQL无IF NOT EXISTS);
-- 本文件供全新部署一次到位。
CREATE INDEX idx_kb_owner ON knowledge_bases (owner_id);
CREATE INDEX idx_kb_deleted ON knowledge_bases (deleted_at);
CREATE INDEX idx_doc_kb ON documents (kb_id);
CREATE INDEX idx_doc_deleted ON documents (deleted_at);
CREATE INDEX idx_dv_document ON document_versions (document_id);
CREATE INDEX idx_chunk_version ON chunks (version_id);
CREATE INDEX idx_cm_conv_user ON conversation_messages (conversation_id, user_id);
CREATE INDEX idx_cm_user ON conversation_messages (user_id);
CREATE INDEX idx_conv_user ON conversations (user_id);

-- 查询缓存跨进程世代(FIX-05, 004迁移自建): 世代以DB单行自增为权威 — bump=原子UPDATE,
-- 任何进程读世代都拿新值, 旧世代缓存key自然不可达; Redis只是加速层(挂掉→miss, 不读旧结果).
CREATE TABLE IF NOT EXISTS cache_epochs (
    tenant_id VARCHAR(50) PRIMARY KEY,
    epoch BIGINT NOT NULL DEFAULT 0,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
