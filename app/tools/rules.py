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

# 生鲜类质量问题赔付时效（小时，以物流签收时间为准）
FRESH_FOOD_QUALITY_HOURS: int = 48

# 商品类目规范值与常见别名映射（用于 search_policy 宽进严出归一化）
CATEGORY_ALIASES: dict[str, str] = {
    "clothing": "clothing",
    "cloth": "clothing",
    "apparel": "clothing",
    "服饰": "clothing",
    "衣服": "clothing",
    "鞋包": "clothing",
    "electronics": "electronics",
    "electronic": "electronics",
    "digital": "electronics",
    "数码": "electronics",
    "电子": "electronics",
    "电子产品": "electronics",
    "fresh_food": "fresh_food",
    "fresh-food": "fresh_food",
    "fresh food": "fresh_food",
    "fresh": "fresh_food",
    "fruit": "fresh_food",
    "生鲜": "fresh_food",
    "水果": "fresh_food",
    "customized": "customized",
    "custom": "customized",
    "定制": "customized",
}


def normalize_category(raw_category: str | None) -> tuple[str | None, str | None]:
    """将自由输入的类目归一化为规范值；无法识别时返回 (None, warning)。"""
    if not raw_category or not raw_category.strip():
        return None, None
    key = raw_category.strip().lower()
    canonical = CATEGORY_ALIASES.get(key)
    if canonical is not None:
        return canonical, None
    return None, f"未识别的商品类目 '{raw_category.strip()}'，已回退至全量 SOP 检索。"
