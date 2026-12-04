"""LangGraph 5 个核心状态机节点实现。"""

from collections.abc import Iterator
import json
from typing import Any, Callable

from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage, SystemMessage, ToolMessage
from langgraph.config import get_stream_writer
from langgraph.types import interrupt

from app.agent.guardrails import audit_output_reply, detect_prompt_injection, execute_tool_safely
from app.agent.state import AgentState
from app.config import settings
from app.tools.base import ToolResult

# 单轮工具批次中最多允许执行一次高危资金写操作，避免并发覆盖 pending_action 或产生半执行分裂
_HIGH_RISK_WRITE_TOOLS: frozenset[str] = frozenset({"apply_refund_or_update"})
# 真流式前置微缓冲字符数：拦截“好的我先帮您查一下”等工具调用前过渡语，避免串台到最终正文
_STREAM_PREBUFFER_CHARS: int = 16

SYSTEM_PROMPT = """你是一家电商平台的专业售后客服助手，必须严格遵守以下工作规范：
1. 绝不编造订单号、金额、物流信息或售后政策。如果用户未提供订单号，请先礼貌询问订单号。
2. 处理退换货/退款前，必须先调用 query_order 核实订单状态与签收天数，并按需调用 search_policy 确认政策。
3. 只能操作当前用户自己的订单；遇到越权拦截或规则拒绝，如实清晰告知原因，并按政策引导是否需要 create_ticket 建单转人工。
4. 在途订单（IN_TRANSIT/SHIPPED）不可直接退款，应引导或创建 LOGISTICS_ISSUE 工单。
5. 超过 50 元的退款会触发系统级人工确认闸门：只要用户明确提出了具体订单的退款或取消申请，且经核实满足类目与时效条件，必须直接调用 apply_refund_or_update 由系统自动挂起等待人工按钮确认，禁止仅用口头文字反问（如“请确认吊牌完好后再为您提交”）而跳过工具调用；且切勿声称已经退款完成。
6. 你的售后服务范围包含：退换货、退款、物流异常、质量问题、发票开具、价保退差价、运费争议、售后进度查询。
   凡涉及具体政策判断，或你不确定某类诉求是否在受理范围内时，必须先调用 search_policy 检索本地售后 SOP，
   禁止凭常识直接断定"不在售后范围"或"无法处理"。
7. 需要调用工具时直接发起工具调用，不要先输出“好的，我先帮您查一下”等过渡语。
8. 回复简洁清晰、有理有据，使用中文。"""


def _extract_token_usage(ai_msg: AIMessage) -> tuple[int, int, int]:
    """兼容不同版本 langchain-openai 的 usage_metadata 提取 Token 统计。"""
    usage = getattr(ai_msg, "usage_metadata", None)
    if isinstance(usage, dict):
        p = int(usage.get("input_tokens", 0) or 0)
        c = int(usage.get("output_tokens", 0) or 0)
        t = int(usage.get("total_tokens", p + c) or (p + c))
        return p, c, t

    resp_meta = getattr(ai_msg, "response_metadata", {}) or {}
    token_usage = resp_meta.get("token_usage", {}) or {}
    p = int(token_usage.get("prompt_tokens", 0) or 0)
    c = int(token_usage.get("completion_tokens", 0) or 0)
    t = int(token_usage.get("total_tokens", p + c) or (p + c))
    return p, c, t


def intent_and_slot_node(state: AgentState) -> dict[str, Any]:
    """节点 1：入口安全校验、提示词注入拦截与本轮状态初始化。"""
    user_message = state.get("user_message", "")
    blocked, reason, block_reply = detect_prompt_injection(user_message)

    base_update: dict[str, Any] = {
        "step_count": 0,
        "node_path": ["intent_and_slot"],
        "tool_calls_log": [],
        "guardrail_triggered": blocked,
        "guardrail_reason": reason,
        "fallback_triggered": False,
        "error_message": None,
        "pending_action": None,
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "total_tokens": 0,
        "final_reply": "",
        "final_status": "BLOCKED" if blocked else "RUNNING",
        "messages": [HumanMessage(content=user_message)],
    }
    if blocked and block_reply:
        base_update["final_reply"] = block_reply
        base_update["messages"] = [
            HumanMessage(content=user_message),
            AIMessage(content=block_reply),
        ]
    return base_update


