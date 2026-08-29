"""
FastAPI 应用入口。
"""
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app import __version__
from app.api.v1.router import api_router
from app.core.config import settings


@asynccontextmanager
async def lifespan(app: FastAPI):
    # 启动逻辑（如需预热可在此添加）
    yield
    # 关闭逻辑


app = FastAPI(
    title=settings.APP_NAME,
    version=__version__,
    debug=settings.APP_DEBUG,
    lifespan=lifespan,
    docs_url="/docs" if settings.APP_DEBUG else None,
    redoc_url="/redoc" if settings.APP_DEBUG else None,
    openapi_url="/openapi.json" if settings.APP_DEBUG else None,
)

# CORS
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.CORS_ORIGINS_LIST,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/", tags=["健康检查"], summary="服务根路径")
def root() -> dict:
    return {
        "name": settings.APP_NAME,
        "version": __version__,
        "env": settings.APP_ENV,
        "docs": "/docs",
    }


@app.get("/health", tags=["健康检查"], summary="健康检查")
def health() -> dict:
    return {"status": "ok"}


# 注册 v1 路由
app.include_router(api_router, prefix=settings.APP_API_PREFIX)
