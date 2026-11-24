"""运行待办表（Redis Stream）与全局并发计数。

一张待办表：`wf:run:queue`
- API 写入一条：run_id + 序列化后的调用计划
- worker 用消费组领取，跑完 XACK + XDEL（表不会越积越大）
- worker 每 20 秒给自己手上的单子续一次「租约」（XCLAIM idle=0），
  进程真的挂掉后，别的 worker 才能用 XAUTOCLAIM 接手 —— 否则一个跑 10 分钟的长任务
  会被误判成「没人管」而被抢走重跑。
"""
from __future__ import annotations

import json
import time
from typing import Any, Optional

from app.core.config import settings
from app.runtime import redis_client

QUEUE_KEY = settings.RUN_QUEUE_KEY
GROUP = settings.RUN_QUEUE_GROUP


class QueueUnavailable(RuntimeError):
    """Redis 不可用：调用方回退到进程内执行。"""


async def ping() -> bool:
    """队列是否可用；不可用时调用方回退到进程内执行。"""
    return await redis_client.ping()


async def ensure_group() -> None:
    try:
        await redis_client.client().xgroup_create(
            name=QUEUE_KEY, groupname=GROUP, id="0", mkstream=True
        )
    except Exception as exc:  # noqa: BLE001
        if "BUSYGROUP" in str(exc):
            return
        raise QueueUnavailable(str(exc)) from exc


async def enqueue(
    *,
    run_id: int,
    plan: dict[str, Any],
    tenant_id: int,
    app_id: int,
    attempt: int = 0,
) -> None:
    """把一次运行挂到待办表。失败抛 QueueUnavailable，由调用方回退。"""
    try:
        await redis_client.client().xadd(
            QUEUE_KEY,
            {
                "run_id": str(run_id),
                "tenant_id": str(tenant_id),
                "app_id": str(app_id),
                "attempt": str(attempt),
                "enqueued_at": str(time.time()),
                "plan": json.dumps(plan, ensure_ascii=False),
            },
        )
    except Exception as exc:  # noqa: BLE001
        raise QueueUnavailable(str(exc)) from exc


async def claim(
    consumer: str, *, block_ms: int = 2000, count: int = 1
) -> list[tuple[str, dict[str, str]]]:
    """领取新单子。返回 [(消息ID, 字段)]。"""
    res = await redis_client.client().xreadgroup(
        groupname=GROUP,
        consumername=consumer,
        streams={QUEUE_KEY: ">"},
        count=count,
        block=block_ms,
    )
    if not res:
        return []
    # redis-py 在不同版本/参数下可能返回 dict，也可能返回 [[stream, entries]]
    if isinstance(res, dict):
        entries = res.get(QUEUE_KEY, [])
    else:
        entries = []
        for item in res:
            try:
                stream, rows = item
            except (TypeError, ValueError):
                continue
            if stream == QUEUE_KEY:
                entries = rows
    return [(str(mid), fields) for mid, fields in entries]


async def reclaim(
    consumer: str, *, min_idle_ms: int = 90_000, count: int = 5
) -> list[tuple[str, dict[str, str]]]:
    """接手「上一个 worker 已经死了」的单子。"""
    client = redis_client.client()
    try:
        _next, messages, _deleted = await client.xautoclaim(
            name=QUEUE_KEY,
            groupname=GROUP,
            consumername=consumer,
            min_idle_time=min_idle_ms,
            start_id="0-0",
            count=count,
        )
        return [(str(mid), fields) for mid, fields in messages or []]
    except Exception as exc:  # noqa: BLE001
        # Redis < 6.2 没有 XAUTOCLAIM：退回 XPENDING + XCLAIM（5.0 起就支持）
        if "unknown command" not in str(exc).lower():
            return []
    try:
        pending = await client.xpending_range(
            QUEUE_KEY, GROUP, min="-", max="+", count=count
        )
        ids = [
            str(item["message_id"])
            for item in pending or []
            if int(item.get("time_since_delivered") or 0) >= min_idle_ms
        ]
        if not ids:
            return []
        rows = await client.xclaim(
            QUEUE_KEY, GROUP, consumer, min_idle_ms, ids, idle=0
        )
        return [(str(mid), fields) for mid, fields in rows or []]
    except Exception:  # noqa: BLE001
        return []


