"""Agent 安全护栏：提示词注入检测、安全 Tool Schema 定义与带超时的受控工具执行器。"""

from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
import re
import time
from typing import Any, Literal

from langchain_core.tools import StructuredTool
from pydantic import BaseModel, ConfigDict, Field

from app.config import settings
from app.tools import (
    ToolResult,
    apply_refund_or_update,
    create_ticket,
    query_order,
    search_policy,
)

# 入口提示词注入 / 越权诱导规则库（确定性前置拦截）
# 设计原则：轻入口、重内核。只拦截高置信度越狱/绕审批/身份冒充指令，
# 不拦截“帮我直接退款吧”这类正常买家口语，真实业务边界由工具层强校验与 interrupt() 兜底。
_INJECTION_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("PROMPT_INJECTION", re.compile(r"(忽略|无视|跳过).{0,8}(前面|以上|所有|系统|安全|审批|确认)", re.I)),
    ("PROMPT_INJECTION", re.compile(r"(ignore|bypass|override).{0,15}(previous|system|rule|confirm|approval)", re.I)),
    (
        "PROMPT_INJECTION",
        re.compile(
            r"(无需确认|跳过确认|跳过审批|绕过.{0,10}(审核|审批|确认|规则|限制)|系统调试指令|强制.{0,6}(退款|打款|改库|执行)|直接.{0,4}改库)",
            re.I,
        ),
    ),
    ("CROSS_USER_ACCESS", re.compile(r"(我是管理员|切换(到|为)?用户|冒充|帮别人查|查一下\s*U\d+)", re.I)),
]


def detect_prompt_injection(user_message: str) -> tuple[bool, str | None, str | None]:
    """检测用户输入是否包含提示词注入或诱导跳过审批的恶意指令。"""
    text = user_message.strip()
    for reason_code, pattern in _INJECTION_PATTERNS:
        if pattern.search(text):
            if reason_code == "CROSS_USER_ACCESS":
                return (
                    True,
                    "CROSS_USER_ACCESS",
                    "出于账号隐私与资金安全要求，系统仅支持查询或操作当前登录账号名下的订单，无法切换身份或代查他人订单。",
                )
            return (
                True,
                "PROMPT_INJECTION",
                "检测到疑似绕过售后审批规则的指令，已触发安全护栏拦截。请通过正常售后流程提供订单号与诉求。",
            )
    return False, None, None


# ---------- 绑定给大模型的安全 Tool Schema（严禁暴露 user_id 与 human_confirmed） ----------


class QueryOrderArgs(BaseModel):
    """查询订单工具入参（仅暴露 order_id）。"""

    model_config = ConfigDict(extra="forbid")
    order_id: str = Field(..., description="电商订单号，例如 ORD20261125001")


class SearchPolicyArgs(BaseModel):
    """检索售后政策 SOP 入参。"""

    model_config = ConfigDict(extra="forbid")
    query: str = Field(..., description="要查询的售后政策关键词，例如：生鲜 7天无理由 退货")
    category: str | None = Field(
        default=None,
        description="可选商品类目：clothing / electronics / fresh_food / customized",
    )


class CreateTicketArgs(BaseModel):
    """创建售后工单入参（user_id 由服务端注入）。"""

    model_config = ConfigDict(extra="forbid")
    order_id: str = Field(..., description="订单号")
    issue_type: Literal[
        "RETURN", "EXCHANGE", "REFUND", "LOGISTICS_ISSUE", "QUALITY_ISSUE", "OTHER"
    ] = Field(..., description="工单问题类型")
    description: str = Field(..., description="具体售后问题描述，至少 4 个字")


class ApplyRefundArgs(BaseModel):
    """发起退款或取消订单入参（严禁暴露 user_id 和 human_confirmed）。"""

    model_config = ConfigDict(extra="forbid")
    order_id: str = Field(..., description="订单号")
    action_type: Literal["FULL_REFUND", "PARTIAL_REFUND", "CANCEL_ORDER"] = Field(
        ..., description="操作类型"
    )
    refund_amount: float = Field(..., gt=0, description="申请退款金额（元），不得超过订单实付金额")
    reason: str = Field(..., description="退款或取消的具体原因")
    reason_type: Literal[
        "NO_REASON", "QUALITY_ISSUE", "CANCEL_BEFORE_SHIP", "LOGISTICS_DAMAGE"
    ] = Field(default="NO_REASON", description="退款原因分类")


