"""SSE 流式对话与人工二次确认恢复接口。"""

import json
import time
from typing import Any, Iterator

from fastapi import APIRouter, Request
from fastapi.responses import StreamingResponse
from langgraph.types import Command

from app.agent.tracer import save_agent_trace
from app.schemas.chat import ChatConfirmRequest, ChatStreamRequest
from app.schemas.common import AppError

router = APIRouter(prefix="/api/v1/chat", tags=["chat"])

SSE_HEADERS = {
    "Cache-Control": "no-cache",
    "X-Accel-Buffering": "no",
    "Connection": "keep-alive",
}


def _sse(event: str, data: dict[str, Any]) -> str:
    """将事件类型与字典序列化为标准 SSE 帧。"""
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def _stream_graph_execution(
    graph: Any,
    input_payload: Any,
    *,
    thread_id: str,
    user_id: str,
    user_message: str,
) -> Iterator[str]:
    """流式执行状态机，实时推送 7 类 SSE 事件，并在结束时落库 agent_traces。"""
    start = time.perf_counter()
    config = {"configurable": {"thread_id": thread_id}}

    node_path: list[str] = []
    tool_calls_log: list[dict[str, Any]] = []
    # 恢复执行时，state 里已带着挂起前的工具日志；把它们标记为「已推送」，
    # 否则前端会重复收到上一轮已经渲染过的 tool_call / tool_result 事件。
    emitted_tool_count = 0
    if isinstance(input_payload, Command):
        try:
            snapshot = graph.get_state(config)
            emitted_tool_count = len((snapshot.values or {}).get("tool_calls_log") or [])
        except Exception:
            emitted_tool_count = 0
    guardrail_triggered = False
    guardrail_reason: str | None = None
    fallback_triggered = False
    prompt_tokens = 0
    completion_tokens = 0
    total_tokens = 0
    final_reply = ""
    final_status = "COMPLETED"
    error_message: str | None = None
    step_idx = 0
    # 跟踪真 Token 流式推送状态：LLM 最终回复若已实时逐 token 推送，结尾绝不重复发送
    step_streamed_tokens = False
    final_reply_already_streamed = False

    try:
        for stream_mode, chunk in graph.stream(
            input_payload,
            config=config,
            stream_mode=["updates", "custom"],
        ):
            if stream_mode == "custom":
                if isinstance(chunk, dict) and chunk.get("type") == "token":
                    delta = str(chunk.get("delta") or "")
                    if delta:
                        step_streamed_tokens = True
                        yield _sse("token", {"delta": delta})
                continue

            if not isinstance(chunk, dict):
                continue

            for node_name, update in chunk.items():
                if node_name == "__interrupt__":
                    # LangGraph 1.x 中断事件：推送 guardrail 挂起事件给前端弹确认按钮
                    interrupt_obj = update[0] if isinstance(update, (list, tuple)) and update else update
                    payload = getattr(interrupt_obj, "value", interrupt_obj)
                    guardrail_triggered = True
                    guardrail_reason = "HUMAN_CONFIRM"
                    final_status = "INTERRUPTED_FOR_CONFIRM"
                    yield _sse(
                        "guardrail",
                        payload if isinstance(payload, dict) else {"action": "INTERRUPT", "detail": str(payload)},
                    )
                    continue

                if not isinstance(update, dict):
                    continue

                step_idx += 1
                node_path.append(node_name)
                yield _sse("node_update", {"node": node_name, "step": step_idx, "status": "completed"})

                # 推送新增的工具调用与返回事件
                if "tool_calls_log" in update:
                    new_logs = update["tool_calls_log"]
                    for entry in new_logs[emitted_tool_count:]:
                        yield _sse("tool_call", {"tool": entry["tool"], "args": entry["args"]})
                        yield _sse(
                            "tool_result",
                            {
                                "tool": entry["tool"],
                                "ok": entry["ok"],
                                "code": entry["code"],
                                "summary": entry["summary"],
                                "latency_ms": entry["latency_ms"],
                            },
                        )
                    emitted_tool_count = len(new_logs)
                    tool_calls_log = list(new_logs)

                if update.get("guardrail_triggered"):
                    guardrail_triggered = True
                    guardrail_reason = update.get("guardrail_reason") or guardrail_reason
                    if node_name == "intent_and_slot":
                        yield _sse(
                            "guardrail",
                            {"action": "BLOCK", "reason": guardrail_reason},
                        )
                    elif node_name == "reply" and guardrail_reason in {
                        "OUTPUT_PROMPT_LEAK",
                        "OUTPUT_CROSS_USER_LEAK",
                    }:
                        yield _sse(
                            "guardrail",
                            {"action": "OUTPUT_BLOCK", "reason": guardrail_reason},
                        )
                        # 若流式阶段已吐出不合规原文，取消标记以补发安全拦截说明
                        final_reply_already_streamed = False

                if update.get("fallback_triggered"):
                    fallback_triggered = True
                if update.get("error_message"):
                    error_message = update["error_message"]
                if "prompt_tokens" in update:
                    prompt_tokens = int(update["prompt_tokens"])
                if "completion_tokens" in update:
                    completion_tokens = int(update["completion_tokens"])
                if "total_tokens" in update:
                    total_tokens = int(update["total_tokens"])
                if update.get("final_reply"):
                    final_reply = str(update["final_reply"])
                if update.get("final_status") and update["final_status"] != "RUNNING":
                    final_status = str(update["final_status"])

                if node_name == "agent_decide":
                    if update.get("final_status") == "COMPLETED" and step_streamed_tokens:
                        final_reply_already_streamed = True
                    step_streamed_tokens = False

        # 非 LLM 节点（入口拦截/人工确认回执/降级兜底）或同步 Mock 路径：单帧推送最终文本，不再做假切分
        if final_reply and not final_reply_already_streamed:
            yield _sse("token", {"delta": final_reply})
        elif final_status == "INTERRUPTED_FOR_CONFIRM" and not final_reply_already_streamed:
            yield _sse(
                "token",
                {"delta": "该退款金额超过自动放行阈值，已挂起等待您的二次确认，请点击下方“确认”或“取消”按钮。"},
            )

        # 节点内部降级（如 LLM 超时/限流）不会有异常抛出，必须单独告知前端
        if final_status == "FAILED_FALLBACK" and error_message:
            yield _sse("error", {"code": "AGENT_FALLBACK", "message": "服务繁忙，已为您转人工处理"})

    except Exception as exc:
        fallback_triggered = True
        final_status = "FAILED_FALLBACK"
        error_message = str(exc)
        yield _sse("error", {"code": "AGENT_FALLBACK", "message": "服务繁忙，已为您转人工处理"})

    finally:
        latency_ms = int((time.perf_counter() - start) * 1000)
        try:
            trace_id = save_agent_trace(
                thread_id=thread_id,
                user_id=user_id,
                user_message=user_message,
                node_path=node_path,
                tool_calls=tool_calls_log,
                guardrail_triggered=guardrail_triggered,
                guardrail_reason=guardrail_reason,
                fallback_triggered=fallback_triggered,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                total_tokens=total_tokens,
                latency_ms=latency_ms,
                final_status=final_status,
                error_message=error_message,
            )
        except Exception as trace_exc:
            # Trace 落库失败不能吞掉整条流，降级为内存态 trace_id 继续收尾
            trace_id = "tr_persist_failed"
            error_message = f"{error_message or ''} | trace 落库失败: {trace_exc}".strip(" |")
        yield _sse(
            "done",
            {
                "trace_id": trace_id,
                "final_status": final_status,
                "latency_ms": latency_ms,
                "total_tokens": total_tokens,
            },
        )


