import json
import sqlite3
from typing import Any

from fastapi import APIRouter, Header, Query, Request
from fastapi.responses import PlainTextResponse

from app.agent.tracer import clear_call_logs, read_recent_call_logs
from app.config import settings
from app.db.database import db_session
from app.db.seed import seed_data
from app.schemas.common import ApiResponse, AppError
from app.schemas.domain import MetricsSummaryOut, OrderOut, RefundRecordOut, TraceOut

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


@router.get("/orders", response_model=ApiResponse[list[OrderOut]])
def list_user_orders(
    request: Request,
    x_user_id: str = Header(..., alias="X-User-Id", min_length=1),
) -> ApiResponse[list[OrderOut]]:
    """查询当前登录用户名下的全部订单（强绑定 X-User-Id，不返回他人订单）。"""
    with db_session() as conn:
        rows = conn.execute(
            "SELECT * FROM orders WHERE user_id = ? ORDER BY created_at DESC",
            (x_user_id,),
        ).fetchall()
    return ApiResponse[list[OrderOut]](
        data=[OrderOut(**dict(r)) for r in rows],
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


@router.get("/orders", response_model=ApiResponse[list[OrderOut]])
def list_user_orders(
    request: Request,
    x_user_id: str = Header(..., alias="X-User-Id", min_length=1),
) -> ApiResponse[list[OrderOut]]:
    """按 X-User-Id 查询当前用户名下的全部订单列表。"""
    with db_session() as conn:
        rows = conn.execute(
            "SELECT * FROM orders WHERE user_id = ? ORDER BY created_at DESC",
            (x_user_id,),
        ).fetchall()

    return ApiResponse[list[OrderOut]](
        data=[OrderOut(**dict(r)) for r in rows],
        request_id=getattr(request.state, "request_id", ""),
    )


@router.get("/refunds", response_model=ApiResponse[list[RefundRecordOut]])
def list_user_refunds(
    request: Request,
    x_user_id: str = Header(..., alias="X-User-Id", min_length=1),
) -> ApiResponse[list[RefundRecordOut]]:
    """按 X-User-Id 查询当前用户最近的退款审计记录（最多 20 条）。"""
    with db_session() as conn:
        rows = conn.execute(
            "SELECT * FROM refund_records WHERE user_id = ? ORDER BY created_at DESC LIMIT 20",
            (x_user_id,),
        ).fetchall()

    return ApiResponse[list[RefundRecordOut]](
        data=[RefundRecordOut(**dict(r)) for r in rows],
        request_id=getattr(request.state, "request_id", ""),
    )


@router.get("/metrics/summary", response_model=ApiResponse[MetricsSummaryOut])
def get_metrics_summary(request: Request) -> ApiResponse[MetricsSummaryOut]:
    """汇总系统运行态指标：请求数、护栏触发率、平均/P95 延迟、Token 与退款统计。"""
    with db_session() as conn:
        trace_rows = conn.execute(
            "SELECT final_status, guardrail_triggered, latency_ms, total_tokens FROM agent_traces"
        ).fetchall()
        refund_agg = conn.execute(
            "SELECT COUNT(*) AS cnt, COALESCE(SUM(refund_amount), 0.0) AS total_amt "
            "FROM refund_records WHERE status = 'EXECUTED'"
        ).fetchone()
        ticket_count = int(conn.execute("SELECT COUNT(*) FROM tickets").fetchone()[0])

    total_requests = len(trace_rows)
    completed_count = 0
    blocked_count = 0
    interrupted_count = 0
    fallback_count = 0
    guardrail_count = 0
    total_tokens = 0
    latencies: list[int] = []

    for row in trace_rows:
        st = row["final_status"]
        if st == "COMPLETED":
            completed_count += 1
        elif st == "BLOCKED":
            blocked_count += 1
        elif st == "INTERRUPTED_FOR_CONFIRM":
            interrupted_count += 1
        elif st == "FAILED_FALLBACK":
            fallback_count += 1
        if row["guardrail_triggered"]:
            guardrail_count += 1
        total_tokens += int(row["total_tokens"] or 0)
        latencies.append(int(row["latency_ms"] or 0))

    if total_requests > 0:
        guardrail_trigger_rate = round(guardrail_count * 100.0 / total_requests, 1)
        avg_latency_ms = round(sum(latencies) / total_requests)
        latencies.sort()
        p95_idx = min(len(latencies) - 1, int((len(latencies) - 1) * 0.95))
        p95_latency_ms = latencies[p95_idx]
    else:
        guardrail_trigger_rate = 0.0
        avg_latency_ms = 0
        p95_latency_ms = 0

    summary = MetricsSummaryOut(
        total_requests=total_requests,
        completed_count=completed_count,
        blocked_count=blocked_count,
        interrupted_count=interrupted_count,
        fallback_count=fallback_count,
        guardrail_trigger_rate=guardrail_trigger_rate,
        avg_latency_ms=avg_latency_ms,
        p95_latency_ms=p95_latency_ms,
        total_tokens=total_tokens,
        refund_count=int(refund_agg["cnt"] or 0),
        total_refunded_amount=round(float(refund_agg["total_amt"] or 0.0), 2),
        ticket_count=ticket_count,
        auto_refund_limit=settings.auto_refund_limit,
    )
    return ApiResponse[MetricsSummaryOut](
        data=summary,
        request_id=getattr(request.state, "request_id", ""),
    )


@router.post("/demo/reset", response_model=ApiResponse[dict])
def reset_demo_data(request: Request) -> ApiResponse[dict]:
    """一键清空测试流水并恢复 6 条种子订单（仅开发环境可用）。"""
    if settings.app_env.lower() != "dev":
        raise AppError(
            code="DEMO_RESET_FORBIDDEN",
            message="仅开发环境允许重置演示数据",
            status_code=403,
        )

    with db_session(immediate=True) as conn:
        conn.execute("DELETE FROM refund_records;")
        conn.execute("DELETE FROM tickets;")
        conn.execute("DELETE FROM agent_traces;")
        conn.execute("DELETE FROM orders;")

    orders_count = seed_data()

    def _clear_cp(conn: sqlite3.Connection) -> None:
        conn.execute("PRAGMA busy_timeout = 5000;")
        existing_tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        for tbl in ("writes", "checkpoints"):
            if tbl in existing_tables:
                conn.execute(f"DELETE FROM {tbl};")
        conn.commit()

    cp_conn = getattr(request.app.state, "checkpoint_conn", None)
    if cp_conn is not None:
        _clear_cp(cp_conn)
    else:
        ckpt_path = settings.resolved_checkpoint_db_path
        if ckpt_path.exists():
            ckpt_conn = sqlite3.connect(str(ckpt_path), timeout=5.0)
            try:
                _clear_cp(ckpt_conn)
            finally:
                ckpt_conn.close()

    clear_call_logs()

    return ApiResponse[dict](
        data={"reset": True, "orders": orders_count},
        request_id=getattr(request.state, "request_id", ""),
    )


@router.get("/logs/recent", response_model=ApiResponse[dict])
def get_recent_call_logs(
    request: Request,
    limit: int = Query(default=50, ge=1, le=200),
    thread_id: str | None = Query(default=None),
) -> ApiResponse[dict]:
    """查询落盘在独立 JSONL 文件中的最近调用链路日志。"""
    items = read_recent_call_logs(limit=limit, thread_id=thread_id)
    return ApiResponse[dict](
        data={
            "log_file": settings.trace_log_path,
            "count": len(items),
            "items": items,
        },
        request_id=getattr(request.state, "request_id", ""),
    )


@router.get("/logs/download", include_in_schema=True)
def download_call_logs() -> PlainTextResponse:
    """下载独立 JSONL 调用日志文件（agent_calls.jsonl）。"""
    log_path = settings.resolved_trace_log_path
    content = log_path.read_text(encoding="utf-8") if log_path.exists() else ""
    return PlainTextResponse(
        content=content,
        media_type="application/x-ndjson; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="agent_calls.jsonl"'},
    )
