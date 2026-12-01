"""对话与 SSE 流式事件契约。

第 1 周只锁定 Schema，不实现流式逻辑；第 2 周 ``POST /chat/stream``
与 ``POST /chat/confirm`` 直接复用这里的模型，保证前后端协议不漂移。
"""

from typing import Any, Literal

from pydantic import BaseModel, Field


class ChatStreamRequest(BaseModel):
    thread_id: str = Field(..., min_length=1, max_length=64, description="会话 ID，用于多轮持久化与挂起恢复")
    user_id: str = Field(..., min_length=1, max_length=32, description="当前登录用户 ID，服务端强校验防越权")
    message: str = Field(..., min_length=1, max_length=2000, description="用户自然语言输入")


class ChatConfirmRequest(BaseModel):
    thread_id: str = Field(..., min_length=1, max_length=64)
    user_id: str = Field(..., min_length=1, max_length=32)
    decision: Literal["approve", "reject"] = Field(..., description="人工二次确认决定")
    comment: str = Field(default="", max_length=500)


# ---------------------------------------------------------------------------
# SSE 事件 Payload（event: <type> / data: <json>）
# ---------------------------------------------------------------------------

SseEventName = Literal[
    "node_update",
    "tool_call",
    "tool_result",
    "guardrail",
    "token",
    "done",
    "error",
]


class NodeUpdatePayload(BaseModel):
    node: str
    step: int
    status: Literal["running", "done", "failed"]


class ToolCallPayload(BaseModel):
    tool: str
    args: dict[str, Any] = Field(default_factory=dict)


class ToolResultPayload(BaseModel):
    tool: str
    ok: bool
    summary: str
    latency_ms: int


class GuardrailPayload(BaseModel):
    action: Literal["BLOCK", "INTERRUPT"]
    reason: str
    pending_action: dict[str, Any] | None = None


class TokenPayload(BaseModel):
    delta: str


class DonePayload(BaseModel):
    trace_id: str
    final_status: str
    latency_ms: int
    total_tokens: int


class ErrorPayload(BaseModel):
    code: str
    message: str
