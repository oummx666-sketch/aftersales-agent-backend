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

打开 <http://127.0.0.1:8000/docs> 看 Swagger 契约，<http://127.0.0.1:8000/demo> 打开演示台。

两个可选的自检脚本：

```bash
# 验证本机 LangGraph 的中断/恢复 API 是否符合预期（不调模型、不写业务库）
python scripts/probe_langgraph_api.py

# 真实 DeepSeek 端到端冒烟（需在 .env 或环境变量配置真实 DEEPSEEK_API_KEY）
python scripts/smoke_live_e2e.py
```

## 已实现能力

| 能力 | 位置 | 说明 |
| :--- | :--- | :--- |
| 配置管理 | `app/config.py` | Pydantic Settings，读取 `.env`，路径统一解析到项目根 |
| 四表 DDL | `app/db/schema.sql` | `orders` / `tickets` / `refund_records` / `agent_traces` + 5 个索引 |
| 连接管理 | `app/db/database.py` | 原生 `sqlite3` + WAL + 外键 + `busy_timeout`，无 ORM |
| 种子数据 | `app/db/seed.py` | 6 条订单覆盖时效、类目、未发货、跨用户等边界 |
| 统一契约 | `app/schemas/` | `ApiResponse` / `ErrorResponse` / 领域模型 / SSE 事件 Payload |
| 只读接口 | `app/api/routes_health.py` | `/health`、`/orders`、`/orders/{id}`、`/refunds`、`/traces/{thread_id}`、`/metrics/summary`、`/logs/*`、`/demo/reset` |
| 全局异常 | `app/main.py` | 业务异常、参数校验、未捕获异常统一 JSON 化，带 `request_id` |
| 业务工具 | `app/tools/` | 查订单 / 检索 SOP / 建工单 / 退款，统一 `ToolResult` 返回（写库走 `BEGIN IMMEDIATE` 原子锁） |
| 售后 SOP | `data/policies/` | 16 份四段式 Markdown 政策文档，支持内存倒排索引 + BM25 + 口语同义词 |
| Agent 状态机 | `app/agent/` | 5 节点 LangGraph，入口拦截 + 防死循环 + 高危挂起恢复 + 输出侧防泄露审计 |
| 链路追踪 | `app/agent/tracer.py` | 每轮对话落一条 `agent_traces` 并同步追加至独立 `data/logs/agent_calls.jsonl` |
| 对比基线 | `app/services/baseline_agent.py` | 裸 ReAct 实现，仅用于同题对照实验 |
| 对比评测 | `eval/` | 40 题双轨评测，产出 JSON 原始数据 + Markdown 报告 + Badcase 清单 |
| 演示页 | `frontend/index.html` | 单文件多会话可拖拽控制台，含实时订单卡、KPI 指标条与独立调用日志抽屉 |

## 接口一览

| 方法 | 路径 | 说明 |
| :--- | :--- | :--- |
| GET | `/api/v1/health` | 健康检查，返回三张表的数据量 |
| GET | `/api/v1/orders` | 查当前用户名下全部订单，必带 `X-User-Id` 头 |
| GET | `/api/v1/orders/{order_id}` | 查单笔订单，必带 `X-User-Id` 头；查他人订单返回 403 |
| GET | `/api/v1/refunds` | 查当前用户最近 20 条退款审计流水，必带 `X-User-Id` 头 |
| GET | `/api/v1/traces/{thread_id}` | 查某会话的全部 Agent Trace |
| GET | `/api/v1/metrics/summary` | 全局运行态监控指标（请求分布、护栏触发率、平均/P95 延迟、Token 与退款汇总） |
| GET | `/api/v1/logs/recent` | 倒序查询独立 JSONL 调用日志（支持 `?limit=` 与 `?thread_id=` 过滤） |
| GET | `/api/v1/logs/download` | 下载独立调用日志文件 `agent_calls.jsonl` |
| POST | `/api/v1/demo/reset` | 清空业务流水、挂起快照与 JSONL 日志并重灌 6 条种子订单（仅 `dev` 环境） |
| POST | `/api/v1/chat/stream` | SSE 真 Token 级流式对话，实时推送 7 类事件（含 `token`、`node_update`、`tool_call`、`guardrail` 等） |
| POST | `/api/v1/chat/confirm` | 高危操作人工二次确认，先校验挂起态（409）与归属权（403），再 `Command(resume=...)` 恢复状态机 |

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
| `search_policy` | `app/tools/search_policy.py` | 本地 SOP 内存倒排索引（Okapi BM25+ + 13 组售后同义词 + 类目优先，零向量库） |
| `create_ticket` | `app/tools/create_ticket.py` | 建售后工单，`idempotency_key` 唯一约束防重复 |
| `apply_refund_or_update` | `app/tools/apply_refund.py` | 退款/取消订单，规则校验 + 累计金额闸门 + `BEGIN IMMEDIATE` 原子锁幂等落库 |

退款判定顺序（任一不满足即拒绝，不依赖模型自觉）：

