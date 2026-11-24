"""运行面共用的 Redis 连接。

只给「排队 / 事件日志 / 取消 / 心跳」用，不碰 Celery 的库（Celery 有自己的连接池），
避免两边互相影响。连接失败时所有调用方都按「队列不可用」处理，由上层回退到进程内执行。
"""
from __future__ import annotations

import logging
from typing import Optional

import redis.asyncio as aioredis

from app.core.config import settings

log = logging.getLogger(__name__)

_client: Optional[aioredis.Redis] = None


def client() -> aioredis.Redis:
    global _client
    if _client is None:
        _client = aioredis.from_url(
            settings.REDIS_URI,
            decode_responses=True,
            socket_connect_timeout=3,
            socket_timeout=5,
            health_check_interval=30,
        )
    return _client


async def ping() -> bool:
    try:
        return bool(await client().ping())
    except Exception:  # noqa: BLE001 - 探测失败就是不可用
        return False


async def close() -> None:
    global _client
    if _client is not None:
        try:
            await _client.aclose()
        except Exception:  # noqa: BLE001
            pass
        _client = None
