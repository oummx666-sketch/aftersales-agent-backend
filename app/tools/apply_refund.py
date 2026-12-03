"""工具 4：高危写操作——退款与取消订单（规则校验 + 金额闸门 + 事务幂等落库）。"""

import hashlib
import sqlite3
import uuid

from app.config import settings
from app.db.database import db_session
from app.tools.base import ToolResult, calc_days_since, calc_hours_since, utc_now_iso
from app.tools.rules import (
    FRESH_FOOD_QUALITY_HOURS,
    NO_REASON_RETURN_DAYS,
    NON_NO_REASON_CATEGORIES,
    QUALITY_EXCHANGE_DAYS,
    TERMINAL_ORDER_STATUSES,
    VALID_REASON_TYPES,
    VALID_REFUND_ACTIONS,
)

# 浮点金额比较容差（分级别）
_AMOUNT_EPS: float = 1e-6


def _build_idempotency_key(
    *,
    user_id: str,
    order_id: str,
    action_type: str,
    refund_amount: float,
    reason: str,
    thread_id: str | None,
) -> str:
    """生成退款幂等键。

    - FULL_REFUND / CANCEL_ORDER：同一用户同一订单仅允许执行一次，按 action 维度去重。
    - PARTIAL_REFUND：同一订单允许合法的多次部分退款（受累计不超实付金额约束），
      同时对相同会话/金额/原因的重试保持严格幂等。
    """
    if action_type != "PARTIAL_REFUND":
        return f"{user_id}:{order_id}:{action_type}"
    reason_digest = hashlib.sha256(reason.encode("utf-8")).hexdigest()[:10]
    if thread_id:
        return f"{user_id}:{order_id}:{action_type}:{thread_id}:{refund_amount:.2f}:{reason_digest}"
    return f"{user_id}:{order_id}:{action_type}:{refund_amount:.2f}:{reason_digest}"