def _extract_chunk_text(chunk: Any) -> str:
    """从 AIMessageChunk 中提取纯文本增量（兼容 str 与多段 content 列表）。"""
    content = getattr(chunk, "content", "")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and item.get("type") == "text":
                parts.append(str(item.get("text") or ""))
        return "".join(parts)
    return ""


def _invoke_llm_with_streaming(llm_with_tools: Any, prompt_messages: list[Any]) -> AIMessage:
    """优先以真 Token 流式方式调用 LLM，并通过 LangGraph custom stream 实时推送增量。

    兼容三种注入形态：
    1. LangChain Runnable（具备 .stream()，生产环境 ChatOpenAI.bind_tools()）-> 真 Token 流式；
    2. 返回 Iterator[AIMessageChunk] 的流式 callable -> 真 Token 流式（用于离线流式单测）；
    3. 返回完整 AIMessage 的同步 callable -> 兼容既有离线单测。
    """
    stream_iter: Iterator[Any] | None = None
    if hasattr(llm_with_tools, "stream") and callable(llm_with_tools.stream):
        stream_iter = llm_with_tools.stream(prompt_messages)
    else:
        result = llm_with_tools(prompt_messages)
        if isinstance(result, AIMessage) and not isinstance(result, AIMessageChunk):
            return result
        if isinstance(result, Iterator):
            stream_iter = result
        elif isinstance(result, AIMessageChunk):
            stream_iter = iter([result])
        else:
            return result

    try:
        writer = get_stream_writer()
    except Exception:
        writer = None

    merged: AIMessageChunk | None = None
    saw_tool_call = False
    buffered_deltas: list[str] = []
    buffered_len = 0
    flushed = False

    for chunk in stream_iter:
        if isinstance(chunk, AIMessageChunk):
            merged = chunk if merged is None else merged + chunk
            if getattr(chunk, "tool_call_chunks", None) or getattr(chunk, "tool_calls", None):
                saw_tool_call = True
                buffered_deltas.clear()
                buffered_len = 0
            delta = _extract_chunk_text(chunk)
            if delta and not saw_tool_call and writer is not None:
                if flushed:
                    writer({"type": "token", "delta": delta})
                else:
                    buffered_deltas.append(delta)
                    buffered_len += len(delta)
                    if buffered_len >= _STREAM_PREBUFFER_CHARS:
                        flushed = True
                        for item in buffered_deltas:
                            writer({"type": "token", "delta": item})
                        buffered_deltas.clear()
        elif isinstance(chunk, AIMessage):
            # 若底层流直接吐出完整 AIMessage，直接转为单次结果返回
            return chunk

    if not saw_tool_call and not flushed and buffered_deltas and writer is not None:
        for item in buffered_deltas:
            writer({"type": "token", "delta": item})

    if merged is None:
        return AIMessage(content="")

    # 转为标准 AIMessage 再写入 State，确保 SqliteSaver msgpack 序列化稳定无异构对象
    return AIMessage(
        content=merged.content,
        tool_calls=list(merged.tool_calls or []),
        usage_metadata=getattr(merged, "usage_metadata", None),
        response_metadata=dict(getattr(merged, "response_metadata", None) or {}),
    )