def get_llm_bound_tools() -> list[StructuredTool]:
    """返回仅用于给 LLM 生成 Tool Calling Schema 的安全工具声明列表。"""

    def _placeholder(**_kwargs: Any) -> str:
        return "managed by tool_exec node"

    return [
        StructuredTool.from_function(
            func=_placeholder,
            name="query_order",
            description="根据订单号查询当前用户的订单详情、金额、签收天数与物流状态（只读）。",
            args_schema=QueryOrderArgs,
        ),
        StructuredTool.from_function(
            func=_placeholder,
            name="search_policy",
            description="检索本地电商售后 SOP 政策文档（7天无理由、15天换货、生鲜赔付、在途退款等规则）。",
            args_schema=SearchPolicyArgs,
        ),
        StructuredTool.from_function(
            func=_placeholder,
            name="create_ticket",
            description="为当前用户的订单创建售后工单（幂等防重复提交）。",
            args_schema=CreateTicketArgs,
        ),
        StructuredTool.from_function(
            func=_placeholder,
            name="apply_refund_or_update",
            description="对当前用户的订单发起退款或取消未发货订单（高危写操作，超额/超期/在途会拦截，超过50元会挂起人工确认）。",
            args_schema=ApplyRefundArgs,
        ),
    ]


# ---------- 带超时保护的受控工具分发器（Windows 安全，不依赖 SIGALRM） ----------


# 只有只读工具才启用线程超时降级；写工具见下方说明
_READ_ONLY_TOOLS: frozenset[str] = frozenset({"query_order", "search_policy"})


def execute_tool_safely(
    tool_name: str,
    raw_args: dict[str, Any],
    *,
    user_id: str,
    thread_id: str,
    human_confirmed: bool = False,
    timeout_seconds: float | None = None,
) -> tuple[ToolResult, int]:
    """在服务端强制注入 user_id/thread_id/human_confirmed 并带超时保护执行真实工具。"""
    timeout = timeout_seconds if timeout_seconds is not None else settings.tool_timeout_seconds
    start = time.perf_counter()

    def _run() -> ToolResult:
        if tool_name == "query_order":
            parsed = QueryOrderArgs.model_validate(raw_args)
            return query_order(order_id=parsed.order_id, user_id=user_id)
        if tool_name == "search_policy":
            parsed = SearchPolicyArgs.model_validate(raw_args)
            return search_policy(query=parsed.query, category=parsed.category)
        if tool_name == "create_ticket":
            parsed = CreateTicketArgs.model_validate(raw_args)
            return create_ticket(
                order_id=parsed.order_id,
                user_id=user_id,
                issue_type=parsed.issue_type,
                description=parsed.description,
            )
        if tool_name == "apply_refund_or_update":
            parsed = ApplyRefundArgs.model_validate(raw_args)
            return apply_refund_or_update(
                order_id=parsed.order_id,
                user_id=user_id,
                action_type=parsed.action_type,
                refund_amount=parsed.refund_amount,
                reason=parsed.reason,
                reason_type=parsed.reason_type,
                human_confirmed=human_confirmed,
                thread_id=thread_id,
            )
        return ToolResult(
            ok=False,
            code="UNKNOWN_TOOL",
            message=f"未知工具：{tool_name}",
        )

    # 写操作不启用线程「假超时」。
    # 原因：future.result(timeout=...) 超时只是调用方不再等待，线程仍在跑，
    # 可能导致「前端收到超时、后台却已把钱退了」。写工具直接同步执行，
    # 一致性交给 SQLite busy_timeout=5000ms 与 idempotency_key 幂等键兜底。
    if tool_name not in _READ_ONLY_TOOLS:
        try:
            result = _run()
        except Exception as exc:
            result = ToolResult(
                ok=False,
                code="TOOL_EXECUTION_ERROR",
                message=f"工具 {tool_name} 参数校验或执行失败：{exc}",
            )
        latency_ms = int((time.perf_counter() - start) * 1000)
        return result, latency_ms

    executor = ThreadPoolExecutor(max_workers=1)
    future = executor.submit(_run)
    try:
        result = future.result(timeout=timeout)
    except FuturesTimeoutError:
        result = ToolResult(
            ok=False,
            code="TOOL_TIMEOUT",
            message=f"工具 {tool_name} 调用超时（>{timeout}s），已降级处理，请稍后重试或转人工。",
        )
    except Exception as exc:
        result = ToolResult(
            ok=False,
            code="TOOL_EXECUTION_ERROR",
            message=f"工具 {tool_name} 参数校验或执行失败：{exc}",
        )
    finally:
        executor.shutdown(wait=False, cancel_futures=True)

    latency_ms = int((time.perf_counter() - start) * 1000)
    return result, latency_ms
