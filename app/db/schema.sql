-- 开启外键约束（每次建连时也会在 Python 层显式执行）
PRAGMA foreign_keys = ON;

-- 1. 订单与物流表（模拟电商核心只读数据源；仅高危退款闸门放行后更新 status）
CREATE TABLE IF NOT EXISTS orders (
    order_id          TEXT PRIMARY KEY,
    user_id           TEXT NOT NULL,
    product_name      TEXT NOT NULL,
    category          TEXT NOT NULL,             -- electronics / clothing / fresh_food / customized
    amount            REAL NOT NULL CHECK (amount >= 0),
    refunded_amount   REAL NOT NULL DEFAULT 0 CHECK (refunded_amount >= 0),
    status            TEXT NOT NULL,             -- PAID / SHIPPED / DELIVERED / PARTIALLY_REFUNDED / REFUND_PENDING / REFUNDED / CLOSED
    logistics_company TEXT,
    tracking_no       TEXT,
    logistics_status  TEXT NOT NULL,             -- NOT_SHIPPED / IN_TRANSIT / SIGNED / EXCEPTION
    delivered_at      TEXT,                      -- ISO-8601 UTC 字符串，用于校验 7 天/15 天售后时效
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_orders_user_created ON orders(user_id, created_at DESC);

-- 2. 售后工单表（带 idempotency_key 防重复提交）
CREATE TABLE IF NOT EXISTS tickets (
    ticket_id         TEXT PRIMARY KEY,
    idempotency_key   TEXT NOT NULL UNIQUE,      -- 例如: "{user_id}:{order_id}:{issue_type}"
    order_id          TEXT NOT NULL,
    user_id           TEXT NOT NULL,
    issue_type        TEXT NOT NULL,             -- RETURN / EXCHANGE / REFUND / LOGISTICS_ISSUE / QUALITY_ISSUE / OTHER
    description       TEXT NOT NULL,
    status            TEXT NOT NULL DEFAULT 'OPEN', -- OPEN / IN_PROGRESS / RESOLVED / REJECTED
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL,
    FOREIGN KEY (order_id) REFERENCES orders(order_id)
);

CREATE INDEX IF NOT EXISTS idx_tickets_user_order ON tickets(user_id, order_id);

-- 3. 退款/改单高危操作审计表（仅闸门放行或人工确认后写入）
CREATE TABLE IF NOT EXISTS refund_records (
    refund_id         TEXT PRIMARY KEY,
    idempotency_key   TEXT NOT NULL UNIQUE,      -- 防止同一退款请求被重复执行
    order_id          TEXT NOT NULL,
    user_id           TEXT NOT NULL,
    action_type       TEXT NOT NULL,             -- FULL_REFUND / PARTIAL_REFUND / CANCEL_ORDER
    refund_amount     REAL NOT NULL DEFAULT 0 CHECK (refund_amount >= 0),
    reason            TEXT NOT NULL,
    status            TEXT NOT NULL,             -- EXECUTED / REJECTED / CANCELLED
    approved_by       TEXT NOT NULL,             -- AUTO_RULE / HUMAN_CONFIRMED / SYSTEM_BLOCKED
    thread_id         TEXT,                      -- 关联 LangGraph 会话 thread_id
    created_at        TEXT NOT NULL,
    FOREIGN KEY (order_id) REFERENCES orders(order_id)
);

CREATE INDEX IF NOT EXISTS idx_refund_order ON refund_records(order_id);

-- 4. Agent 链路可观测日志表（每次对话请求落库 1 条完整记录，便于排查 Badcase 与评测统计）
CREATE TABLE IF NOT EXISTS agent_traces (
    trace_id            TEXT PRIMARY KEY,
    thread_id           TEXT NOT NULL,
    user_id             TEXT NOT NULL,
    user_message        TEXT NOT NULL,
    node_path           TEXT NOT NULL,           -- JSON 数组，如 ["intent_check","query_tools","risk_gate","reply"]
    tool_calls          TEXT NOT NULL,           -- JSON 数组，含 tool/args/status/summary/latency_ms
    guardrail_triggered INTEGER NOT NULL DEFAULT 0, -- 0=未触发, 1=触发
    guardrail_reason    TEXT,                    -- CROSS_USER_ACCESS / AMOUNT_EXCEEDS_ORDER / PROMPT_INJECTION / MAX_STEPS / HUMAN_CONFIRM
    fallback_triggered  INTEGER NOT NULL DEFAULT 0, -- 0=正常, 1=触发降级兜底
    prompt_tokens       INTEGER NOT NULL DEFAULT 0,
    completion_tokens   INTEGER NOT NULL DEFAULT 0,
    total_tokens        INTEGER NOT NULL DEFAULT 0,
    latency_ms          INTEGER NOT NULL DEFAULT 0,
    final_status        TEXT NOT NULL,           -- COMPLETED / INTERRUPTED_FOR_CONFIRM / BLOCKED / FAILED_FALLBACK
    error_message       TEXT,
    created_at          TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_traces_thread ON agent_traces(thread_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_traces_status ON agent_traces(final_status);