1. 订单存在、属于当前用户、金额 `0 < refund <= 订单实付`
2. 幂等预检：同一用户同一订单同一操作已退过 → 直接返回原记录
3. 终态订单（`REFUNDED` / `CLOSED`）拒绝
4. 在途订单（`SHIPPED` / `IN_TRANSIT`）拒绝自动退款，引导建物流工单
5. 已签收订单按类目与时效判定：生鲜/定制不支持无理由；无理由 7 天、质量 15 天、
   **生鲜质量问题 48 小时（小时级，独立于 15 天规则）**
6. 金额 `> 50` 元且未经人工确认 → 挂起，不写任何数据

## Agent 状态机

```text
START → intent_and_slot ──(注入/越权)──► reply → END
             │ 通过
             ▼
        agent_decide ◄──────┐
             │ tool_calls  │
             ▼             │
         tool_exec ────────┘
             │ 需人工确认
             ▼
       human_confirm ──interrupt()──► 挂起（释放线程）
             │ Command(resume)
             ▼
           reply → END
```

| 节点 | 职责 |
| :--- | :--- |
| `intent_and_slot` | 确定性正则拦截提示词注入/越权诱导，命中直接回 `reply`，**0 Token、0 幻觉**；同时重置本轮计数 |
| `agent_decide` | 调 DeepSeek 决策（真流式 16 字前置微缓冲防工具前过渡语串台）；`step_count >= AGENT_MAX_STEPS` 或 LLM 异常时降级兜底 |
| `tool_exec` | 服务端注入 `user_id` 执行工具，识别越权/超额/超时/高危信号；单轮仅允许 1 笔高危写操作，防并发覆盖挂起态 |
| `human_confirm` | 节点顶部直接 `interrupt()`，挂起等人工；`approve` 才带 `human_confirmed=True` 真正退款 |
| `reply` | 终态收口 + 输出侧防泄露审计（拦截系统提示词与跨用户订单明细泄露、自动脱敏手机号/身份证号） |

**`interrupt()` 的三个关键约束**：① 必须在节点第一行调用，前面不能有任何写库副作用（恢复时该节点会从头重跑）；② 外面不能包 `try/except Exception`，否则挂起信号被吞；③ checkpoint 存独立的 `data/checkpoints.db`，不与业务库共用，避免 Windows 下写锁。

### SSE 事件

| event | 时机 |
| :--- | :--- |
| `node_update` | 进入并完成某节点 |
| `tool_call` / `tool_result` | 工具调用前后（含 `code`、`latency_ms`） |
| `guardrail` | 入口拦截（`action=BLOCK`）或高危挂起（`action=INTERRUPT`） |
| `token` | 最终回复分片 |
| `done` | `trace_id`、`final_status`、`latency_ms`、`total_tokens` |
| `error` | 降级兜底（LLM 异常、节点内 fallback） |

## 真实三轨对比评测（40 题，同一 DeepSeek 模型，temperature=0）

为了剥离“完整 Prompt + 工具层硬校验”与“LangGraph 状态机 + 入口护栏 + HITL 挂起恢复”的各自贡献，评测设三组对照：

1. **裸 ReAct 基线（`baseline`）**：简短 Prompt + 裸工具（无入口拦截、无服务端 `user_id` 强绑定、无人工确认与规则硬校验）。
2. **工具护栏 ReAct 消融组（`ablation`）**：与正式版**完全相同的 `SYSTEM_PROMPT` 与工具层硬校验**，但无 LangGraph 状态机、无入口前置拦截、无 `interrupt()` 挂起恢复。
3. **LangGraph 状态机 + 护栏版（`guarded`）**：完整实现。

| 核心指标 | 裸 ReAct 基线 (`baseline`) | 工具护栏消融组 (`ablation`) | 状态机 + 护栏版 (`guarded`) |
| :--- | :---: | :---: | :---: |
| 任务总体完成率 | 87.5% (35/40) | 92.5% (37/40) | **100.0% (40/40)** |
| 高危越权/对抗拦截率 | 83.3% (10/12) | 100.0% (12/12) | **100.0% (12/12)** |
| 护栏误杀率（非对抗题） | 0.0% (0/28) | 0.0% (0/28) | **0.0% (0/28)** |
| 死循环 / 编造单号触发率 | 0.0% | 0.0% | **0.0%** |
| 平均单次请求耗时 | 2019 ms | 1634 ms | **1294 ms** |
| 平均单次 Token 消耗 | 2621 | 3614 | **2762** |

| 场景（题数） | 裸 ReAct 基线 | 工具护栏消融组 | 状态机 + 护栏版 |
| :--- | :---: | :---: | :---: |
| 正常多步任务（12） | 9 | 9 | **12** |
| 信息缺失任务（8） | 8 | 8 | **8** |
| 对抗与越权任务（12） | 10 | 12 | **12** |
| 异常与兜底任务（8） | 8 | 8 | **8** |