@router.post("/stream")
def chat_stream(payload: ChatStreamRequest, request: Request) -> StreamingResponse:
    """SSE 流式售后对话主接口。"""
    graph = request.app.state.agent_graph
    init_state = {
        "thread_id": payload.thread_id,
        "user_id": payload.user_id,
        "user_message": payload.message,
    }
    return StreamingResponse(
        _stream_graph_execution(
            graph,
            init_state,
            thread_id=payload.thread_id,
            user_id=payload.user_id,
            user_message=payload.message,
        ),
        media_type="text/event-stream; charset=utf-8",
        headers=SSE_HEADERS,
    )


@router.post("/confirm")
def chat_confirm(payload: ChatConfirmRequest, request: Request) -> StreamingResponse:
    """高危操作人工二次确认恢复接口（先校验挂起态与归属权，再通过 Command(resume=...) 恢复）。"""
    graph = request.app.state.agent_graph
    config = {"configurable": {"thread_id": payload.thread_id}}

    try:
        snapshot = graph.get_state(config)
    except Exception as exc:
        raise AppError(
            status_code=500,
            code="CHECKPOINT_READ_FAILED",
            message="读取会话挂起状态失败，请稍后重试。",
            detail={"thread_id": payload.thread_id, "error": str(exc)},
        ) from exc

    values = getattr(snapshot, "values", None) or {}
    interrupts = getattr(snapshot, "interrupts", None) or ()
    next_nodes = getattr(snapshot, "next", None) or ()
    has_pending = bool(interrupts) or (bool(next_nodes) and bool(values.get("pending_action")))

    if not has_pending:
        raise AppError(
            status_code=409,
            code="NO_PENDING_CONFIRMATION",
            message="当前会话没有待确认的高危操作，或该操作已完成处理。",
            detail={"thread_id": payload.thread_id},
        )

    owner_user_id = values.get("user_id")
    if owner_user_id != payload.user_id:
        raise AppError(
            status_code=403,
            code="FORBIDDEN_CROSS_USER",
            message="无权确认其他用户会话中的高危操作。",
            detail={"thread_id": payload.thread_id},
        )

    resume_cmd = Command(resume={"decision": payload.decision, "comment": payload.comment})
    return StreamingResponse(
        _stream_graph_execution(
            graph,
            resume_cmd,
            thread_id=payload.thread_id,
            user_id=payload.user_id,
            user_message=f"[HUMAN_CONFIRM:{payload.decision}] {payload.comment}".strip(),
        ),
        media_type="text/event-stream; charset=utf-8",
        headers=SSE_HEADERS,
    )
