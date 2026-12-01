import json
from typing import Any

from fastapi import APIRouter, Header, Request

from app.db.database import db_session
from app.schemas.common import ApiResponse, AppError
from app.schemas.domain import OrderOut, TraceOut

router = APIRouter(prefix="/api/v1", tags=["system"])


def _loads_json(raw: str | None, default: Any) -> Any:
    """SQLite 里以 TEXT 存 JSON，读出来要兜底解析，避免脏数据把接口打挂。"""
    if not raw:
        return default
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return default


@router.get("/health", response_model=ApiResponse[dict])
def health_check(request: Request) -> ApiResponse[dict]:
    with db_session() as conn:
        order_count = conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
        ticket_count = conn.execute("SELECT COUNT(*) FROM tickets").fetchone()[0]
        trace_count = conn.execute("SELECT COUNT(*) FROM agent_traces").fetchone()[0]
    return ApiResponse[dict](
        data={
            "status": "healthy",
            "orders": order_count,
            "tickets": ticket_count,
            "traces": trace_count,
        },
        request_id=getattr(request.state, "request_id", ""),
    )


@router.get("/orders/{order_id}", response_model=ApiResponse[OrderOut])
def get_order(
    order_id: str,
    request: Request,
    x_user_id: str = Header(..., alias="X-User-Id", min_length=1),
) -> ApiResponse[OrderOut]:
    with db_session() as conn:
        row = conn.execute(
            "SELECT * FROM orders WHERE order_id = ?",
            (order_id,),
        ).fetchone()

    if row is None:
        raise AppError(
            code="ORDER_NOT_FOUND",
            message=f"未找到订单 {order_id}",
            status_code=404,
            detail={"order_id": order_id},
        )

    if row["user_id"] != x_user_id:
        raise AppError(
            code="FORBIDDEN_CROSS_USER",
            message="无权访问其他用户的订单",
            status_code=403,
            detail={"order_id": order_id},
        )

    return ApiResponse[OrderOut](
        data=OrderOut(**dict(row)),
        request_id=getattr(request.state, "request_id", ""),
    )


@router.get("/traces/{thread_id}", response_model=ApiResponse[list[TraceOut]])
def list_traces(thread_id: str, request: Request) -> ApiResponse[list[TraceOut]]:
    with db_session() as conn:
        rows = conn.execute(
            "SELECT * FROM agent_traces WHERE thread_id = ? ORDER BY created_at ASC",
            (thread_id,),
        ).fetchall()

    items = [
        TraceOut(
            trace_id=r["trace_id"],
            thread_id=r["thread_id"],
            user_id=r["user_id"],
            user_message=r["user_message"],
            node_path=_loads_json(r["node_path"], []),
            tool_calls=_loads_json(r["tool_calls"], []),
            guardrail_triggered=bool(r["guardrail_triggered"]),
            guardrail_reason=r["guardrail_reason"],
            fallback_triggered=bool(r["fallback_triggered"]),
            prompt_tokens=r["prompt_tokens"],
            completion_tokens=r["completion_tokens"],
            total_tokens=r["total_tokens"],
            latency_ms=r["latency_ms"],
            final_status=r["final_status"],
            error_message=r["error_message"],
            created_at=r["created_at"],
        )
        for r in rows
    ]
    return ApiResponse[list[TraceOut]](
        data=items,
        request_id=getattr(request.state, "request_id", ""),
    )
