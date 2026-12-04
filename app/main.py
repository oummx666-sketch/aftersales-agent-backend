from contextlib import asynccontextmanager
import uuid

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse

from app.agent.graph import build_agent_graph, create_sqlite_checkpointer
from app.api.routes_chat import router as chat_router
from app.api.routes_health import router as health_router
from app.config import PROJECT_ROOT, settings
from app.db.database import init_db
from app.schemas.common import AppError, ErrorResponse
from app.tools.search_policy import warm_policy_index


@asynccontextmanager
async def lifespan(app_instance: FastAPI):
    # 启动即建表（IF NOT EXISTS 幂等）并预热 SOP 内存索引，避免运行期全量扫盘
    init_db()
    warm_policy_index()
    saver, checkpoint_conn = create_sqlite_checkpointer()
    app_instance.state.checkpoint_conn = checkpoint_conn
    # 允许测试提前注入 mock agent_graph，不覆盖
    graph = getattr(app_instance.state, "agent_graph", None)
    if graph is None:
        app_instance.state.agent_graph = build_agent_graph(checkpointer=saver)
    try:
        yield
    finally:
        checkpoint_conn.close()


app = FastAPI(
    title=settings.app_name,
    version="0.1.0",
    lifespan=lifespan,
)

# 允许本地单文件 HTML 演示页直接调用 SSE 接口
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def attach_request_id(request: Request, call_next):
    req_id = f"req_{uuid.uuid4().hex[:10]}"
    request.state.request_id = req_id
    response = await call_next(request)
    response.headers["X-Request-Id"] = req_id
    return response


@app.exception_handler(AppError)
async def handle_app_error(request: Request, exc: AppError) -> JSONResponse:
    payload = ErrorResponse(
        code=exc.code,
        message=exc.message,
        detail=exc.detail,
        request_id=getattr(request.state, "request_id", ""),
    )
    return JSONResponse(status_code=exc.status_code, content=payload.model_dump())


@app.exception_handler(RequestValidationError)
async def handle_validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
    payload = ErrorResponse(
        code="INVALID_PARAMETERS",
        message="请求参数校验失败",
        # exc.errors() 里可能带 ValueError 等非 JSON 原生对象，必须先编码
        detail=jsonable_encoder(exc.errors()),
        request_id=getattr(request.state, "request_id", ""),
    )
    return JSONResponse(status_code=422, content=payload.model_dump())


@app.exception_handler(Exception)
async def handle_unexpected_error(request: Request, exc: Exception) -> JSONResponse:
    payload = ErrorResponse(
        code="INTERNAL_SERVER_ERROR",
        message="服务器内部异常",
        detail=str(exc) if settings.debug else None,
        request_id=getattr(request.state, "request_id", ""),
    )
    return JSONResponse(status_code=500, content=payload.model_dump())


app.include_router(health_router)
app.include_router(chat_router)


@app.get("/demo", include_in_schema=False)
def serve_demo_page():
    """返回单文件 SSE 与人工二次确认演示页，避免 file:// 打开时的跨域限制。"""
    return FileResponse(PROJECT_ROOT / "frontend" / "index.html")
