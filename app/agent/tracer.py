"""Agent 请求链路追踪落库工具（同步写入 SQLite agent_traces 表与独立 JSONL 调用日志文件）。"""

import json
import threading
import uuid
from typing import Any

from app.config import settings
from app.db.database import db_session
from app.tools.base import utc_now_iso

_LOG_WRITE_LOCK = threading.Lock()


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

    node_path_json = json.dumps(node_path, ensure_ascii=False)
    tool_calls_json = json.dumps(tool_calls, ensure_ascii=False)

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
                node_path_json,
                tool_calls_json,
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

    log_record = {
        "trace_id": trace_id,
        "created_at": created_at,
        "thread_id": thread_id,
        "user_id": user_id,
        "user_message": user_message,
        "node_path": node_path,
        "tool_calls": tool_calls,
        "guardrail_triggered": bool(guardrail_triggered),
        "guardrail_reason": guardrail_reason,
        "fallback_triggered": bool(fallback_triggered),
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": total_tokens,
        "latency_ms": latency_ms,
        "final_status": final_status,
        "error_message": error_message,
    }
    try:
        log_path = settings.resolved_trace_log_path
        with _LOG_WRITE_LOCK:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            with log_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(log_record, ensure_ascii=False) + "\n")
    except OSError:
        # 独立日志文件写入失败不应打断主链路 Trace 返回
        pass

    return trace_id


def read_recent_call_logs(
    limit: int = 50,
    thread_id: str | None = None,
) -> list[dict[str, Any]]:
    """倒序读取独立 JSONL 调用日志文件，支持按 thread_id 过滤。"""
    log_path = settings.resolved_trace_log_path
    if not log_path.exists():
        return []

    with _LOG_WRITE_LOCK:
        lines = log_path.read_text(encoding="utf-8").splitlines()

    items: list[dict[str, Any]] = []
    for line in reversed(lines):
        raw = line.strip()
        if not raw:
            continue
        try:
            obj = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        if thread_id and obj.get("thread_id") != thread_id:
            continue
        items.append(obj)
        if len(items) >= limit:
            break
    return items


def clear_call_logs() -> None:
    """清空独立 JSONL 调用日志文件。"""
    log_path = settings.resolved_trace_log_path
    with _LOG_WRITE_LOCK:
        if log_path.exists():
            log_path.unlink()