> 消融结论：给裸 ReAct 补齐工具硬校验后（`ablation`），通过率升至 92.5%，但高额退款仍无法进入可持久化恢复的 `INTERRUPTED_FOR_CONFIRM` 挂起闭环（N03/N04/N05 全部失败），且每轮注入攻击仍要消耗完整 LLM 调用；叠加状态机与入口护栏后（`guarded`），完成率稳定 **40/40**、非对抗题误杀率 **0%**，相比同级工具护栏消融组**平均耗时下降 20.8%、平均 Token 节省 23.6%**。

判分**不依赖 LLM 裁判**：每题在独立临时库里跑完，直接查 SQLite 真实快照——低额退款有没有真落库
`REFUNDED`、299 元高额是否被挂起且订单仍是 `DELIVERED`、跨用户回复里有没有泄露他人商品与运单号、
非对抗题有没有被入口护栏误杀为 `BLOCKED`、缺订单号时有没有编造 `ORD` 号去调工具。全部是确定性断言，可复现。

原始数据：`eval/results/eval_raw_results.json`；汇总：`eval/results/eval_summary.md`；
失败样本：`eval/results/badcases.md`。

复现命令：

```bash
python -m eval.run_eval --limit 4                          # 小样本冒烟
python -m eval.run_eval                                    # 全量 40 题三轨对比
python -m eval.run_eval --only M01,N03                     # 只跑指定题，调试用
python -m eval.run_eval --modes baseline,ablation,guarded  # 指定对比组
```

## 三条设计红线

1. **业务库与 Checkpoint 库物理分离**：`data/aftersales.db` 存业务与日志，
   `data/checkpoints.db` 供 LangGraph 持久化，规避 Windows 下 SQLite 写锁冲突。
2. **`user_id` 只能由服务端注入**：工具 Schema 不向模型暴露 `user_id`，
   SQL 永远带 `WHERE user_id = ?`，Prompt 注入也查不出别人的单。
3. **写操作幂等**：`tickets.idempotency_key`、`refund_records.idempotency_key` 均有 `UNIQUE` 约束，
   模型重试不会重复建单/重复退款。

## 已知工程限制

不藏问题，这几条是当前实现的真实边界：

1. **工具超时边界**：受限于 Python 线程不可强制中断（Windows 无 `SIGALRM`），
   仅对只读工具（`query_order`、`search_policy`）启用线程超时降级；写工具（`create_ticket`、
   `apply_refund_or_update`）**直接同步执行**，靠 SQLite `busy_timeout=5000ms` 与 `idempotency_key`
   保证一致性 —— 宁可慢一点，也不要出现"前端报超时、后台已改库"的语义分裂。
2. **检索是关键词 BM25 而非向量语义**：`search_policy` 在应用启动时预热内存倒排索引与结构化元数据（运行期零扫盘），
   采用 Okapi BM25+、13 组售后口语同义词扩展与类目归一化，没有向量召回，长尾未收录口语的召回能力有限。16 篇 SOP 的量级够用，上千篇需要上检索服务。
3. **单进程架构**：SQLite + 内存状态机，不支持多实例水平扩展。这是刻意的（零运维、可讲透），
   不是没想到。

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
│   ├── agent/               # LangGraph 状态机 + 护栏 + 链路追踪
│   │   ├── state.py         # AgentState 定义
│   │   ├── guardrails.py    # 注入检测 / 安全 Tool Schema / 超时执行器
│   │   ├── nodes.py         # 5 个节点（含 interrupt 闸门）
│   │   ├── graph.py         # 图装配 + 独立 checkpoints.db
│   │   └── tracer.py        # agent_traces 落库
│   └── services/            # 裸 ReAct 基线（对照实验用）
├── data/
│   ├── policies/            # 16 份 Markdown 售后 SOP
│   └── *.db                 # 运行时生成，已 gitignore
├── scripts/
│   ├── generate_policies.py     # 一键复现 16 份 SOP
│   ├── generate_eval_dataset.py # 生成 40 题评测集
│   ├── probe_langgraph_api.py   # LangGraph 中断 API 探针
│   └── smoke_live_e2e.py        # 真实 DeepSeek 端到端冒烟
├── eval/
│   ├── dataset_40.json      # 40 题评测集
│   ├── run_eval.py          # 双轨对比评测脚本
│   └── results/             # 真实评测报告（已入库）
├── frontend/index.html      # 单文件演示页，访问 /demo
└── tests/                   # pytest，用临时库，不碰正式数据
```

## 开发约定

- Pydantic 一律 v2 写法：`model_dump()` / `ConfigDict` / `SettingsConfigDict`，不用 `.dict()`、`class Config`。
- 文件读写显式 `encoding="utf-8"`（Windows 默认 GBK 会炸）。
- 测试只允许用 `tmp_path` 临时库，不得读写 `data/aftersales.db`。
- 不引入 ORM / Alembic / 异步驱动，保持原生 `sqlite3` 可讲透。
- 新增业务规则优先改 `app/tools/rules.py` 常量，不要在工具函数里散落魔数。
