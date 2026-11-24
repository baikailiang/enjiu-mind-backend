"""一次运行的事件日志（Redis Stream）。

引擎每产生一个事件（节点开始/流式片段/结束），worker 就按顺序写进
`wf:run:events:{run_id}`；`runtime-api` 从这条日志里读出来，按原来的 SSE 格式
推给浏览器。浏览器完全感知不到「执行已经换了一个进程」。

选 Stream 而不是 pub/sub：断线重连可以用最后一条的 ID 接着读，不会丢中间的片段。
"""
from __future__ import annotations

import json
from typing import Any, Iterable

from app.core.config import settings
from app.core.workflow_engine.events import WorkflowEvent
from app.runtime import redis_client

TERMINAL_EVENTS = {
    "workflow.completed",
    "workflow.failed",
    "workflow.stopped",
}


def event_key(run_id: int) -> str:
    return f"wf:run:events:{int(run_id)}"


async def publish(run_id: int, event: WorkflowEvent) -> None:
    key = event_key(run_id)
    client = redis_client.client()
    try:
        await client.xadd(
            key,
            {
                "type": event.type,
                "payload": json.dumps(event.payload or {}, ensure_ascii=False, default=str),
                "ts": str(event.ts),
            },
            maxlen=int(getattr(settings, "RUN_EVENT_MAXLEN", 20000) or 20000),
            approximate=True,
        )
        await client.expire(
            key, int(getattr(settings, "RUN_EVENT_TTL_SECONDS", 7200) or 7200)
        )
    except Exception:  # noqa: BLE001 - 写事件失败不能把运行本身带崩
        pass


async def read(
    run_id: int, *, last_id: str = "0-0", block_ms: int = 15_000
) -> list[tuple[str, dict[str, Any]]]:
    """读取 run 的事件；没有新事件时最多阻塞 block_ms。"""
    key = event_key(run_id)
    try:
        res = await redis_client.client().xread(
            streams={key: last_id}, count=200, block=block_ms
        )
    except Exception:  # noqa: BLE001
        return []
    if not res:
        return []
    if isinstance(res, dict):
        rows = res.get(key, [])
    else:
        rows = []
        for item in res:
            try:
                stream, entries = item
            except (TypeError, ValueError):
                continue
            if stream == key:
                rows = entries
    out: list[tuple[str, dict[str, Any]]] = []
    for entry_id, fields in rows:
        try:
            payload = json.loads(fields.get("payload") or "{}")
        except (TypeError, ValueError):
            payload = {}
        out.append(
            (
                str(entry_id),
                {
                    "type": str(fields.get("type") or ""),
                    "payload": payload if isinstance(payload, dict) else {},
                    "ts": float(fields.get("ts") or 0) or None,
                },
            )
        )
    return out


def to_event(item: dict[str, Any]) -> WorkflowEvent:
    return WorkflowEvent(
        type=str(item.get("type") or ""),
        payload=item.get("payload") or {},
        ts=float(item.get("ts") or 0) or 0.0,
    )


def is_terminal(event_type: str) -> bool:
    return event_type in TERMINAL_EVENTS


async def replay(run_id: int) -> Iterable[tuple[str, dict[str, Any]]]:
    """一次性读出已有事件（调试/补偿用）。"""
    key = event_key(run_id)
    try:
        entries = await redis_client.client().xrange(key, min="-", max="+", count=20000)
    except Exception:  # noqa: BLE001
        return []
    out: list[tuple[str, dict[str, Any]]] = []
    for entry_id, fields in entries or []:
        try:
            payload = json.loads(fields.get("payload") or "{}")
        except (TypeError, ValueError):
            payload = {}
        out.append(
            (
                str(entry_id),
                {
                    "type": str(fields.get("type") or ""),
                    "payload": payload if isinstance(payload, dict) else {},
                    "ts": float(fields.get("ts") or 0) or None,
                },
            )
        )
    return out
