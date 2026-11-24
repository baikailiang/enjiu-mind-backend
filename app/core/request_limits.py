"""
请求级防护：请求体大小上限与频率上限（安全审计 #11 的 DoS 面）。

报告 #11 列了五件事，其中「图规模无上限」「iteration 可嵌套」「无并发上限」
分别在 `dsl.py`（`MAX_GRAPH_NODES` / `MAX_GRAPH_EDGES` / `MAX_ITERATION_DEPTH`）
与 `runner.start_run`（`WorkflowRunLimitError` → 429）里解决。本模块负责剩下两项：

- **请求体上限**：工作流的 DSL 整份来自请求体（保存 / 导入），运行时还有 inputs。
  一份几百 MB 的 JSON 在解析之前就能把 worker 的内存打满，而这只需要一个
  无鉴权的循环请求。两道闸：
  ① `BodySizeLimitMiddleware`（纯 ASGI）按**实际收到的字节数**计数 ——
     Content-Length 可以缺失（chunked）或直接撒谎，只信声明值等于没设防；
  ② `enforce_body_size_limit`（FastAPI 依赖）先看声明值，超标就一个字节都不读
     —— 成本最低，而且在没有装中间件的挂载场景（如测试里只挂 router）同样生效。
- **频率上限**：滑动窗口限流，键为 (租户, 用户)。

限流器是**进程内**状态，与既有的 `_ACTIVE_RUNS` 同口径：多 worker 部署时
实际放行量 ≈ 配置值 × worker 数。「把闸门调小一点，让每台 worker 各自守住」
是这里的设计取向 —— 真要全局精确限流得引 Redis，那是基础设施层面的决定，
不该由这个模块假装已经做到（见 `config.py` 里的注释）。
"""
import json
import logging
import re
import time
from collections import deque
from threading import Lock
from typing import Any, Awaitable, Callable, Iterable, Optional

from fastapi import HTTPException, Request, status

from app.core.config import settings

log = logging.getLogger(__name__)

#: 只对工作流相关路径启用请求体上限。
#: 绝对不能做成全局 —— 知识库文档导入走的是同进程的 multipart 上传，
#: 一个全局 4MB 闸门会直接把「上传资料」功能打死。
WORKFLOW_ROUTER_PATH = "/workflows"

BODY_TOO_LARGE = "请求体过大"


def workflow_path_prefix() -> str:
    """工作流路由在 HTTP 层的真实前缀（跟随 APP_API_PREFIX 变化）。"""
    base = str(getattr(settings, "APP_API_PREFIX", "/api/v1") or "").rstrip("/")
    return f"{base}{WORKFLOW_ROUTER_PATH}"


#: 运行输入上传：POST /workflows/{id}/inputs。
#: 这条路径**不能**吃 4MB 的 DSL 闸门，但也不能完全不设防 —— 换成文件上限 +
#: multipart 开销，既让 20MB 文档过得去，又仍然拦得住几个 GB 的请求。
_INPUT_UPLOAD_RE = re.compile(r"/\d+/inputs/?$")


def is_input_upload_path(path: str, prefixes: Optional[Iterable[str]] = None) -> bool:
    for prefix in prefixes or (workflow_path_prefix(),):
        normalized = prefix.rstrip("/")
        if path.startswith(normalized) and _INPUT_UPLOAD_RE.search(path[len(normalized):]):
            return True
    return False


def _input_request_limit() -> int:
    try:
        configured = int(getattr(settings, "WORKFLOW_INPUT_MAX_REQUEST_BYTES", 0) or 0)
    except (TypeError, ValueError):
        configured = 0
    # 下限跟着 DSL 闸门走：配置写小了也不会让上传比普通请求更严格
    return max(configured, _max_body_bytes())


def _max_body_bytes() -> int:
    try:
        return int(getattr(settings, "WORKFLOW_MAX_REQUEST_BODY_BYTES", 0) or 0)
    except (TypeError, ValueError):
        return 0


def _rate_limit_per_minute() -> int:
    try:
        return int(getattr(settings, "WORKFLOW_RUN_RATE_LIMIT_PER_MINUTE", 0) or 0)
    except (TypeError, ValueError):
        return 0


def _upload_rate_limit_per_minute() -> int:
    try:
        return int(getattr(settings, "WORKFLOW_INPUT_UPLOAD_RATE_LIMIT_PER_MINUTE", 0) or 0)
    except (TypeError, ValueError):
        return 0


def _copilot_rate_limit_per_minute() -> int:
    try:
        return int(getattr(settings, "WORKFLOW_COPILOT_RATE_LIMIT_PER_MINUTE", 0) or 0)
    except (TypeError, ValueError):
        return 0


def _kb_upload_rate_limit_per_minute() -> int:
    try:
        return int(getattr(settings, "KNOWLEDGE_UPLOAD_RATE_LIMIT_PER_MINUTE", 0) or 0)
    except (TypeError, ValueError):
        return 0


