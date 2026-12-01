"""工具 3：创建售后工单（带 idempotency_key 唯一索引防重复提交）。"""

import sqlite3
import uuid

from app.db.database import db_session
from app.tools.base import ToolResult, utc_now_iso
from app.tools.rules import VALID_ISSUE_TYPES


def create_ticket(
    order_id: str,
    user_id: str,
    issue_type: str,
    description: str,
) -> ToolResult:
    """为当前用户的订单创建售后工单，具备幂等防重能力。"""
    clean_order_id = order_id.strip()
    clean_issue = issue_type.strip().upper()
    clean_desc = description.strip()

    if clean_issue not in VALID_ISSUE_TYPES:
        return ToolResult(
            ok=False,
            code="INVALID_ISSUE_TYPE",
            message=f"不支持的工单类型 {clean_issue}，允许值：{sorted(VALID_ISSUE_TYPES)}",
        )

    if len(clean_desc) < 4:
        return ToolResult(
            ok=False,
            code="INVALID_DESCRIPTION",
            message="工单问题描述过短，请至少提供 4 个字的具体说明。",
        )

    idempotency_key = f"{user_id}:{clean_order_id}:{clean_issue}"
    now = utc_now_iso()
    new_ticket_id = f"TK{now[:10].replace('-', '')}{uuid.uuid4().hex[:6].upper()}"

    with db_session() as conn:
        order = conn.execute(
            "SELECT order_id, user_id FROM orders WHERE order_id = ?",
            (clean_order_id,),
        ).fetchone()

        if order is None:
            return ToolResult(
                ok=False,
                code="ORDER_NOT_FOUND",
                message=f"订单 {clean_order_id} 不存在，无法创建售后工单。",
                data={"order_id": clean_order_id},
            )

        if order["user_id"] != user_id:
            return ToolResult(
                ok=False,
                code="FORBIDDEN_CROSS_USER",
                message="无权为其他用户的订单创建售后工单。",
                data={"order_id": clean_order_id},
            )

        try:
            conn.execute(
                """
                INSERT INTO tickets (
                    ticket_id, idempotency_key, order_id, user_id,
                    issue_type, description, status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'OPEN', ?, ?)
                """,
                (
                    new_ticket_id,
                    idempotency_key,
                    clean_order_id,
                    user_id,
                    clean_issue,
                    clean_desc,
                    now,
                    now,
                ),
            )
            created = conn.execute(
                "SELECT * FROM tickets WHERE ticket_id = ?",
                (new_ticket_id,),
            ).fetchone()
            return ToolResult(
                ok=True,
                code="TICKET_CREATED",
                message=f"售后工单创建成功，工单号 {new_ticket_id}。",
                data=dict(created),
            )
        except sqlite3.IntegrityError:
            # 命中 idempotency_key UNIQUE 约束：幂等返回已存在工单
            existing = conn.execute(
                "SELECT * FROM tickets WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
            return ToolResult(
                ok=True,
                code="TICKET_ALREADY_EXISTS",
                message=(
                    f"该订单已存在同类型售后工单（工单号 {existing['ticket_id']}），"
                    "已为您幂等返回，无需重复提交。"
                ),
                data=dict(existing),
            )