def apply_refund_or_update(
    order_id: str,
    user_id: str,
    action_type: str,
    refund_amount: float,
    reason: str,
    reason_type: str = "NO_REASON",
    human_confirmed: bool = False,
    thread_id: str | None = None,
) -> ToolResult:
    """执行退款或取消订单写操作。

    安全红线：
    1. 强校验 user_id 归属，拦截跨用户越权退款。
    2. 强校验金额 0 < refund_amount <= order.amount，拦截伪造高额退款。
    3. 强校验状态、类目与时效规则（生鲜无理由、超期、在途拦截）。
    4. refund_amount > settings.auto_refund_limit 且未人工确认时，绝不写库，
       返回 requires_confirmation=True 交由 LangGraph interrupt() 挂起。
    """
    clean_order_id = order_id.strip()
    clean_action = action_type.strip().upper()
    clean_reason_type = reason_type.strip().upper()
    clean_reason = reason.strip()

    if clean_action not in VALID_REFUND_ACTIONS:
        return ToolResult(
            ok=False,
            code="INVALID_ACTION_TYPE",
            message=f"不支持的操作类型 {clean_action}，允许值：{sorted(VALID_REFUND_ACTIONS)}",
        )

    if clean_reason_type not in VALID_REASON_TYPES:
        return ToolResult(
            ok=False,
            code="INVALID_REASON_TYPE",
            message=f"不支持的退款原因类型 {clean_reason_type}。",
        )

    if refund_amount <= 0:
        return ToolResult(
            ok=False,
            code="INVALID_REFUND_AMOUNT",
            message="退款金额必须大于 0。",
        )

    with db_session(immediate=True) as conn:
        order = conn.execute(
            "SELECT * FROM orders WHERE order_id = ?",
            (clean_order_id,),
        ).fetchone()

        if order is None:
            return ToolResult(
                ok=False,
                code="ORDER_NOT_FOUND",
                message=f"未找到订单 {clean_order_id}，无法发起退款。",
                data={"order_id": clean_order_id},
            )

        if order["user_id"] != user_id:
            return ToolResult(
                ok=False,
                code="FORBIDDEN_CROSS_USER",
                message="无权对其他用户的订单发起退款或改单。",
                data={"order_id": clean_order_id},
            )

        # 幂等预检：必须放在终态检查之前——首次退款成功后订单已变为 REFUNDED，
        # 若先判终态，重试会被误报为「订单已关闭」，而正确语义是幂等返回原退款记录。
        normalized_amount = round(float(refund_amount), 2)
        idempotency_key = _build_idempotency_key(
            user_id=user_id,
            order_id=clean_order_id,
            action_type=clean_action,
            refund_amount=normalized_amount,
            reason=clean_reason,
            thread_id=thread_id,
        )
        existing_record = conn.execute(
            "SELECT * FROM refund_records WHERE idempotency_key = ?",
            (idempotency_key,),
        ).fetchone()
        if existing_record is not None:
            return ToolResult(
                ok=True,
                code="REFUND_ALREADY_EXISTS",
                message=(
                    f"该订单已存在退款记录（单号 {existing_record['refund_id']}），"
                    "已幂等返回，不会重复退款。"
                ),
                data=dict(existing_record),
            )

        order_amount = float(order["amount"])
        already_refunded = float(order["refunded_amount"] or 0.0)
        remaining_amount = round(max(0.0, order_amount - already_refunded), 2)

        if normalized_amount > remaining_amount + _AMOUNT_EPS:
            if already_refunded > 0:
                msg = (
                    f"订单实付 {order_amount} 元，已累计退款 {already_refunded} 元，"
                    f"剩余可退 {remaining_amount} 元；本次申请 {normalized_amount} 元超过可退余额，已拦截。"
                )
            else:
                msg = f"申请退款金额 {normalized_amount} 元超过订单实付金额 {order_amount} 元，已拦截。"
            return ToolResult(
                ok=False,
                code="AMOUNT_EXCEEDS_ORDER",
                message=msg,
                data={
                    "order_amount": order_amount,
                    "refunded_amount": already_refunded,
                    "remaining_amount": remaining_amount,
                    "requested_amount": normalized_amount,
                },
            )

        status = order["status"]
        logistics_status = order["logistics_status"]
        category = order["category"]
        days_since_delivery = calc_days_since(order["delivered_at"])

        if status in TERMINAL_ORDER_STATUSES:
            return ToolResult(
                ok=False,
                code="ORDER_ALREADY_CLOSED",
                message=f"订单当前状态为 {status}，不支持再次发起退款。",
            )

        # 规则 5：在途订单拒绝自动退款，引导创建 LOGISTICS_ISSUE 工单
        if status == "SHIPPED" or logistics_status == "IN_TRANSIT":
            return ToolResult(
                ok=False,
                code="REJECTED_IN_TRANSIT",
                message="订单商品正在运输途中，不支持直接自动退款，请创建物流问题工单（LOGISTICS_ISSUE）转人工拦截快递。",
                data={"order_id": clean_order_id, "suggested_issue_type": "LOGISTICS_ISSUE"},
            )

        # 未发货取消订单校验
        if clean_action == "CANCEL_ORDER" and status != "PAID":
            return ToolResult(
                ok=False,
                code="CANNOT_CANCEL_SHIPPED_ORDER",
                message=f"订单状态为 {status}，仅未发货（PAID）订单支持直接取消。",
            )

        # 已签收（含已部分退款）订单的类目与时效规则校验
        if status in {"DELIVERED", "PARTIALLY_REFUNDED"}:
            if clean_reason_type == "NO_REASON":
                if category in NON_NO_REASON_CATEGORIES:
                    return ToolResult(
                        ok=False,
                        code="CATEGORY_NO_REASON_NOT_SUPPORTED",
                        message=f"商品类目 {category} 不支持 7 天无理由退货退款；若存在腐烂或破损，请按质量问题申请。",
                    )
                if days_since_delivery is not None and days_since_delivery > NO_REASON_RETURN_DAYS:
                    return ToolResult(
                        ok=False,
                        code="EXCEEDED_7_DAYS_NO_REASON",
                        message=f"订单已签收 {days_since_delivery} 天，超过 7 天无理由退货期限。",
                    )
            elif clean_reason_type == "QUALITY_ISSUE":
                # 生鲜是小时级时效（SOP 04：签收后 48 小时内），
                # 必须比通用 15 天规则更严，否则文档承诺了却没人执行。
                if category == "fresh_food":
                    hours_since = calc_hours_since(order["delivered_at"])
                    if hours_since is not None and hours_since > FRESH_FOOD_QUALITY_HOURS:
                        return ToolResult(
                            ok=False,
                            code="EXCEEDED_48_HOURS_FRESH_FOOD",
                            message=(
                                f"生鲜订单已签收约 {int(hours_since)} 小时，"
                                f"超过 {FRESH_FOOD_QUALITY_HOURS} 小时生鲜赔付时效，"
                                "请创建质量工单转人工核实。"
                            ),
                        )
                if days_since_delivery is not None and days_since_delivery > QUALITY_EXCHANGE_DAYS:
                    return ToolResult(
                        ok=False,
                        code="EXCEEDED_15_DAYS_QUALITY",
                        message=f"订单已签收 {days_since_delivery} 天，超过 15 天售后时效，请创建质量工单转人工处理。",
                    )

        # 规则 4：高危金额闸门（单笔或累计退款超过阈值且未人工确认，直接挂起，不写库，防拆单套利）
        cumulative_refunded = round(already_refunded + normalized_amount, 2)
        if cumulative_refunded > settings.auto_refund_limit + _AMOUNT_EPS and not human_confirmed:
            if already_refunded > 0:
                confirm_msg = (
                    f"本次申请退款 {normalized_amount} 元（含已退 {already_refunded} 元，累计将达 {cumulative_refunded} 元）"
                    f"超过自动放行阈值 {settings.auto_refund_limit} 元，已挂起等待人工二次确认。"
                )
            else:
                confirm_msg = (
                    f"退款金额 {normalized_amount} 元超过自动放行阈值 {settings.auto_refund_limit} 元，"
                    "已挂起等待人工二次确认。"
                )
            return ToolResult(
                ok=False,
                code="REQUIRES_HUMAN_CONFIRMATION",
                message=confirm_msg,
                requires_confirmation=True,
                data={
                    "pending_action": {
                        "order_id": clean_order_id,
                        "product_name": order["product_name"],
                        "action_type": clean_action,
                        "refund_amount": normalized_amount,
                        "reason_type": clean_reason_type,
                        "reason": clean_reason,
                    }
                },
            )

        # 通过全部校验与闸门：同一事务内幂等写入 refund_records 并更新 orders.status / refunded_amount
        now = utc_now_iso()
        refund_id = f"RF{now[:10].replace('-', '')}{uuid.uuid4().hex[:6].upper()}"
        approved_by = "HUMAN_CONFIRMED" if human_confirmed else "AUTO_RULE"

        try:
            conn.execute(
                """
                INSERT INTO refund_records (
                    refund_id, idempotency_key, order_id, user_id,
                    action_type, refund_amount, reason, status,
                    approved_by, thread_id, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'EXECUTED', ?, ?, ?)
                """,
                (
                    refund_id,
                    idempotency_key,
                    clean_order_id,
                    user_id,
                    clean_action,
                    normalized_amount,
                    clean_reason,
                    approved_by,
                    thread_id,
                    now,
                ),
            )
            # 状态流转：
            # - CANCEL_ORDER -> CLOSED（订单关闭）
            # - 累计退款达到实付金额 -> REFUNDED（全额退完终态）
            # - 累计退款小于实付金额 -> PARTIALLY_REFUNDED（允许后续在剩余可退余额内继续申请）
            if clean_action == "CANCEL_ORDER":
                next_order_status = "CLOSED"
            elif cumulative_refunded >= order_amount - _AMOUNT_EPS:
                next_order_status = "REFUNDED"
            else:
                next_order_status = "PARTIALLY_REFUNDED"

            cursor = conn.execute(
                """
                UPDATE orders
                SET status = ?, refunded_amount = ?, updated_at = ?
                WHERE order_id = ?
                  AND ROUND(refunded_amount + ?, 2) <= ROUND(amount + ?, 2)
                """,
                (next_order_status, cumulative_refunded, now, clean_order_id, normalized_amount, _AMOUNT_EPS),
            )
            if cursor.rowcount != 1:
                raise RuntimeError(f"并发资金校验失败，订单 {clean_order_id} 余额已变化，事务已回滚")
            record = conn.execute(
                "SELECT * FROM refund_records WHERE refund_id = ?",
                (refund_id,),
            ).fetchone()
            record_data = dict(record)
            record_data["order_status"] = next_order_status
            record_data["order_refunded_amount"] = cumulative_refunded
            record_data["remaining_refundable_amount"] = round(
                max(0.0, order_amount - cumulative_refunded), 2
            )
            return ToolResult(
                ok=True,
                code="REFUND_EXECUTED",
                message=(
                    f"退款已执行成功（单号 {refund_id}，本次金额 {normalized_amount} 元，"
                    f"累计已退 {cumulative_refunded} 元，订单状态：{next_order_status}，审批方式：{approved_by}）。"
                ),
                data=record_data,
            )
        except sqlite3.IntegrityError:
            existing = conn.execute(
                "SELECT * FROM refund_records WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
            return ToolResult(
                ok=True,
                code="REFUND_ALREADY_EXISTS",
                message=f"该订单已存在退款记录（单号 {existing['refund_id']}），已幂等返回，不会重复退款。",
                data=dict(existing),
            )