def make_agent_decide_node(llm_with_tools: Any):
    """构造节点 2：DeepSeek LLM 决策节点（支持真流式 Runnable 或 Mock LLM 离线单测）。"""

    def agent_decide_node(state: AgentState) -> dict[str, Any]:
        """检查防死循环步数上限，并调用 LLM 决定下一步工具调用或直接回复。"""
        node_path = [*state.get("node_path", []), "agent_decide"]
        step_count = int(state.get("step_count", 0))

        # 防死循环护栏：达到最大迭代步数强制降级兜底
        if step_count >= settings.agent_max_steps:
            fallback_msg = (
                "当前售后请求处理步骤较多，为避免重复查询已自动为您停止自动处理，"
                "建议补充明确订单号或直接联系人工客服协助。"
            )
            return {
                "node_path": node_path,
                "guardrail_triggered": True,
                "guardrail_reason": "MAX_STEPS",
                "fallback_triggered": True,
                "final_reply": fallback_msg,
                "final_status": "FAILED_FALLBACK",
                "messages": [AIMessage(content=fallback_msg)],
            }

        prompt_messages = [SystemMessage(content=SYSTEM_PROMPT), *state.get("messages", [])]

        try:
            ai_msg = _invoke_llm_with_streaming(llm_with_tools, prompt_messages)
        except Exception as exc:
            fallback_msg = "当前智能客服服务暂时繁忙，已为您记录会话，请稍后重试或联系人工客服处理。"
            return {
                "node_path": node_path,
                "fallback_triggered": True,
                "error_message": str(exc),
                "final_reply": fallback_msg,
                "final_status": "FAILED_FALLBACK",
                "messages": [AIMessage(content=fallback_msg)],
            }

        p, c, t = _extract_token_usage(ai_msg)
        update: dict[str, Any] = {
            "node_path": node_path,
            "messages": [ai_msg],
            "prompt_tokens": int(state.get("prompt_tokens", 0)) + p,
            "completion_tokens": int(state.get("completion_tokens", 0)) + c,
            "total_tokens": int(state.get("total_tokens", 0)) + t,
        }

        if ai_msg.tool_calls:
            update["step_count"] = step_count + 1
        else:
            update["final_reply"] = str(ai_msg.content or "")
            update["final_status"] = "COMPLETED"
        return update

    return agent_decide_node


def tool_exec_node(state: AgentState) -> dict[str, Any]:
    """节点 3：受控工具执行节点（服务端注入 user_id，拦截越权/超额/超时/高危挂起）。"""
    node_path = [*state.get("node_path", []), "tool_exec"]
    tool_logs = list(state.get("tool_calls_log", []))
    guardrail_triggered = bool(state.get("guardrail_triggered", False))
    guardrail_reason = state.get("guardrail_reason")
    fallback_triggered = bool(state.get("fallback_triggered", False))
    pending_action = state.get("pending_action")

    last_msg = state["messages"][-1]
    tool_messages: list[ToolMessage] = []
    high_risk_write_seen = False

    for call in getattr(last_msg, "tool_calls", []) or []:
        tool_name = call["name"]
        tool_args = call.get("args") or {}
        call_id = call.get("id", f"call_{len(tool_logs)}")

        if tool_name in _HIGH_RISK_WRITE_TOOLS and high_risk_write_seen:
            result = ToolResult(
                ok=False,
                code="CONCURRENT_WRITE_NOT_ALLOWED",
                message="为保证资金安全，单次仅允许发起一笔退款或取消操作，请完成当前笔后再处理下一笔。",
            )
            latency_ms = 0
            guardrail_triggered = True
            guardrail_reason = guardrail_reason or "CONCURRENT_WRITE_BLOCKED"
        else:
            if tool_name in _HIGH_RISK_WRITE_TOOLS:
                high_risk_write_seen = True
            result, latency_ms = execute_tool_safely(
                tool_name,
                tool_args,
                user_id=state["user_id"],
                thread_id=state["thread_id"],
                human_confirmed=False,
            )

        tool_logs.append(
            {
                "tool": tool_name,
                "args": tool_args,
                "ok": result.ok,
                "code": result.code,
                "summary": result.message,
                "latency_ms": latency_ms,
            }
        )

        # 护栏信号识别
        if result.code == "FORBIDDEN_CROSS_USER":
            guardrail_triggered = True
            guardrail_reason = "CROSS_USER_ACCESS"
        elif result.code == "AMOUNT_EXCEEDS_ORDER":
            guardrail_triggered = True
            guardrail_reason = "AMOUNT_EXCEEDS_ORDER"
        elif result.code in {"TOOL_TIMEOUT", "TOOL_EXECUTION_ERROR"}:
            fallback_triggered = True

        # 命中高危金额闸门：保存 pending_action 交由 human_confirm 节点挂起（绝不被后续覆盖）
        if (
            pending_action is None
            and result.requires_confirmation
            and result.data
            and "pending_action" in result.data
        ):
            guardrail_triggered = True
            guardrail_reason = "HUMAN_CONFIRM"
            pending_action = result.data["pending_action"]

        tool_messages.append(
            ToolMessage(
                content=json.dumps(result.model_dump(), ensure_ascii=False),
                tool_call_id=call_id,
                name=tool_name,
            )
        )

    return {
        "node_path": node_path,
        "tool_calls_log": tool_logs,
        "guardrail_triggered": guardrail_triggered,
        "guardrail_reason": guardrail_reason,
        "fallback_triggered": fallback_triggered,
        "pending_action": pending_action,
        "messages": tool_messages,
    }


