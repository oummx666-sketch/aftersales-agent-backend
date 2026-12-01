# 可控电商售后工单 Agent 后端服务

一个"能真实评测、能被审计、能兜住风险"的电商售后 Agent 后端：FastAPI 提供服务契约，
LangGraph 编排多步工具调用，高危写操作（退款/取消）走人工确认闸门，
每次对话的节点路径、工具调用、护栏触发、Token 消耗全部落库。

技术栈：`Windows + Python 3.10+ + FastAPI + Pydantic v2 + SQLite + LangGraph + DeepSeek`。
零 Celery / Redis / RabbitMQ / Docker，本地单进程即可跑通。

## 快速开始

```bash
# 1. 创建虚拟环境（本项目在 Python 3.12 上验证）
python -m venv .venv
# Windows 激活：.venv\Scripts\activate
# macOS/Linux：source .venv/bin/activate

# 2. 安装依赖
pip install -r requirements.txt

# 3. 复制环境变量模板
copy .env.example .env      # macOS/Linux: cp .env.example .env

# 4. 建表 + 灌入 6 条模拟订单
python -m app.db.seed

# 5. 生成 16 份售后 SOP 文档
python scripts/generate_policies.py

# 6. 跑测试
pytest -v

# 7. 启动服务
uvicorn app.main:app --reload --port 8000
```

打开 <http://127.0.0.1:8000/docs> 看 Swagger 契约。

## 已实现能力

| 能力 | 位置 | 说明 |
| :--- | :--- | :--- |
| 配置管理 | `app/config.py` | Pydantic Settings，读取 `.env`，路径统一解析到项目根 |
| 四表 DDL | `app/db/schema.sql` | `orders` / `tickets` / `refund_records` / `agent_traces` + 5 个索引 |
| 连接管理 | `app/db/database.py` | 原生 `sqlite3` + WAL + 外键 + `busy_timeout`，无 ORM |
| 种子数据 | `app/db/seed.py` | 6 条订单覆盖时效、类目、未发货、跨用户等边界 |
| 统一契约 | `app/schemas/` | `ApiResponse` / `ErrorResponse` / 领域模型 / SSE 事件 Payload |
| 只读接口 | `app/api/routes_health.py` | `/health`、`/orders/{id}`（Header 校验防越权）、`/traces/{thread_id}` |
| 全局异常 | `app/main.py` | 业务异常、参数校验、未捕获异常统一 JSON 化，带 `request_id` |
| 业务工具 | `app/tools/` | 查订单 / 检索 SOP / 建工单 / 退款，统一 `ToolResult` 返回 |
| 售后 SOP | `data/policies/` | 16 份四段式 Markdown 政策文档，供关键词检索 |

## 接口一览

| 方法 | 路径 | 说明 |
| :--- | :--- | :--- |
| GET | `/api/v1/health` | 健康检查，返回三张表的数据量 |
| GET | `/api/v1/orders/{order_id}` | 查订单，必带 `X-User-Id` 头；查他人订单返回 403 |
| GET | `/api/v1/traces/{thread_id}` | 查某会话的全部 Agent Trace |
| POST | `/api/v1/chat/stream` | 规划中：SSE 流式对话（事件协议已锁定） |
| POST | `/api/v1/chat/confirm` | 规划中：高危操作人工确认恢复 |

统一响应：

```json
{ "code": "OK", "message": "success", "data": {}, "request_id": "req_8f9a1b2c" }
```

统一错误（403 越权示例）：

```json
{ "code": "FORBIDDEN_CROSS_USER", "message": "无权访问其他用户的订单",
  "detail": { "order_id": "ORD20261128006" }, "request_id": "req_8f9a1b2c" }
```

## 工具层

4 个工具统一返回 `ToolResult(ok, code, message, data, requires_confirmation)`，
业务规则常量集中在 `app/tools/rules.py`，改阈值不动逻辑。

| 工具 | 文件 | 职责 |
| :--- | :--- | :--- |
| `query_order` | `app/tools/query_order.py` | 只读查订单与物流，强制 `user_id` 归属校验 |
| `search_policy` | `app/tools/search_policy.py` | 本地 SOP 关键词检索（标题加权 + 中文 2-gram + 类目优先，零向量库） |
| `create_ticket` | `app/tools/create_ticket.py` | 建售后工单，`idempotency_key` 唯一约束防重复 |
| `apply_refund_or_update` | `app/tools/apply_refund.py` | 退款/取消订单，规则校验 + 金额闸门 + 事务幂等 |

退款判定顺序（任一不满足即拒绝，不依赖模型自觉）：

1. 订单存在、属于当前用户、金额 `0 < refund <= 订单实付`
2. 幂等预检：同一用户同一订单同一操作已退过 → 直接返回原记录
3. 终态订单（`REFUNDED` / `CLOSED`）拒绝
4. 在途订单（`SHIPPED` / `IN_TRANSIT`）拒绝自动退款，引导建物流工单
5. 已签收订单按类目与时效判定：生鲜/定制不支持无理由；无理由 7 天、质量 15 天
6. 金额 `> 50` 元且未经人工确认 → 挂起，不写任何数据

## 三条设计红线

1. **业务库与 Checkpoint 库物理分离**：`data/aftersales.db` 存业务与日志，
   `data/checkpoints.db` 供 LangGraph 持久化，规避 Windows 下 SQLite 写锁冲突。
2. **`user_id` 只能由服务端注入**：工具 Schema 不向模型暴露 `user_id`，
   SQL 永远带 `WHERE user_id = ?`，Prompt 注入也查不出别人的单。
3. **写操作幂等**：`tickets.idempotency_key`、`refund_records.idempotency_key` 均有 `UNIQUE` 约束，
   模型重试不会重复建单/重复退款。

## 目录结构

```text
aftersales-agent-backend/
├── app/
│   ├── config.py            # Pydantic Settings
│   ├── main.py              # FastAPI 入口 + 全局异常 + request_id 中间件
│   ├── api/                 # 路由层
│   ├── schemas/             # Pydantic 契约（REST + SSE）
│   ├── db/                  # schema.sql / 连接管理 / 种子数据
│   ├── tools/               # 4 个工具 + 业务规则常量 + 统一返回模型
│   ├── agent/               # LangGraph 状态机 + 护栏 + 链路追踪（规划中）
│   └── services/            # 裸 ReAct 基线（规划中）
├── data/
│   ├── policies/            # 16 份 Markdown 售后 SOP
│   └── *.db                 # 运行时生成，已 gitignore
├── scripts/
│   └── generate_policies.py # 一键复现 16 份 SOP
├── frontend/index.html      # 单文件演示页（规划中）
├── eval/                    # 40 题评测集与对比脚本（规划中）
└── tests/                   # pytest，用临时库，不碰正式数据
```

## 开发约定

- Pydantic 一律 v2 写法：`model_dump()` / `ConfigDict` / `SettingsConfigDict`，不用 `.dict()`、`class Config`。
- 文件读写显式 `encoding="utf-8"`（Windows 默认 GBK 会炸）。
- 测试只允许用 `tmp_path` 临时库，不得读写 `data/aftersales.db`。
- 不引入 ORM / Alembic / 异步驱动，保持原生 `sqlite3` 可讲透。
- 新增业务规则优先改 `app/tools/rules.py` 常量，不要在工具函数里散落魔数。
