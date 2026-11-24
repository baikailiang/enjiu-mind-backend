"""runtime-worker：从待办表领单，执行已发布的工作流。

职责边界：
- 只做「执行」：取单 → 召回长期记忆 → 启动引擎 → 把事件写进 Redis 运行日志
- 不做鉴权、不解析 HTTP 请求（这些在 runtime-api 里已经做完）

可靠性：
- 每 20 秒续心跳 + 续任务租约；进程挂掉后，别的 worker 90 秒后接手
- 已经是终态的 run 直接确认，避免重复执行
- 全局并发用 Redis 计数（按租户），本进程再用信号量兜一层
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import socket
import time
from typing import Any, Optional

from app.core.config import settings
from app.core.workflow_engine import WorkflowEvent
from app.core.workflow_engine import runner as wf_runner
from app.runtime import events, queue as run_queue
from app.services import workflow_app_service as app_service
from app.services import workflow_memory_service as memory_service

log = logging.getLogger("app.runtime.worker")

TERMINAL = {"completed", "failed", "stopped"}


def _run_status(run_id: int) -> str:
    from app.db.session import SessionLocal
    from app.models.workflow import WfWorkflowRun

    with SessionLocal() as db:  # type: ignore[call-arg]
        row = db.get(WfWorkflowRun, int(run_id))
        return str(row.status or "") if row is not None else "missing"


async def _heartbeat_loop(
    run_id: int, msg_id: str, consumer: str, stop: asyncio.Event
) -> None:
    interval = max(5, int(getattr(settings, "RUN_HEARTBEAT_INTERVAL", 20) or 20))
    while not stop.is_set():
        await run_queue.heartbeat(run_id)
        await run_queue.renew(msg_id, consumer)
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval)
        except asyncio.TimeoutError:
            pass


async def _cancel_loop(run_id: int, holder: dict[str, Any], stop: asyncio.Event) -> None:
    while not stop.is_set():
        if await run_queue.is_cancelled(run_id):
            handle = holder.get("handle")
            if handle is not None:
                log.info("收到取消标记，停止运行：run_id=%s", run_id)
                handle.stop()
            return
        try:
            await asyncio.wait_for(stop.wait(), timeout=1.0)
        except asyncio.TimeoutError:
            pass


async def _writer_loop(run_id: int, q: asyncio.Queue, stop: asyncio.Event) -> None:
    while True:
        item = await q.get()
        if item is None:
            return
        await events.publish(run_id, item)


async def _execute(msg_id: str, fields: dict[str, str], consumer: str) -> None:
    run_id = int(fields.get("run_id") or 0)
    if not run_id:
        await run_queue.ack(msg_id)
        return

    status = await asyncio.to_thread(_run_status, run_id)
    if status in TERMINAL or status == "missing":
        # 重复投递 / 记录已删：直接确认，避免重复执行
        await run_queue.ack(msg_id)
        return

    try:
        plan_data = json.loads(fields.get("plan") or "{}")
        plan = app_service.InvokePlan(**plan_data)
    except Exception:  # noqa: BLE001
        log.exception("待办内容无法解析：msg=%s", msg_id)
        await asyncio.to_thread(
            wf_runner.mark_run_failed, run_id, "RUNTIME_BAD_JOB", "排队内容损坏"
        )
        await run_queue.ack(msg_id)
        return

    hb_stop = asyncio.Event()
    event_q: asyncio.Queue = asyncio.Queue()
    holder: dict[str, Any] = {}
    writer = asyncio.create_task(_writer_loop(run_id, event_q, hb_stop))
    # 心跳从「领到单」就开始：排队等待期间也要让 API 的看门狗知道执行进程还活着，
    # 否则等超过 45 秒会被误判成 worker 崩溃。心跳同时会给消息续租。
    hb = asyncio.create_task(_heartbeat_loop(run_id, msg_id, consumer, hb_stop))
    cancel_task: Optional[asyncio.Task] = None
    handle = None
    slot_taken = False
    # 终态事件要等「落库完成」之后再发给 API：否则 API 会先读到事件、
    # 再去数据库读结果，可能读到还没提交的 running。
    terminal_evt: Optional[WorkflowEvent] = None

    def _sink(event: WorkflowEvent) -> None:
        nonlocal terminal_evt
        if events.is_terminal(event.type):
            terminal_evt = event
        else:
            event_q.put_nowait(event)

    try:
        # 全局并发：占不到位就等（消息留在自己手上，心跳会续租）。
        waited = 0
        while True:
            if await run_queue.acquire_slot(plan.tenant_id):
                slot_taken = True
                break
            await asyncio.sleep(1)
            waited += 1
            status = await asyncio.to_thread(_run_status, run_id)
            if status in TERMINAL or status == "missing":
                return
            if waited > 600:
                await asyncio.to_thread(
                    wf_runner.mark_run_failed,
                    run_id,
                    "RUNTIME_QUEUE_TIMEOUT",
                    "排队超时，请重试",
                )
                return

        long_memory = await memory_service.recall(
            plan.tenant_id,
            plan.user_id,
            memory_service.query_from_inputs(plan.inputs),
            task_id=f"workflow:{plan.workflow_id}",
        )
        handle = await wf_runner.start_run(
            graph_dsl=plan.graph_dsl,
            inputs=plan.inputs,
            tenant_id=plan.tenant_id,
            user_id=plan.user_id,
            workflow_id=plan.workflow_id,
            source="published",
            trigger=plan.trigger,
            workflow_version_id=plan.version_id,
            app_id=plan.app_id,
            stream=plan.mode == "stream",
            conversation_id=plan.conversation_id,
            conversation_history=plan.conversation_history,
            long_memory=long_memory,
            daily_run_limit=plan.daily_run_limit,
            client_key=plan.client_key,
            existing_run_id=run_id,
            event_sink=_sink,
        )
        holder["handle"] = handle
        cancel_task = asyncio.create_task(_cancel_loop(run_id, holder, hb_stop))
        await handle.finished.wait()
        # handle.finished 在 _drive_run 的 finally 里、持久化排空之后才置位
        if terminal_evt is not None:
            await event_q.put(terminal_evt)
    except Exception as exc:  # noqa: BLE001 - 任何失败都要收口，不能留 running
        log.exception("运行失败：run_id=%s", run_id)
        code = "RUNTIME_WORKER_ERROR"
        if isinstance(exc, wf_runner.WorkflowRunLimitError):
            code = "WORKFLOW_RUN_LIMIT"
        elif isinstance(exc, wf_runner.AppDailyRunLimitError):
            code = "APP_DAILY_LIMIT"
        await asyncio.to_thread(
            wf_runner.mark_run_failed, run_id, code, str(exc)[:500]
        )
        await event_q.put(
            WorkflowEvent(
                "workflow.failed",
                {
                    "run_id": run_id,
                    "status": "failed",
                    "error_code": code,
                    "error_message": str(exc)[:500],
                },
            )
        )
    finally:
        hb_stop.set()
        if cancel_task is not None:
            cancel_task.cancel()
            try:
                await cancel_task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        try:
            await hb
        except Exception:  # noqa: BLE001
            pass
        event_q.put_nowait(None)
        await _writer_loop_done(writer)
        if slot_taken:
            await run_queue.release_slot(plan.tenant_id)
        await run_queue.ack(msg_id)
        await run_queue.clear_cancel(run_id)


async def _writer_loop_done(writer: asyncio.Task) -> None:
    try:
        await writer
    except Exception:  # noqa: BLE001
        pass


async def _main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    await run_queue.ensure_group()
    consumer = (
        f"{getattr(settings, 'RUN_QUEUE_CONSUMER_PREFIX', 'worker')}"
        f"-{socket.gethostname()}-{os.getpid()}"
    )
    concurrency = max(1, int(getattr(settings, "WORKFLOW_MAX_CONCURRENT_RUNS", 4) or 4))
    log.info(
        "runtime-worker 启动：consumer=%s 并发=%s 队列=%s",
        consumer,
        concurrency,
        settings.RUN_QUEUE_KEY,
    )

    stop = asyncio.Event()

    def _handle_signal(*_: Any) -> None:
        log.info("收到退出信号，停止领取新任务…")
        stop.set()

    for sig_name in ("SIGTERM", "SIGINT"):
        sig = getattr(signal, sig_name, None)
        if sig is None:
            continue
        try:
            signal.signal(sig, _handle_signal)
        except (ValueError, OSError):
            pass

    tasks: set[asyncio.Task] = set()
    active = 0
    last_reclaim = 0.0

    while not stop.is_set():
        now = time.monotonic()
        if now - last_reclaim > 60:
            last_reclaim = now
            try:
                stale = await run_queue.reclaim(consumer)
            except Exception:  # noqa: BLE001
                stale = []
            for msg_id, fields in stale:
                if active >= concurrency:
                    break
                active += 1

                async def _run(mid: str = msg_id, fld: dict[str, str] = fields) -> None:
                    nonlocal active
                    try:
                        await _execute(mid, fld, consumer)
                    finally:
                        active -= 1

                task = asyncio.create_task(_run())
                tasks.add(task)
                task.add_done_callback(tasks.discard)

        if active >= concurrency:
            await asyncio.sleep(0.2)
            continue

        try:
            messages = await run_queue.claim(consumer, block_ms=2000)
        except Exception:  # noqa: BLE001 - Redis 抖动：等下一轮
            log.exception("领取任务失败，2 秒后重试")
            await asyncio.sleep(2)
            continue

        for msg_id, fields in messages:
            if active >= concurrency:
                break
            active += 1

            async def _run(mid: str = msg_id, fld: dict[str, str] = fields) -> None:
                nonlocal active
                try:
                    await _execute(mid, fld, consumer)
                finally:
                    active -= 1

            task = asyncio.create_task(_run())
            tasks.add(task)
            task.add_done_callback(tasks.discard)

    if tasks:
        log.info("等待 %s 个在跑的任务收尾…", len(tasks))
        await asyncio.gather(*tasks, return_exceptions=True)
    log.info("runtime-worker 已退出")


def main() -> None:
    try:
        asyncio.run(_main())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