def _too_large_detail(limit: int) -> str:
    return f"{BODY_TOO_LARGE}：超过上限 {limit // 1024} KB"


# ============================================================
# 请求体上限
# ============================================================
def declared_content_length(scope_or_request: Any) -> Optional[int]:
    """从 ASGI scope 或 `Request` 上读 Content-Length；读不到/非数字返回 None。"""
    headers = getattr(scope_or_request, "headers", None)
    if headers is None:
        headers = scope_or_request.get("headers") or []
        for name, value in headers:
            if name == b"content-length":
                try:
                    return int(value)
                except (TypeError, ValueError):
                    return None
        return None
    raw = headers.get("content-length")
    if not raw:
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


async def _send_413(send: Callable[[dict], Awaitable[None]], limit: int) -> None:
    """与 FastAPI 的 HTTPException 同形状（`{"detail": ...}`），前端无需改错误处理。"""
    body = json.dumps({"detail": _too_large_detail(limit)}, ensure_ascii=False).encode("utf-8")
    await send({
        "type": "http.response.start",
        "status": status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
        "headers": [
            (b"content-type", b"application/json; charset=utf-8"),
            (b"content-length", str(len(body)).encode("ascii")),
        ],
    })
    await send({"type": "http.response.body", "body": body})


class BodySizeLimitMiddleware:
    """限制**指定路径前缀**下请求体的实际字节数，超限返回 413。

    做法是「有上限地缓冲 body 再转发」：缓冲量永远 ≤ max_bytes，所以超限请求
    不会把内存吃满；同时因为先读完再交给应用，chunked（无 Content-Length）
    与声明值撒谎的请求也拦得住。

    必须在 CORSMiddleware **内侧**注册（即先 add_middleware 一次 CORS 之后再加它
    会被套在外面——见 app/main.py 的注释），否则 413 响应会缺 CORS 头，
    浏览器把它显示成跨域错误，真正的原因（请求体过大）就看不到了。
    """

    def __init__(
        self,
        app: Any,
        *,
        max_bytes: Optional[int] = None,
        path_prefixes: Optional[Iterable[str]] = None,
    ) -> None:
        self.app = app
        self.configured_max_bytes = max_bytes
        self.configured_prefixes = tuple(path_prefixes) if path_prefixes is not None else None

    @property
    def path_prefixes(self) -> tuple[str, ...]:
        if self.configured_prefixes is not None:
            return self.configured_prefixes
        return (workflow_path_prefix(),)

    @property
    def max_bytes(self) -> int:
        # 每次请求都读配置：便于运行期调参，也让测试改 settings 后立刻生效
        return self.configured_max_bytes if self.configured_max_bytes is not None else _max_body_bytes()

    def applies(self, scope: dict) -> bool:
        path = scope.get("path") or ""
        return any(path.startswith(prefix) for prefix in self.path_prefixes)

    def limit_for(self, scope: dict) -> int:
        """本条请求的有效上限；0 表示这个中间件不管它。"""
        path = scope.get("path") or ""
        if is_input_upload_path(path, self.path_prefixes):
            return _input_request_limit()
        if self.applies(scope):
            return self.max_bytes
        return 0

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        limit = self.limit_for(scope)
        if limit <= 0:
            await self.app(scope, receive, send)
            return

        declared = declared_content_length(scope)
        if declared is not None and declared > limit:
            # 声明值就已超标：一个字节都不用读
            await _send_413(send, limit)
            return

        buffered: list[bytes] = []
        total = 0
        disconnect: Optional[dict] = None
        while True:
            message = await receive()
            mtype = message.get("type")
            if mtype == "http.disconnect":
                disconnect = message
                break
            if mtype != "http.request":
                break
            chunk = message.get("body") or b""
            total += len(chunk)
            if total > limit:
                log.warning(
                    "请求体超限被拒：path=%s 已收 %d 字节 > 上限 %d",
                    scope.get("path"), total, limit,
                )
                await _send_413(send, limit)
                return
            if chunk:
                buffered.append(chunk)
            if not message.get("more_body"):
                break

        replayed = False

        async def replay() -> dict:
            nonlocal replayed
            if disconnect is not None:
                return disconnect
            if not replayed:
                replayed = True
                return {
                    "type": "http.request",
                    "body": b"".join(buffered),
                    "more_body": False,
                }
            # 应用第二次 receive（长连接 / 流式读取）：交还给原始通道
            return await receive()

        await self.app(scope, replay, send)


