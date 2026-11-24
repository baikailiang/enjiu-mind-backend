"""远端运行句柄：让 API 进程用「和本地句柄一样的接口」消费 worker 的事件。

`_stream_events()` / `_record_conversation_turn()` 只用到四个东西：
`run_id`、`queue.get()`、`finished.wait()`、`stop()`。这里把这四个用 Redis 实现，
调用方一行都不用改。
"""
from __future__ import annotations

import asyncio
import logging
from typing import Optional

from app.core.workflow_engine.events import WorkflowEvent
from app.runtime import events, queue as run_queue

log = logging.getLogger(__name__)

_TERMINAL_STATUS = {"completed", "failed", "stopped"}


def _run_status(run_id: int) -> str:
    from app.db.session import SessionLocal
    from app.models.workflow import WfWorkflowRun

    with SessionLocal() as db:  # type: ignore[call-arg]
        row = db.get(WfWorkflowRun, int(run_id))
        return str(row.status or "") if row is not None else "missing"


class _RemoteQueue:
    """把 Redis 事件日志伪装成 `asyncio.Queue`（只需要 get）。"""

    def __init__(self, handle: "RemoteRunHandle") -> None:
        self._handle = handle
        self._queue: asyncio.Queue[WorkflowEvent] = asyncio.Queue()
        self._started = False

    def _ensure_started(self) -> None:
        if self._started:
            return
        self._started = True
        self._handle._reader = asyncio.create_task(self._read_loop())
        self._handle._watchdog = asyncio.create_task(self._watchdog())

    async def _read_loop(self) -> None:
        run_id = self._handle.run_id
        last_id = "0-0"
        while not self._handle.finished.is_set():
            items = await events.read(run_id, last_id=last_id, block_ms=15_000)
            if not items:
                continue
            for entry_id, item in items:
                last_id = entry_id
                event = events.to_event(item)
                await self._queue.put(event)
                if events.is_terminal(event.type):
                    self._handle.finished.set()
                    return

    async def _watchdog(self) -> None:
        """兜底：worker 进程直接死掉时，事件日志不会再有终态。

        启动 30 秒后每 15 秒看两眼：运行记录已经是终态就补一个事件；
        心跳连续两轮不见，就判定执行进程已死，落库失败并补一个失败事件。
        """
        run_id = self._handle.run_id
        await asyncio.sleep(30)
        misses = 0
        while not self._handle.finished.is_set():
            status = await asyncio.to_thread(_run_status, run_id)
            if status in _TERMINAL_STATUS:
                await self._finish_from_status(status)
                return
            alive = await run_queue.heartbeat_alive(run_id)
            if alive:
                misses = 0
            else:
                misses += 1
                if misses >= 2:
                    await asyncio.to_thread(
                        _mark_failed,
                        run_id,
                        "RUNTIME_WORKER_LOST",
                        "执行进程已退出，本次运行未正常结束",
                    )
                    await self._finish_from_status("failed", "RUNTIME_WORKER_LOST")
                    return
            await asyncio.sleep(15)

    async def _finish_from_status(self, status: str, code: str = "") -> None:
        if self._handle.finished.is_set():
            return
        if status == "completed":
            event = WorkflowEvent(
                "workflow.completed", {"run_id": self._handle.run_id, "status": "completed"}
            )
        elif status == "stopped":
            event = WorkflowEvent(
                "workflow.stopped", {"run_id": self._handle.run_id, "status": "stopped"}
            )
        else:
            event = WorkflowEvent(
                "workflow.failed",
                {
                    "run_id": self._handle.run_id,
                    "status": "failed",
                    "error_code": code or "RUNTIME_ENDED",
                    "error_message": "运行已结束，但未收到完整事件",
                },
            )
        await self._queue.put(event)
        self._handle.finished.set()

    async def get(self) -> WorkflowEvent:
        self._ensure_started()
        return await self._queue.get()


def _mark_failed(run_id: int, code: str, message: str) -> None:
    from app.core.workflow_engine import runner as wf_runner

    wf_runner.mark_run_failed(run_id, code, message)


class RemoteRunHandle:
    """与 `runner.ActiveRun` 同形状，但事件来自 Redis。"""

    def __init__(self, run_id: int) -> None:
        self.run_id = int(run_id)
        self.finished = asyncio.Event()
        self.queue = _RemoteQueue(self)
        self._reader: Optional[asyncio.Task] = None
        self._watchdog: Optional[asyncio.Task] = None

    def stop(self) -> None:
        try:
            asyncio.get_running_loop().create_task(run_queue.request_cancel(self.run_id))
        except RuntimeError:
            pass

    async def close(self) -> None:
        for task in (self._reader, self._watchdog):
            if task is not None and not task.done():
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, Exception):  # noqa: BLE001
                    pass