async def renew(msg_id: str, consumer: str) -> None:
    """给手上的单子续租，避免长任务被别的 worker 抢走。"""
    try:
        await redis_client.client().xclaim(
            name=QUEUE_KEY,
            groupname=GROUP,
            consumername=consumer,
            min_idle_time=0,
            message_ids=[msg_id],
            idle=0,
            justid=True,
        )
    except Exception:  # noqa: BLE001
        pass


async def ack(msg_id: str) -> None:
    try:
        pipe = redis_client.client().pipeline()
        pipe.xack(QUEUE_KEY, GROUP, msg_id)
        pipe.xdel(QUEUE_KEY, msg_id)
        await pipe.execute()
    except Exception:  # noqa: BLE001
        pass


async def length() -> int:
    try:
        return int(await redis_client.client().xlen(QUEUE_KEY))
    except Exception:  # noqa: BLE001
        return 0


# ── 全局并发（跨副本） ─────────────────────────────────────────────────────


def active_limit() -> int:
    limit = int(getattr(settings, "RUN_ACTIVE_LIMIT", 0) or 0)
    if limit <= 0:
        limit = int(getattr(settings, "WORKFLOW_MAX_CONCURRENT_RUNS", 0) or 0)
    return limit


def _active_key(tenant_id: int) -> str:
    return f"wf:run:active:{int(tenant_id)}"


async def acquire_slot(tenant_id: int) -> bool:
    """占用一个全局执行位；返回 False 表示这个租户已经满了。"""
    limit = active_limit()
    if limit <= 0:
        return True
    key = _active_key(tenant_id)
    try:
        value = int(await redis_client.client().incr(key))
        await redis_client.client().expire(key, 3600)
    except Exception:  # noqa: BLE001 - Redis 抖动不阻塞执行
        return True
    if value > limit:
        try:
            await redis_client.client().decr(key)
        except Exception:  # noqa: BLE001
            pass
        return False
    return True


async def release_slot(tenant_id: int) -> None:
    try:
        key = _active_key(tenant_id)
        value = int(await redis_client.client().decr(key))
        if value <= 0:
            await redis_client.client().delete(key)
    except Exception:  # noqa: BLE001
        pass


# ── 取消 / 心跳 ───────────────────────────────────────────────────────────


def _cancel_key(run_id: int) -> str:
    return f"wf:run:cancel:{int(run_id)}"


def _heartbeat_key(run_id: int) -> str:
    return f"wf:run:hb:{int(run_id)}"


async def request_cancel(run_id: int) -> None:
    try:
        await redis_client.client().set(_cancel_key(run_id), "1", ex=3600)
    except Exception:  # noqa: BLE001
        pass


async def is_cancelled(run_id: int) -> bool:
    try:
        return bool(await redis_client.client().exists(_cancel_key(run_id)))
    except Exception:  # noqa: BLE001
        return False


async def heartbeat(run_id: int) -> None:
    ttl = int(getattr(settings, "RUN_HEARTBEAT_TTL_SECONDS", 90) or 90)
    try:
        await redis_client.client().set(_heartbeat_key(run_id), "1", ex=ttl)
    except Exception:  # noqa: BLE001
        pass


async def heartbeat_alive(run_id: int) -> bool:
    try:
        return bool(await redis_client.client().exists(_heartbeat_key(run_id)))
    except Exception:  # noqa: BLE001
        return True  # Redis 抖动时不要误判成 worker 挂了


async def clear_cancel(run_id: int) -> Optional[bool]:
    try:
        await redis_client.client().delete(_cancel_key(run_id))
    except Exception:  # noqa: BLE001
        pass
    return None
