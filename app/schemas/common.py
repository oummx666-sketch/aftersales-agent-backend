from typing import Any, Generic, TypeVar

from pydantic import BaseModel, Field

T = TypeVar("T")


class ApiResponse(BaseModel, Generic[T]):
    """所有非流式 REST 接口的统一成功响应包装。"""

    code: str = Field(default="OK", description="业务状态码")
    message: str = Field(default="success", description="可读提示信息")
    data: T | None = None
    request_id: str = Field(default="", description="链路追踪请求 ID")


class ErrorResponse(BaseModel):
    """统一错误响应结构，由全局异常处理器产出。"""

    code: str = Field(..., description="标准化错误码")
    message: str = Field(..., description="可读错误说明")
    detail: Any = None
    request_id: str = Field(default="")


class AppError(Exception):
    """全局业务异常基类，由 FastAPI 异常处理器统一转为 ErrorResponse。"""

    def __init__(
        self,
        code: str,
        message: str,
        status_code: int = 400,
        detail: Any = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.detail = detail
