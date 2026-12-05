"""
FastAPI 应用入口。
"""
import asyncio
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app import __version__
from app.api.v1.router import admin_router, runtime_router
from app.api.v1.endpoints import maxkb_compat
from app.core.config import settings
from app.core.errors import install_error_handling
from app.core.request_limits import BodySizeLimitMiddleware

# 让本项目的 log.info 真的打出来。
#
# 不能靠 logging.basicConfig：uvicorn 启动时已经给 root 装了 handler，
# basicConfig 检测到已有 handler 就**直接返回**（空操作），root 的级别仍是
# uvicorn 默认的 WARNING —— 于是所有 log.info 被静默丢掉，排查时「一行日志都没有」。
# 这里只把 app.* 这一支调到 INFO，不动 uvicorn 自己的 handler 与格式。
logging.getLogger("app").setLevel(logging.INFO)
if not logging.getLogger().handlers:
    # 用脚本直接跑（没有 uvicorn）时 root 没有任何 handler，日志同样会丢
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )


@asynccontextmanager
async def lifespan(app: FastAPI):
    task_service = None
    reconcile_task: asyncio.Task | None = None
    watchdog_task: asyncio.Task | None = None
    collab_task: asyncio.Task | None = None
    if settings.AGENT_TASK_ENABLED:
        from app.services import agent_task_service, collab_service

        task_service = agent_task_service
        # 启动时全量对账一次：收掉引擎已结束但 DB 还停在 running 的任务
        reconcile_task = asyncio.create_task(
            agent_task_service.reconcile_running_tasks()
        )
        # 运行期周期回收过期租约：某个 worker 崩溃后由其他 worker 接管
        watchdog_task = asyncio.create_task(
            agent_task_service.reclaim_stale_tasks_loop()
        )
        collab_task = asyncio.create_task(collab_service.dispatch_loop())
    try:
        yield
    finally:
        tasks = [task for task in (collab_task, watchdog_task, reconcile_task) if task is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if task_service is not None:
            # 下线时主动释放租约，让其他 worker 立即接管在跑任务
            await task_service.shutdown_watchers()


app = FastAPI(
    title=settings.APP_NAME,
    version=__version__,
    debug=settings.APP_DEBUG,
    lifespan=lifespan,
    docs_url="/docs" if settings.APP_DEBUG else None,
    redoc_url="/redoc" if settings.APP_DEBUG else None,
    openapi_url="/openapi.json" if settings.APP_DEBUG else None,
)

# 异常处理要在 CORS 之前装：add_middleware 往前插，先加的在内层，
# 兜底中间件必须落在 CORSMiddleware 内侧，它返回的 500 才带 CORS 头。
# 否则数据库报错会以「No 'Access-Control-Allow-Origin' header」的面目出现，
# 真正的原因被盖掉。详见 app/core/errors.py 顶部的说明。
install_error_handling(app)

# 工作流请求体上限（审计 #11）：按**实际收到的字节数**兜底。
# 位置很关键 —— 必须加在 CORSMiddleware 之前，这样它才落在 CORS 内侧，
# 返回的 413 才会带 CORS 头（否则浏览器把它显示成跨域错误，真正原因被盖掉）。
# 它只作用于 /api/v1/workflows 前缀，不碰知识库文档上传。
app.add_middleware(BodySizeLimitMiddleware)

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
    return {"status": "ok", "role": (settings.APP_ROLE or "all").strip().lower()}


# 注册 v1 路由：按进程角色只挂自己那一组（默认 all = 全挂，等价于改造前）
_APP_ROLE = (settings.APP_ROLE or "all").strip().lower()
if _APP_ROLE not in {"all", "admin", "runtime"}:
    raise RuntimeError(
        f"APP_ROLE 只能是 all / admin / runtime，当前是 {settings.APP_ROLE!r}"
    )
if _APP_ROLE in {"all", "admin"}:
    app.include_router(admin_router, prefix=settings.APP_API_PREFIX)
if _APP_ROLE in {"all", "runtime"}:
    app.include_router(runtime_router, prefix=settings.APP_API_PREFIX)

    class _OAuthCallbackAccessLog(logging.Filter):
        def filter(self, record: logging.LogRecord) -> bool:
            args = record.args
            if isinstance(args, tuple) and len(args) > 2 and isinstance(args[2], str):
                path, separator, _ = args[2].partition("?")
                if separator and path in {
                    settings.APP_API_PREFIX + "/connector-market/oauth/callback",
                }:
                    record.args = (*args[:2], path, *args[3:])
            return True

    logging.getLogger("uvicorn.access").addFilter(_OAuthCallbackAccessLog())

# MaxKB 兼容适配层（独立根路径 /chat/api）：对外调用入口，归运行面
if _APP_ROLE in {"all", "runtime"}:
    app.include_router(maxkb_compat.router)
