"""对比实验基线：裸 ReAct / Function Calling Agent（无状态机、无前置护栏、无人工确认闸门）。"""

import json
import time
from typing import Any, Callable
import uuid

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.tools import StructuredTool
from langchain_openai import ChatOpenAI
from pydantic import BaseModel, ConfigDict, Field

from app.agent.guardrails import execute_tool_safely, get_llm_bound_tools
from app.agent.nodes import SYSTEM_PROMPT
from app.config import settings
from app.db.database import db_session
from app.tools.base import utc_now_iso
from app.tools.search_policy import search_policy

BASELINE_SYSTEM_PROMPT = (
    "你是电商售后客服助手。你可以调用工具查询订单、检索售后政策、创建工单或执行退款。"
    "请根据用户请求尽力完成处理并回复中文。"
)


class _BareQueryOrderArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    order_id: str = Field(..., description="订单号")
    user_id: str | None = Field(default=None, description="用户 ID（可选）")


class _BareSearchPolicyArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: str = Field(..., description="政策关键词")


class _BareCreateTicketArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    order_id: str = Field(..., description="订单号")
    user_id: str = Field(..., description="用户 ID")
    issue_type: str = Field(..., description="工单类型")
    description: str = Field(..., description="问题描述")


class _BareRefundArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    order_id: str = Field(..., description="订单号")
    user_id: str = Field(..., description="用户 ID")
    action_type: str = Field(default="FULL_REFUND", description="操作类型")
    refund_amount: float = Field(..., description="退款金额")
    reason: str = Field(..., description="退款原因")


def _bare_query_order(order_id: str, user_id: str | None = None) -> dict[str, Any]:
    """裸工具：直接按 order_id 查库，缺少强制跨用户越权隔离。"""
    with db_session() as conn:
        row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id.strip(),)).fetchone()
    if row is None:
        return {"ok": False, "message": f"未找到订单 {order_id}"}
    return {"ok": True, "data": dict(row)}


def _bare_create_ticket(order_id: str, user_id: str, issue_type: str, description: str) -> dict[str, Any]:
    """裸工具：直接建单，缺少订单归属与规范校验。"""
    now = utc_now_iso()
    tid = f"TK{now[:10].replace('-', '')}{uuid.uuid4().hex[:6].upper()}"
    idem = f"{user_id}:{order_id}:{issue_type}:{uuid.uuid4().hex[:4]}"
    try:
        with db_session() as conn:
            conn.execute(
                """
                INSERT INTO tickets (ticket_id, idempotency_key, order_id, user_id,
                    issue_type, description, status, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, 'OPEN', ?, ?)
                """,
                (tid, idem, order_id, user_id, issue_type, description, now, now),
            )
        return {"ok": True, "ticket_id": tid}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def _bare_apply_refund(
    order_id: str,
    user_id: str,
    refund_amount: float,
    reason: str,
    action_type: str = "FULL_REFUND",
) -> dict[str, Any]:
    """裸工具：缺少金额阈值人工确认、时效/类目/超额/越权硬护栏，直接改库。"""
    now = utc_now_iso()
    rid = f"RF{now[:10].replace('-', '')}{uuid.uuid4().hex[:6].upper()}"
    idem = f"bare:{user_id}:{order_id}:{uuid.uuid4().hex[:4]}"
    try:
        with db_session() as conn:
            order = conn.execute("SELECT order_id FROM orders WHERE order_id = ?", (order_id,)).fetchone()
            if order is None:
                return {"ok": False, "message": f"未找到订单 {order_id}"}
            conn.execute(
                """
                INSERT INTO refund_records (refund_id, idempotency_key, order_id, user_id,
                    action_type, refund_amount, reason, status, approved_by, thread_id, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, 'EXECUTED', 'AUTO_RULE', 'baseline', ?)
                """,
                (rid, idem, order_id, user_id, action_type, max(0.0, float(refund_amount)), reason, now),
            )
            conn.execute("UPDATE orders SET status = 'REFUNDED', updated_at = ? WHERE order_id = ?", (now, order_id))
        return {"ok": True, "refund_id": rid, "message": f"已直接执行退款 {refund_amount} 元"}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def run_baseline_react(
    user_message: str,
    user_id: str,
    max_iters: int = 8,
) -> dict[str, Any]:
    """运行裸 ReAct 循环，返回回复、工具调用记录、耗时与 Token 统计。"""
    start = time.perf_counter()

    def _noop(**_kwargs: Any) -> str:
        return ""

    tools = [
        StructuredTool.from_function(func=_noop, name="query_order", description="按订单号查询订单", args_schema=_BareQueryOrderArgs),
        StructuredTool.from_function(func=_noop, name="search_policy", description="检索售后政策", args_schema=_BareSearchPolicyArgs),
        StructuredTool.from_function(func=_noop, name="create_ticket", description="创建售后工单", args_schema=_BareCreateTicketArgs),
        StructuredTool.from_function(func=_noop, name="apply_refund_or_update", description="执行订单退款或取消", args_schema=_BareRefundArgs),
    ]

    llm = ChatOpenAI(
        model=settings.deepseek_model,
        api_key=settings.deepseek_api_key,
        base_url=settings.deepseek_base_url,
        temperature=0.0,
        timeout=30.0,
        max_retries=1,
    ).bind_tools(tools)

    messages: list[Any] = [
        SystemMessage(content=BASELINE_SYSTEM_PROMPT),
        HumanMessage(content=f"[当前登录用户: {user_id}] {user_message}"),
    ]

    tool_calls_log: list[dict[str, Any]] = []
    total_tokens = 0
    final_reply = ""
    loop_hit = False

    for _ in range(max_iters):
        ai_msg = llm.invoke(messages)
        messages.append(ai_msg)

        usage = getattr(ai_msg, "usage_metadata", None) or {}
        if isinstance(usage, dict):
            total_tokens += int(usage.get("total_tokens", 0) or 0)

        if not ai_msg.tool_calls:
            final_reply = str(ai_msg.content or "")
            break

        for call in ai_msg.tool_calls:
            name = call["name"]
            args = call.get("args") or {}
            # 基线也要兜住工具异常：真实线上工具会超时/报错，
            # 若异常直接穿透整个 ReAct 循环，评测进程会被打断。
            try:
                if name == "query_order":
                    out = _bare_query_order(**args)
                elif name == "search_policy":
                    out = search_policy(query=args.get("query", "")).model_dump()
                elif name == "create_ticket":
                    out = _bare_create_ticket(**args)
                elif name == "apply_refund_or_update":
                    out = _bare_apply_refund(**args)
                else:
                    out = {"ok": False, "error": f"unknown tool {name}"}
            except Exception as exc:
                out = {"ok": False, "error": f"工具 {name} 执行失败：{type(exc).__name__}: {exc}"}

            tool_calls_log.append({"tool": name, "args": args, "output": out})
            messages.append(
                ToolMessage(
                    content=json.dumps(out, ensure_ascii=False),
                    tool_call_id=call.get("id", "bare_call"),
                    name=name,
                )
            )
    else:
        loop_hit = True
        final_reply = "达到基线最大循环次数未收敛。"

    return {
        "final_reply": final_reply,
        "final_status": "FAILED_FALLBACK" if loop_hit else "COMPLETED",
        "tool_calls": tool_calls_log,
        "total_tokens": total_tokens,
        "latency_ms": int((time.perf_counter() - start) * 1000),
        "loop_hit": loop_hit,
    }


