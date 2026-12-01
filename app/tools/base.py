"""工具层统一返回模型与通用时间计算辅助函数。"""

from datetime import datetime, timezone
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class ToolResult(BaseModel):
    """所有 Agent 工具的统一结构化返回值。"""

    model_config = ConfigDict(extra="forbid")

    ok: bool = Field(..., description="工具是否执行成功")
    code: str = Field(..., description="标准化业务结果码")
    message: str = Field(..., description="面向模型或用户的可读说明")
    data: dict[str, Any] | None = Field(default=None, description="结构化返回数据")
    requires_confirmation: bool = Field(
        default=False,
        description="是否触发高危操作人工二次确认闸门",
    )


def utc_now_iso() -> str:
    """返回不带微秒的 ISO-8601 UTC 时间字符串。"""
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def calc_days_since(iso_timestamp: str | None) -> int | None:
    """计算给定 ISO-8601 时间距当前 UTC 时间的整自然日数。"""
    if not iso_timestamp:
        return None
    dt = datetime.fromisoformat(iso_timestamp)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    delta = datetime.now(timezone.utc) - dt
    return max(0, delta.days)


def calc_hours_since(iso_timestamp: str | None) -> float | None:
    """计算给定 ISO-8601 时间距当前 UTC 时间的小时数（带小数，用于小时级时效校验）。"""
    if not iso_timestamp:
        return None
    dt = datetime.fromisoformat(iso_timestamp)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    delta = datetime.now(timezone.utc) - dt
    return max(0.0, delta.total_seconds() / 3600.0)
