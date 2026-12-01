"""第 1 周下半程落地的 4 个真实工具。

约定（红线）：
1. 所有工具的 ``user_id`` 由服务端从请求上下文注入，**绝不出现在 Tool Schema 里**，
   避免大模型被 Prompt 注入诱导越权。
2. 写操作（create_ticket / apply_refund）必须带 ``idempotency_key``，靠 SQLite
   ``UNIQUE`` 约束兜底幂等。
3. 工具只负责「做事」，不做自然语言判断；规则校验放 guardrails，编排放 graph。
"""