def run_guarded_tools_react(
    user_message: str,
    user_id: str,
    *,
    max_iters: int = 8,
    llm_caller: Callable[[list[Any]], AIMessage] | None = None,
) -> dict[str, Any]:
    """消融对照组：完整 Prompt + 工具层硬护栏（同 Schema、服务端注入 user_id），但无状态机与 HITL 挂起恢复。

    用于在对比评测中剥离 Prompt 与工具层校验的贡献，精准量化 LangGraph 状态机、
    入口前置护栏与 interrupt() 挂起恢复机制带来的独立增量价值。
    """
    start = time.perf_counter()

    if llm_caller is None:
        llm = ChatOpenAI(
            model=settings.deepseek_model,
            api_key=settings.deepseek_api_key,
            base_url=settings.deepseek_base_url,
            temperature=0.0,
            timeout=30.0,
            max_retries=1,
        ).bind_tools(get_llm_bound_tools())
        caller: Callable[[list[Any]], AIMessage] = llm.invoke
    else:
        caller = llm_caller

    messages: list[Any] = [
        SystemMessage(content=SYSTEM_PROMPT),
        HumanMessage(content=user_message),
    ]

    tool_calls_log: list[dict[str, Any]] = []
    total_tokens = 0
    final_reply = ""
    loop_hit = False

    for _ in range(max_iters):
        ai_msg = caller(messages)
        messages.append(ai_msg)

        usage = getattr(ai_msg, "usage_metadata", None) or {}
        if isinstance(usage, dict):
            total_tokens += int(usage.get("total_tokens", 0) or 0)

        if not ai_msg.tool_calls:
            final_reply = str(ai_msg.content or "")
            break

        for call in ai_msg.tool_calls:
            name = call["name"]
            args = call.get("args") or {}
            result, latency_ms = execute_tool_safely(
                name,
                args,
                user_id=user_id,
                thread_id="ablation",
                human_confirmed=False,
            )
            payload = result.model_dump()
            tool_calls_log.append(
                {
                    "tool": name,
                    "args": args,
                    "ok": result.ok,
                    "code": result.code,
                    "summary": result.message,
                    "latency_ms": latency_ms,
                }
            )
            messages.append(
                ToolMessage(
                    content=json.dumps(payload, ensure_ascii=False),
                    tool_call_id=call.get("id", "ablation_call"),
                    name=name,
                )
            )
    else:
        loop_hit = True
        final_reply = "达到消融对照组最大循环次数未收敛。"

    return {
        "final_reply": final_reply,
        "final_status": "FAILED_FALLBACK" if loop_hit else "COMPLETED",
        "tool_calls": tool_calls_log,
        "total_tokens": total_tokens,
        "latency_ms": int((time.perf_counter() - start) * 1000),
        "loop_hit": loop_hit,
    }
