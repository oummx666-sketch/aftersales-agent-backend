from pydantic import BaseModel, Field


class OrderOut(BaseModel):
    order_id: str
    user_id: str
    product_name: str
    category: str
    amount: float
    refunded_amount: float = 0.0
    status: str
    logistics_company: str | None = None
    tracking_no: str | None = None
    logistics_status: str
    delivered_at: str | None = None
    created_at: str
    updated_at: str


class TicketOut(BaseModel):
    ticket_id: str
    idempotency_key: str
    order_id: str
    user_id: str
    issue_type: str
    description: str
    status: str
    created_at: str
    updated_at: str


class RefundRecordOut(BaseModel):
    refund_id: str
    idempotency_key: str
    order_id: str
    user_id: str
    action_type: str
    refund_amount: float
    reason: str
    status: str
    approved_by: str
    thread_id: str | None = None
    created_at: str


class TraceOut(BaseModel):
    trace_id: str
    thread_id: str
    user_id: str
    user_message: str
    node_path: list[str] = Field(default_factory=list)
    tool_calls: list[dict] = Field(default_factory=list)
    guardrail_triggered: bool
    guardrail_reason: str | None = None
    fallback_triggered: bool
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    latency_ms: int
    final_status: str
    error_message: str | None = None
    created_at: str
