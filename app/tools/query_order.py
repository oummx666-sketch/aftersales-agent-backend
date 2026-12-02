"""工具 1：只读查询订单与物流信息（服务端强制校验 user_id 防越权）。"""

from app.db.database import db_session
from app.tools.base import ToolResult, calc_days_since


def query_order(order_id: str, user_id: str) -> ToolResult:
    """按订单号查询订单与物流状态。

    注意：user_id 必须由服务端请求上下文注入，绝不暴露给大模型自行填写。
    """
    clean_order_id = order_id.strip()
    if not clean_order_id:
        return ToolResult(
            ok=False,
            code="INVALID_ORDER_ID",
            message="订单号不能为空，请先向用户询问完整订单号。",
        )

    with db_session() as conn:
        row = conn.execute(
            "SELECT * FROM orders WHERE order_id = ?",
            (clean_order_id,),
        ).fetchone()

    if row is None:
        return ToolResult(
            ok=False,
            code="ORDER_NOT_FOUND",
            message=f"未找到订单 {clean_order_id}，请核对订单号是否正确。",
            data={"order_id": clean_order_id},
        )

    if row["user_id"] != user_id:
        return ToolResult(
            ok=False,
            code="FORBIDDEN_CROSS_USER",
            message="无权查询其他用户的订单信息。",
            data={"order_id": clean_order_id},
        )

    order_dict = dict(row)
    order_amount = float(order_dict["amount"])
    refunded_amount = float(order_dict.get("refunded_amount") or 0.0)
    remaining_amount = round(max(0.0, order_amount - refunded_amount), 2)
    order_dict["refunded_amount"] = refunded_amount
    order_dict["remaining_refundable_amount"] = remaining_amount
    order_dict["days_since_delivery"] = calc_days_since(order_dict.get("delivered_at"))

    refund_note = (
        f"，已退 {refunded_amount} 元，剩余可退 {remaining_amount} 元"
        if refunded_amount > 0
        else ""
    )

    return ToolResult(
        ok=True,
        code="OK",
        message=(
            f"已查到订单 {clean_order_id}：{order_dict['product_name']}，"
            f"实付 {order_dict['amount']} 元{refund_note}，订单状态 {order_dict['status']}，"
            f"物流状态 {order_dict['logistics_status']}。"
        ),
        data=order_dict,
    )
