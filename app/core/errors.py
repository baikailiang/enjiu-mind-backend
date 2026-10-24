"""
全局异常处理。

为什么要有这一层，而不是任由异常冒到 uvicorn：

未捕获的异常会一路冒到 Starlette 最外层的 ServerErrorMiddleware，由它生成 500。
那一层在 CORSMiddleware **外面**，所以那个响应上不会带 Access-Control-Allow-Origin，
浏览器于是把它报成「被 CORS 拦了」，真正的原因（比如某张表不存在）被完全盖住。
在这里把异常接住，响应就会正常穿过 CORSMiddleware，前端能拿到可读的 500。

中间件层级决定了两条通路不能混用，改这里之前先看清楚：

    ServerErrorMiddleware        ← Exception 兜底 handler 在这层，在 CORS 外面
      └─ CORSMiddleware          ← 加 CORS 头的地方
           └─ 本模块的兜底中间件   ← 在 CORS 里面，所以它的响应带 CORS 头
                └─ ExceptionMiddleware  ← 按异常类型注册的 handler 在这层，也在 CORS 里面
                     └─ 路由

所以：
- 具体类型（SQLAlchemyError）用 add_exception_handler，走 ExceptionMiddleware，带 CORS 头。
- 兜底**不能**用 add_exception_handler(Exception)，那个在 ServerErrorMiddleware 里，
  响应不带 CORS 头，等于没解决问题。兜底必须用中间件，见 UnhandledErrorMiddleware。
"""

import logging

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from sqlalchemy.exc import SQLAlchemyError
from starlette.types import ASGIApp, Receive, Scope, Send

from app.core.config import settings

log = logging.getLogger(__name__)

# MySQL 里「库表结构和代码对不上」的几个错号。命中说明迁移没跑，
# 提示里直接把该执行的命令给出来，省掉一轮排查。
_SCHEMA_ERRNOS: dict[int, str] = {
    1049: "数据库不存在",
    1054: "字段不存在",
    1146: "数据表不存在",
}

_MIGRATION_TIP = "数据库结构与代码不一致，请在后端目录执行：alembic upgrade head"


def _schema_error_detail(exc: SQLAlchemyError) -> str | None:
    """
    是不是「结构对不上」这一类错误。是就返回给前端看的那句话，否则 None。

    pymysql 把错号和原文放在 exc.orig.args 里（形如 (1146, "Table 'x.y' doesn't exist")）。
    这里只认列在 _SCHEMA_ERRNOS 里的几个，其余数据库错误走通用文案。
    """
    args = getattr(getattr(exc, "orig", None), "args", None)
    if not args:
        return None
    label = _SCHEMA_ERRNOS.get(args[0])
    if label is None:
        return None
    reason = args[1] if len(args) > 1 else ""
    return f"{label}：{reason}。{_MIGRATION_TIP}"


_PROD_ENVS = {"prod", "production"}


def _debug_detail_enabled() -> bool:
    """
    500 响应里是否附带原始异常（含 SQL 与参数）。

    只看 APP_DEBUG 不够：它的默认值是 True，生产环境一旦漏配，SQL 明文就会随
    500 一起返回给浏览器。这里再加一道环境判断——APP_ENV 为 prod/production 时
    无论 APP_DEBUG 怎么配都不外泄，日志里仍然有完整堆栈。
    """
    env = (settings.APP_ENV or "").strip().lower()
    return bool(settings.APP_DEBUG) and env not in _PROD_ENVS


def _body(detail: str, exc: Exception) -> dict[str, str]:
    """
    响应体。detail 这个键名是 FastAPI 的惯例，前端 lib/api.ts 也只读它。

    调试期把原始异常一起带上，省得再去翻服务端日志；非调试态（或生产环境）
    不外泄 SQL 语句和内部结构。
    """
    payload = {"detail": detail}
    if _debug_detail_enabled():
        payload["debug"] = f"{type(exc).__name__}: {exc}"
    return payload


async def _handle_sqlalchemy_error(request: Request, exc: Exception) -> JSONResponse:
    """数据库异常。走 ExceptionMiddleware，响应会经过 CORSMiddleware。"""
    assert isinstance(exc, SQLAlchemyError)  # 只注册给这个类型，仅作类型收窄
    detail = _schema_error_detail(exc)
    log.exception(
        "数据库操作失败 %s %s%s",
        request.method,
        request.url.path,
        "（疑似迁移未执行）" if detail else "",
    )
    return JSONResponse(
        status_code=500,
        content=_body(detail or "数据库操作失败，请稍后重试", exc),
    )


class UnhandledErrorMiddleware:
    """
    兜底：把任何没人认领的异常转成 JSON 500。

    它在 CORSMiddleware 里面、ExceptionMiddleware 外面，所以：
    - HTTPException 和上面注册过 handler 的类型都在内层就被处理掉了，不会走到这里；
    - 走到这里的都是真正没预料到的异常，转成 JSON 后仍会穿过 CORS，前端读得到 detail。

    **用纯 ASGI 而非 BaseHTTPMiddleware**：后者会把 StreamingResponse 的响应体
    先读进内存再发出去——SSE（text/event-stream）需要逐条事件推送给浏览器，
    被缓冲后变成「等全部生成完才一次性蹦出来」。纯 ASGI 中间件直接透传字节，
    不干预 response body 的传输，流式才能真正工作。
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        try:
            await self.app(scope, receive, send)
        except Exception as exc:  # noqa: BLE001 - 兜底就是要吃掉所有异常
            request = Request(scope)
            log.exception("未处理的异常 %s %s", request.method, request.url.path)
            response = JSONResponse(
                status_code=500,
                content=_body("服务内部错误，请稍后重试", exc),
            )
            await response(scope, receive, send)


def install_error_handling(app: FastAPI) -> None:
    """
    装上异常处理。

    **必须在 add_middleware(CORSMiddleware) 之前调用。** add_middleware 是往队列前面插的，
    先加的最终在内层——只有兜底中间件在 CORS 内层，它返回的 500 才会被加上 CORS 头。
    """
    app.add_middleware(UnhandledErrorMiddleware)
    app.add_exception_handler(SQLAlchemyError, _handle_sqlalchemy_error)