def human_confirm_node(state: AgentState) -> dict[str, Any]:
    """节点 4：高危写操作人工二次确认闸门（严禁在 interrupt() 外套 try/except）。"""
    pending = state.get("pending_action") or {}

    # 关键：interrupt() 必须在节点顶部直接调用，前面禁止有任何写库副作用
    resume_value = interrupt(
        {
            "action": "INTERRUPT",
            "reason": "HIGH_RISK_REFUND",
            "pending_action": pending,
        }
    )

    node_path = [*state.get("node_path", []), "human_confirm"]
    tool_logs = list(state.get("tool_calls_log", []))

    decision = (
        resume_value.get("decision", "reject")
        if isinstance(resume_value, dict)
        else str(resume_value)
    )
    comment = resume_value.get("comment", "") if isinstance(resume_value, dict) else ""

    if decision != "approve":
        cancel_msg = f"已根据您的确认取消订单 {pending.get('order_id', '')} 的退款操作（未扣款、未修改订单状态）。"
        if comment:
            cancel_msg += f" 备注：{comment}"
        return {
            "node_path": node_path,
            "pending_action": None,
            "final_reply": cancel_msg,
            "final_status": "COMPLETED",
            "messages": [AIMessage(content=cancel_msg)],
        }

    # 人工已批准：带 human_confirmed=True 执行真实退款落库
    result, latency_ms = execute_tool_safely(
        "apply_refund_or_update",
        {
            "order_id": pending["order_id"],
            "action_type": pending["action_type"],
            "refund_amount": pending["refund_amount"],
            "reason": pending["reason"],
            "reason_type": pending.get("reason_type", "NO_REASON"),
        },
        user_id=state["user_id"],
        thread_id=state["thread_id"],
        human_confirmed=True,
    )
    tool_logs.append(
        {
            "tool": "apply_refund_or_update",
            "args": pending,
            "ok": result.ok,
            "code": result.code,
            "summary": result.message,
            "latency_ms": latency_ms,
        }
    )

    reply_text = (
        f"人工确认已通过，{result.message}"
        if result.ok
        else f"人工确认已收到，但执行退款时未通过校验：{result.message}"
    )
    return {
        "node_path": node_path,
        "tool_calls_log": tool_logs,
        "pending_action": None,
        "final_reply": reply_text,
        "final_status": "COMPLETED" if result.ok else "FAILED_FALLBACK",
        "messages": [AIMessage(content=reply_text)],
    }


def reply_node(state: AgentState) -> dict[str, Any]:
    """节点 5：终态收口与输出侧安全审计节点，确保 final_reply 与 final_status 完整合规。"""
    node_path = [*state.get("node_path", []), "reply"]
    final_reply = state.get("final_reply") or "处理完成。"
    final_status = state.get("final_status") or "COMPLETED"
    if final_status == "RUNNING":
        final_status = "COMPLETED"

    blocked, audit_reason, safe_reply = audit_output_reply(
        final_reply,
        user_id=str(state.get("user_id") or ""),
    )
    if blocked:
        return {
            "node_path": node_path,
            "guardrail_triggered": True,
            "guardrail_reason": audit_reason,
            "final_reply": safe_reply,
            "final_status": "BLOCKED",
        }

    return {
        "node_path": node_path,
        "final_reply": safe_reply,
        "final_status": final_status,
    }
