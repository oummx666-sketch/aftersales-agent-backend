"""Agent 工具统一导出入口。

约定（红线）：
1. 所有工具的 ``user_id`` 由服务端从请求上下文注入，**绝不出现在 Tool Schema 里**，
   避免大模型被 Prompt 注入诱导越权。
2. 写操作（create_ticket / apply_refund）必须带 ``idempotency_key``，靠 SQLite
   ``UNIQUE`` 约束兜底幂等。
3. 工具只负责「做事」，不做自然语言判断；规则校验放 rules，编排放 graph。
"""

from app.tools.apply_refund import apply_refund_or_update
from app.tools.base import ToolResult
from app.tools.create_ticket import create_ticket
from app.tools.query_order import query_order
from app.tools.search_policy import (
    clear_policy_index_cache,
    search_policy,
    warm_policy_index,
)

__all__ = [
    "ToolResult",
    "query_order",
    "search_policy",
    "warm_policy_index",
    "clear_policy_index_cache",
    "create_ticket",
    "apply_refund_or_update",
]