def enforce_body_size_limit(request: Request) -> None:
    """依赖版请求体上限：只看 Content-Length，超限直接 413（不读 body）。

    与中间件互补：中间件按实际字节数兜底，这里在**读 body 之前**就拒掉，
    避免为一个注定被拒的请求做无谓的解析。挂在 router 上，所以任何挂载方式
    （含只挂 router 的测试环境）都生效。
    """
    limit = _max_body_bytes()
    if limit <= 0:
        return
    declared = declared_content_length(request)
    if declared is not None and declared > limit:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=_too_large_detail(limit),
        )


# ============================================================
# 频率上限（进程内滑动窗口）
# ============================================================
class SlidingWindowLimiter:
    """进程内滑动窗口限流器：同一 key 在 window_seconds 内最多放行 limit 次。

    为什么是滑动窗口而不是固定窗口：固定窗口在边界上允许「窗口末尾 limit 次 +
    下一窗口开头 limit 次」，实际峰值是配额的两倍 —— 对「运行工作流」这种
    起子进程 / 打外部接口的操作来说，这个尖峰正是要削掉的东西。

    线程安全（uvicorn 的同步依赖跑在线程池里），用 `time.monotonic()` 计时
    （不受系统时间调整影响）。
    """

    def __init__(self, *, limit: int = 0, window_seconds: float = 60.0, max_keys: int = 20000) -> None:
        self.limit = int(limit)
        self.window_seconds = float(window_seconds)
        self.max_keys = int(max_keys)
        self._hits: dict[str, deque[float]] = {}
        self._lock = Lock()

    def hit(self, key: str) -> tuple[bool, float]:
        """记一次访问，返回 `(是否放行, 建议重试秒数)`。limit <= 0 表示不限制。"""
        if self.limit <= 0:
            return True, 0.0
        now = time.monotonic()
        cutoff = now - self.window_seconds
        with self._lock:
            bucket = self._hits.get(key)
            if bucket is None:
                if len(self._hits) >= self.max_keys:
                    self._prune_locked(cutoff)
                bucket = deque()
                self._hits[key] = bucket
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if len(bucket) >= self.limit:
                retry_after = max(0.0, bucket[0] + self.window_seconds - now)
                return False, retry_after
            bucket.append(now)
            return True, 0.0

    def _prune_locked(self, cutoff: float) -> None:
        """清掉窗口内已无记录的 key；仍满则整体清空。

        整体清空是**故意 fail-open**：内存被打满时宁可短时间不限流，
        也不能让一个用来防 DoS 的结构自己变成 DoS（无界增长）。
        """
        stale = [k for k, bucket in self._hits.items() if not bucket or bucket[-1] <= cutoff]
        for key in stale:
            self._hits.pop(key, None)
        if len(self._hits) >= self.max_keys:
            log.warning("限流键数量达上限 %d，整体重置（fail-open）", self.max_keys)
            self._hits.clear()

    def reset(self) -> None:
        """清空全部计数（测试与运维用）。"""
        with self._lock:
            self._hits.clear()


#: 进程内单例：运行 / 单节点试跑共用一个窗口
_RUN_LIMITER = SlidingWindowLimiter(limit=0)
#: 上传单独一个窗口：上传慢、占存储，不应挤占运行配额，也不该被运行配额限制
_UPLOAD_LIMITER = SlidingWindowLimiter(limit=0)
#: AI 编排单独限流：一次生成会打大模型，不能被运行配额掩盖成本
_COPILOT_LIMITER = SlidingWindowLimiter(limit=0)
#: 知识库上传单独限流：慢请求 + 占磁盘，按 (租户, 用户) 限制提交次数
_KB_UPLOAD_LIMITER = SlidingWindowLimiter(limit=0)


def get_run_limiter() -> SlidingWindowLimiter:
    """取限流器，并把配置里的配额同步进去（便于测试与运行期调参）。"""
    limiter = _RUN_LIMITER
    limiter.limit = _rate_limit_per_minute()
    return limiter


def get_upload_limiter() -> SlidingWindowLimiter:
    limiter = _UPLOAD_LIMITER
    limiter.limit = _upload_rate_limit_per_minute()
    return limiter


def get_copilot_limiter() -> SlidingWindowLimiter:
    limiter = _COPILOT_LIMITER
    limiter.limit = _copilot_rate_limit_per_minute()
    return limiter


def get_kb_upload_limiter() -> SlidingWindowLimiter:
    limiter = _KB_UPLOAD_LIMITER
    limiter.limit = _kb_upload_rate_limit_per_minute()
    return limiter


def enforce_rate_limit(key: str, *, limiter: Optional[SlidingWindowLimiter] = None) -> None:
    """超配额抛 429，并带 `Retry-After`（客户端可据此退避重试）。"""
    active = limiter or get_run_limiter()
    allowed, retry_after = active.hit(key)
    if allowed:
        return
    raise HTTPException(
        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        detail=f"操作过于频繁，请 {max(1, int(retry_after + 0.5))} 秒后再试",
        headers={"Retry-After": str(max(1, int(retry_after + 0.5)))},
    )
