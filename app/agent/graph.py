"""LangGraph 状态机装配、DeepSeek 客户端构建与独立 checkpoints.db 管理。"""

from pathlib import Path
import sqlite3
from typing import Any, Callable

from langchain_core.messages import AIMessage
from langchain_openai import ChatOpenAI
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph

from app.agent.guardrails import get_llm_bound_tools
from app.agent.nodes import (
    human_confirm_node,
    intent_and_slot_node,
    make_agent_decide_node,
    reply_node,
    tool_exec_node,
)
from app.agent.state import AgentState
from app.config import PROJECT_ROOT, settings


def _route_after_intent(state: AgentState) -> str:
    """入口护栏路由：命中拦截直接进 reply，否则进 agent_decide。"""
    if state.get("final_status") == "BLOCKED":
        return "reply"
    return "agent_decide"


def _route_after_decide(state: AgentState) -> str:
    """决策路由：有 tool_calls 进 tool_exec，否则进 reply。"""
    if state.get("final_status") in {"FAILED_FALLBACK", "COMPLETED"}:
        return "reply"
    last_msg = state["messages"][-1]
    if getattr(last_msg, "tool_calls", None):
        return "tool_exec"
    return "reply"


def _route_after_tool(state: AgentState) -> str:
    """工具执行路由：触发人工确认进 human_confirm，否则回 agent_decide。"""
    if state.get("pending_action"):
        return "human_confirm"
    return "agent_decide"


def build_deepseek_llm() -> Any:
    """构建绑定了 4 个安全工具 Schema 的 DeepSeek ChatOpenAI Runnable（支持真流式 .stream() 与 usage 统计）。"""
    llm = ChatOpenAI(
        model=settings.deepseek_model,
        api_key=settings.deepseek_api_key,
        base_url=settings.deepseek_base_url,
        temperature=0.0,
        timeout=30.0,
        max_retries=1,
        stream_usage=True,
    )
    return llm.bind_tools(get_llm_bound_tools())


def create_sqlite_checkpointer(
    checkpoint_db_path: Path | None = None,
) -> tuple[SqliteSaver, sqlite3.Connection]:
    """创建独立 checkpoints.db 的 SqliteSaver（与 aftersales.db 物理分离防锁表）。"""
    if checkpoint_db_path is None:
        raw = Path(settings.checkpoint_db_path)
        checkpoint_db_path = raw if raw.is_absolute() else PROJECT_ROOT / raw
    checkpoint_db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(checkpoint_db_path), timeout=5.0, check_same_thread=False)
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA busy_timeout = 5000;")
    saver = SqliteSaver(conn)
    saver.setup()
    return saver, conn


def build_agent_graph(
    checkpointer: Any,
    llm_caller: Callable[[list[Any]], Any] | Any | None = None,
):
    """编译并返回 5 节点售后 Agent 状态机。"""
    caller = llm_caller or build_deepseek_llm()

    builder = StateGraph(AgentState)
    builder.add_node("intent_and_slot", intent_and_slot_node)
    builder.add_node("agent_decide", make_agent_decide_node(caller))
    builder.add_node("tool_exec", tool_exec_node)
    builder.add_node("human_confirm", human_confirm_node)
    builder.add_node("reply", reply_node)

    builder.add_edge(START, "intent_and_slot")
    builder.add_conditional_edges(
        "intent_and_slot",
        _route_after_intent,
        {"reply": "reply", "agent_decide": "agent_decide"},
    )
    builder.add_conditional_edges(
        "agent_decide",
        _route_after_decide,
        {"tool_exec": "tool_exec", "reply": "reply"},
    )
    builder.add_conditional_edges(
        "tool_exec",
        _route_after_tool,
        {"human_confirm": "human_confirm", "agent_decide": "agent_decide"},
    )
    builder.add_edge("human_confirm", "reply")
    builder.add_edge("reply", END)

    return builder.compile(checkpointer=checkpointer)
