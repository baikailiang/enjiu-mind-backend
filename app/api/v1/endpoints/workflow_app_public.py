"""公开工作流应用：应用详情与单请求调用。

公开调用只有一个入口：传入参数（文件也在同一个请求里）后，服务端完成
校验、文件落库、启动运行，并按工作流的流式配置返回 JSON 或 SSE。
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from typing import Annotated, Any, AsyncIterator, Optional

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session
from starlette.datastructures import UploadFile as StarletteUploadFile

from app.api.deps import get_db
from app.core import request_limits
from app.core.config import settings
from app.schemas.workflow_app import WorkflowAppOut, WorkflowAppRunResult
from app.services import workflow_app_service as app_service
from app.services import workflow_conversation_service as conversation_service

router = APIRouter(prefix="/public/apps", tags=["公开工作流应用"])
DbDep = Annotated[Session, Depends(get_db)]
log = logging.getLogger(__name__)

_TERMINAL_EVENTS = {"workflow.completed", "workflow.failed", "workflow.stopped"}
_MAX_STREAM_SECONDS = 30 * 60
_SSE_HEADERS = {
    "Cache-Control": "no-cache",
    "Connection": "keep-alive",
    "X-Accel-Buffering": "no",
}

_BACKGROUND_TASKS: set[asyncio.Task] = set()


def _on_record_done(task: asyncio.Task) -> None:
    _BACKGROUND_TASKS.discard(task)
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        log.warning("会话轮次回写任务异常：%s", exc)


async def _record_conversation_turn(plan: app_service.InvokePlan, handle) -> None:
    """运行结束后写一轮问答；SSE 断开时也能继续完成。"""
    try:
        await handle.finished.wait()
        with app_service.SessionLocal() as db:  # type: ignore[call-arg]
            payload = app_service.load_run_payload(
                db,
                tenant_id=plan.tenant_id,
                workflow_id=plan.workflow_id,
                app_id=plan.app_id,
                run_id=handle.run_id,
            )
            conversation_service.record_turn_for_run(
                db,
                conversation_id=plan.conversation_id,
                run_id=handle.run_id,
                user_content=plan.conversation_user_text,
                assistant_content=conversation_service.answer_text_from_outputs(
                    payload.get("outputs") or {}
                ),
                status=str(payload.get("status") or "failed"),
            )
    except Exception:  # noqa: BLE001 - 记忆写入失败不能影响运行结果
        log.exception("会话轮次回写失败：run_id=%s", getattr(handle, "run_id", "?"))


def _out(db: Session, app) -> WorkflowAppOut:
    return WorkflowAppOut(
        id=app.id,
        name=app.name,
        description=app.description,
        icon=app.icon,
        slug=app.slug,
        version=app.version,
        is_enabled=app.is_enabled,
        access_mode=app.access_mode,
        inputs=app_service.input_fields(db, app),
        stream_nodes=app_service.stream_nodes(db, app),
        created_at=app.created_at,
    )


def _max_request_bytes() -> int:
    try:
        return max(0, int(getattr(settings, "WORKFLOW_INPUT_MAX_REQUEST_BYTES", 0) or 0))
    except (TypeError, ValueError):
        return 0


def _check_content_length(request: Request) -> None:
    raw = request.headers.get("content-length")
    if not raw:
        return
    try:
        declared = int(raw)
    except ValueError:
        return
    limit = _max_request_bytes()
    # multipart 的分隔符和头部有少量开销，给 1MB 余量
    if limit and declared > limit + 1024 * 1024:
        raise HTTPException(
            status_code=413,
            detail=f"请求体超过上限 {limit // 1024 // 1024}MB",
        )


async def _parse_invoke_request(
    request: Request,
) -> tuple[dict[str, Any], dict[str, list[StarletteUploadFile]]]:
    content_type = (
        request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    )
    if content_type == "multipart/form-data":
        try:
            form = await request.form()
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=400, detail="无法解析 multipart 请求") from exc
        raw_inputs = form.get("inputs")
        if raw_inputs is None:
            raw_inputs = "{}"
        if not isinstance(raw_inputs, str):
            raise HTTPException(status_code=400, detail="inputs 必须是 JSON 字符串")
        try:
            inputs = json.loads(raw_inputs or "{}")
        except json.JSONDecodeError as exc:
            raise HTTPException(status_code=400, detail="inputs 不是合法的 JSON") from exc
        if not isinstance(inputs, dict):
            raise HTTPException(status_code=400, detail="inputs 必须是 JSON 对象")

        file_parts: dict[str, list[StarletteUploadFile]] = {}
        for key, value in form.multi_items():
            if isinstance(value, StarletteUploadFile):
                file_parts.setdefault(str(key), []).append(value)
            elif key != "inputs":
                raise HTTPException(status_code=400, detail=f"未知的表单字段：{key}")
        return inputs, file_parts

    if content_type in ("", "application/json"):
        try:
            payload = await request.json()
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=400, detail="请求体不是合法的 JSON") from exc
        if not isinstance(payload, dict):
            raise HTTPException(status_code=400, detail="请求体必须是 JSON 对象")
        unknown = set(payload) - {"inputs"}
        if unknown:
            raise HTTPException(
                status_code=400,
                detail=f"未知的请求字段：{'、'.join(sorted(unknown))}",
            )
        inputs = payload.get("inputs", {})
        if not isinstance(inputs, dict):
            raise HTTPException(status_code=400, detail="inputs 必须是 JSON 对象")
        return inputs, {}

    raise HTTPException(
        status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
        detail="只支持 application/json 或 multipart/form-data",
    )


async def _drain_events(handle) -> None:
    """非流式请求也要消费事件队列，避免长运行在内存里堆积。"""
    while True:
        event = await handle.queue.get()
        if event.type in _TERMINAL_EVENTS:
            return


def _sse(event: str, data: dict[str, Any]) -> str:
    return (
        f"event: {event}\n"
        f"data: {json.dumps(data, ensure_ascii=False, default=str)}\n\n"
    )


def _load_payload(plan: app_service.InvokePlan, run_id: int) -> dict[str, Any]:
    with app_service.SessionLocal() as session:  # type: ignore[call-arg]
        return app_service.load_run_payload(
            session,
            tenant_id=plan.tenant_id,
            workflow_id=plan.workflow_id,
            app_id=plan.app_id,
            run_id=run_id,
        )


async def _stream_events(handle, plan: app_service.InvokePlan) -> AsyncIterator[str]:
    started = time.monotonic()
    yield _sse("run.started", {"run_id": handle.run_id, "mode": "stream"})
    try:
        while True:
            if time.monotonic() - started > _MAX_STREAM_SECONDS:
                yield _sse(
                    "run.failed",
                    {
                        "run_id": handle.run_id,
                        "status": "failed",
                        "error_code": "API_STREAM_TIMEOUT",
                        "error_message": "流式连接时间过长，请查看应用运行记录",
                    },
                )
                return
            try:
                event = await asyncio.wait_for(handle.queue.get(), timeout=15)
            except asyncio.TimeoutError:
                yield ": ping\n\n"
                continue

            if event.type == "answer":
                node_id = str(event.payload.get("node_id") or "")
                if plan.stream_node_id and node_id != plan.stream_node_id:
                    continue
                chunk = event.payload.get("chunk")
                if isinstance(chunk, str) and chunk:
                    yield _sse("answer.delta", {"node_id": node_id, "chunk": chunk})
            elif event.type in _TERMINAL_EVENTS:
                await handle.finished.wait()
                payload = await asyncio.to_thread(_load_payload, plan, handle.run_id)
                payload["mode"] = "stream"
                run_status = str(payload.get("status") or "failed")
                event_name = (
                    "run.completed"
                    if run_status == "succeeded"
                    else "run.stopped"
                    if run_status == "stopped"
                    else "run.failed"
                )
                yield _sse(event_name, payload)
                return
    except asyncio.CancelledError:
        # 客户端断开：运行继续落库，由调用方通过运行记录查看
        raise
    except Exception:  # noqa: BLE001
        log.exception("公开应用流式输出失败：run_id=%s", handle.run_id)
        yield _sse(
            "run.failed",
            {
                "run_id": handle.run_id,
                "status": "failed",
                "error_code": "API_STREAM_ERROR",
                "error_message": "运行状态流中断",
            },
        )


@router.get("/{token}", response_model=WorkflowAppOut, summary="分享应用详情与输入表单")
def get_public_app(token: str, db: DbDep) -> WorkflowAppOut:
    app = app_service.get_app_by_token(db, token)
    if not app.is_enabled:
        raise HTTPException(status_code=404, detail="应用不存在或已停用")
    return _out(db, app)


@router.post(
    "/{token}/invoke",
    summary="调用应用：JSON 或 SSE，文件随请求一次提交",
)
async def invoke_public_app(token: str, request: Request, db: DbDep):
    mode = (request.query_params.get("mode") or "auto").strip().lower()
    stream_node_id = (request.query_params.get("stream_node_id") or "").strip() or None
    if stream_node_id and len(stream_node_id) > 64:
        raise HTTPException(status_code=400, detail="stream_node_id 过长")
    conversation_key = (request.query_params.get("conversation_id") or "").strip() or None
    if conversation_key and len(conversation_key) > 128:
        raise HTTPException(status_code=400, detail="conversation_id 过长")

    app = app_service.get_app_by_token(db, token)
    if not app.is_enabled:
        raise HTTPException(status_code=409, detail="应用已停用")
    # 先按应用做运行限流；文件请求再额外走上传限流
    request_limits.enforce_rate_limit(
        f"wf:app-invoke:{app.id}",
        limiter=request_limits.get_run_limiter(),
    )
    _check_content_length(request)
    inputs, file_parts = await _parse_invoke_request(request)
    if file_parts:
        request_limits.enforce_rate_limit(
            f"wf:app-invoke-upload:{app.id}",
            limiter=request_limits.get_upload_limiter(),
        )

    plan = await app_service.prepare_public_invoke(
        db,
        token=token,
        inputs=inputs,
        file_parts=file_parts,
        mode=mode,
        stream_node_id=stream_node_id,
        conversation_key=conversation_key,
    )
    handle = await app_service.start_invoke_run(plan)
    record_task: Optional[asyncio.Task] = None
    if plan.conversation_id:
        record_task = asyncio.create_task(_record_conversation_turn(plan, handle))
        _BACKGROUND_TASKS.add(record_task)
        record_task.add_done_callback(_on_record_done)

    if plan.mode == "json":
        drain = asyncio.create_task(_drain_events(handle))
        try:
            await handle.finished.wait()
        finally:
            drain.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await drain
        # 必须用新会话读取：MySQL REPEATABLE READ 下，请求会话的旧快照
        # 可能看不到后台任务刚提交的运行记录。
        payload = await asyncio.to_thread(_load_payload, plan, handle.run_id)
        if record_task is not None:
            await record_task
        return WorkflowAppRunResult(**payload)

    return StreamingResponse(
        _stream_events(handle, plan),
        media_type="text/event-stream",
        headers=_SSE_HEADERS,
    )
