"""LangGraph 状态机 State 定义。"""

from typing import Annotated, Any, TypedDict

from langchain_core.messages import AnyMessage
from langgraph.graph.message import add_messages


class AgentState(TypedDict, total=False):
    """电商售后 Agent 全局流转状态。

    注意：所有字段必须是可 JSON / msgpack 序列化的基础类型或 LangChain Message，
    以确保 SqliteSaver 持久化与 interrupt() 挂起恢复稳定无报错。
    """

    # 会话上下文（由服务端强注入）
    thread_id: str
    user_id: str
    user_message: str

    # 多轮对话消息历史（add_messages 自动追加）
    messages: Annotated[list[AnyMessage], add_messages]

    # 本轮运行控制与追踪字段（每轮新消息进入 intent_and_slot 时重置）
    step_count: int
    node_path: list[str]
    tool_calls_log: list[dict[str, Any]]

    # 护栏与高危确认状态
    guardrail_triggered: bool
    guardrail_reason: str | None
    fallback_triggered: bool
    error_message: str | None
    pending_action: dict[str, Any] | None

    # Token 统计
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int

    # 终态输出
    final_reply: str
    final_status: str
