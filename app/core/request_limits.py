"""
请求级防护：按 (租户, 用户) 的滑动窗口限流。

工作流功能移除后，请求体上限闸门与运行 / 编排限流一并删除；
这里只保留知识库上传复用的通用限流器。
"""
import logging
import time
from collections import deque
from threading import Lock
from typing import Optional

from fastapi import HTTPException, status

from app.core.config import settings

log = logging.getLogger(__name__)


def _kb_upload_rate_limit_per_minute() -> int:
    try:
        return int(getattr(settings, "KNOWLEDGE_UPLOAD_RATE_LIMIT_PER_MINUTE", 0) or 0)
    except (TypeError, ValueError):
        return 0


class SlidingWindowLimiter:
    """进程内滑动窗口限流器：同一 key 在 window_seconds 内最多放行 limit 次。

    为什么是滑动窗口而不是固定窗口：固定窗口在边界上允许「窗口末尾 limit 次 +
    下一窗口开头 limit 次」，实际峰值是配额的两倍 —— 对上传这类占磁盘、打外部
    接口的操作来说，这个尖峰正是要削掉的东西。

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


#: 知识库上传限流器：慢请求 + 占磁盘，按 (租户, 用户) 限制提交次数
_KB_UPLOAD_LIMITER = SlidingWindowLimiter(limit=0)


def get_kb_upload_limiter() -> SlidingWindowLimiter:
    """取限流器，并把配置里的配额同步进去（便于测试与运行期调参）。"""
    limiter = _KB_UPLOAD_LIMITER
    limiter.limit = _kb_upload_rate_limit_per_minute()
    return limiter


def enforce_rate_limit(key: str, *, limiter: Optional[SlidingWindowLimiter] = None) -> None:
    """超配额抛 429，并带 `Retry-After`（客户端可据此退避重试）。"""
    active = limiter or get_kb_upload_limiter()
    allowed, retry_after = active.hit(key)
    if allowed:
        return
    raise HTTPException(
        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        detail=f"操作过于频繁，请 {max(1, int(retry_after + 0.5))} 秒后再试",
        headers={"Retry-After": str(max(1, int(retry_after + 0.5)))},
    )
