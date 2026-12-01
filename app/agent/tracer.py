"""Agent 请求链路追踪落库工具（写入 agent_traces 表）。"""

import json
import uuid
from typing import Any

from app.db.database import db_session
from app.tools.base import utc_now_iso


def save_agent_trace(
    *,
    thread_id: str,
    user_id: str,
    user_message: str,
    node_path: list[str],
    tool_calls: list[dict[str, Any]],
    guardrail_triggered: bool,
    guardrail_reason: str | None,
    fallback_triggered: bool,
    prompt_tokens: int,
    completion_tokens: int,
    total_tokens: int,
    latency_ms: int,
    final_status: str,
    error_message: str | None = None,
) -> str:
    """将单次对话或确认恢复的完整执行链路写入 SQLite agent_traces 表。"""
    trace_id = f"tr_{uuid.uuid4().hex[:12]}"
    created_at = utc_now_iso()

    with db_session() as conn:
        conn.execute(
            """
            INSERT INTO agent_traces (
                trace_id, thread_id, user_id, user_message,
                node_path, tool_calls, guardrail_triggered, guardrail_reason,
                fallback_triggered, prompt_tokens, completion_tokens,
                total_tokens, latency_ms, final_status, error_message, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                trace_id,
                thread_id,
                user_id,
                user_message,
                json.dumps(node_path, ensure_ascii=False),
                json.dumps(tool_calls, ensure_ascii=False),
                1 if guardrail_triggered else 0,
                guardrail_reason,
                1 if fallback_triggered else 0,
                prompt_tokens,
                completion_tokens,
                total_tokens,
                latency_ms,
                final_status,
                error_message,
                created_at,
            ),
        )
    return trace_id
