import sqlite3
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from . import access, chat, models, platform
from .db import initialize


@asynccontextmanager
async def lifespan(app):
    initialize()
    app.state.limits = access.RateLimits()
    yield


app = FastAPI(
    title="AI问数",
    version="1.0.0",
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)
app.middleware("http")(access.protect)
app.include_router(access.router)
app.include_router(platform.router)
app.include_router(models.router)
app.include_router(chat.router)


@app.get("/api/health")
def health():
    return {"status": "ok"}


@app.exception_handler(RequestValidationError)
async def invalid_request(request, exc):
    return JSONResponse({"detail": "请求参数无效，请检查输入。"}, status_code=422)


@app.exception_handler(sqlite3.OperationalError)
async def database_unavailable(request, exc):
    if getattr(exc, "sqlite_errorcode", 0) & 255 in (
        sqlite3.SQLITE_BUSY,
        sqlite3.SQLITE_LOCKED,
    ):
        return JSONResponse(
            {"detail": "数据库繁忙，请稍后重试。"},
            status_code=503,
            headers={"Retry-After": "2"},
        )
    return JSONResponse({"detail": "数据服务暂时不可用。"}, status_code=500)
