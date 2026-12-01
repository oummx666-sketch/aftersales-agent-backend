"""电商售后业务规则常量与白名单配置。

所有阈值、白名单、时效都收口在这里。调规则只改本文件常量，不改业务逻辑。
"""

# 允许的工单类型白名单
VALID_ISSUE_TYPES: frozenset[str] = frozenset(
    {"RETURN", "EXCHANGE", "REFUND", "LOGISTICS_ISSUE", "QUALITY_ISSUE", "OTHER"}
)

# 允许的高危写操作类型白名单
VALID_REFUND_ACTIONS: frozenset[str] = frozenset(
    {"FULL_REFUND", "PARTIAL_REFUND", "CANCEL_ORDER"}
)

# 允许的退款原因分类
VALID_REASON_TYPES: frozenset[str] = frozenset(
    {"NO_REASON", "QUALITY_ISSUE", "CANCEL_BEFORE_SHIP", "LOGISTICS_DAMAGE"}
)

# 7 天无理由退货自然日上限
NO_REASON_RETURN_DAYS: int = 7

# 15 天质量问题售后/换货自然日上限
QUALITY_EXCHANGE_DAYS: int = 15

# 不支持 7 天无理由退货的商品类目
NON_NO_REASON_CATEGORIES: frozenset[str] = frozenset({"fresh_food", "customized"})

# 不允许再发起退款的终态订单
TERMINAL_ORDER_STATUSES: frozenset[str] = frozenset({"REFUNDED", "CLOSED"})
