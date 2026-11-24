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
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from starlette.datastructures import UploadFile as StarletteUploadFile

from app.api.deps import get_db
from app.core import request_limits
from app.core.config import settings
from app.core.workflow_engine import runner as wf_runner
from app.models.workflow import WfAppMessageVote, WfWorkflowRun
from app.models.workflow_conversation import WfAppConversation, WfAppConversationTurn
from app.schemas.workflow_app import (
    WorkflowAppAuthRequest,
    WorkflowAppOut,
    WorkflowAppRunResult,
    WorkflowAppShareOut,
    WorkflowAppShareRequest,
    WorkflowAppVoteRequest,
)
from app.services import workflow_app_access as access
from app.services import workflow_app_service as app_service
from app.services import workflow_app_share_service as share_service
from app.services import workflow_conversation_service as conversation_service
from app.services.answer_stream import AnswerStreamSelector

router = APIRouter(prefix="/public/apps", tags=["公开工作流应用"])
DbDep = Annotated[Session, Depends(get_db)]
log = logging.getLogger(__name__)

_TERMINAL_EVENTS = {"workflow.completed", "workflow.failed", "workflow.stopped"}
_MAX_STREAM_SECONDS = 30 * 60
_SSE_HEADERS = {
    # no-transform：阻止 Next.js / nginx 等中间层对 SSE 做 gzip 缓冲
    "Cache-Control": "no-cache, no-transform",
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
                memory_user_id=plan.user_id,
                tenant_id=plan.tenant_id,
                app_id=plan.app_id,
                workflow_id=plan.workflow_id,
                channel=conversation_service.CHANNEL_PUBLIC,
                record_uid=plan.record_uid,
                replace_turn_id=plan.replace_turn_id,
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
        prologue=app.prologue or "",
        theme_color=app.theme_color or "",
        logo_url=app.logo_url or "",
        background_url=app.background_url or "",
        user_avatar_url=app.user_avatar_url or "",
        assistant_avatar_url=app.assistant_avatar_url or "",
        disclaimer_text=app.disclaimer_text or "",
        show_source=bool(app.show_source),
        show_history=bool(app.show_history),
        show_reasoning=bool(app.show_reasoning),
        header_text_color=app.header_text_color or "",
        locale=app.locale or "zh-CN",
        show_user_avatar=bool(app.show_user_avatar),
        show_assistant_avatar=bool(app.show_assistant_avatar),
        float_icon_url=app.float_icon_url or "",
        float_position=app_service.app_float_position(app),
        float_draggable=bool(app.float_draggable),
        show_execution_detail=bool(app.show_execution_detail),
        guide_image_url=app.guide_image_url or "",
        show_guide_image=bool(app.show_guide_image),
        allow_share_conversation=bool(app.allow_share_conversation),
        requires_access_code=bool(app.access_code_hash),
        client_daily_limit=int(app.client_daily_limit or 0),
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


async def _stream_events(
    handle,
    plan: app_service.InvokePlan,
    record_task: Optional[asyncio.Task] = None,
) -> AsyncIterator[str]:
    started = time.monotonic()
    selector = AnswerStreamSelector(
        candidates=getattr(plan, "stream_candidates", None),
        fixed_node_id=plan.stream_node_id,
    )
    yield _sse(
        "run.started",
        {
            "run_id": handle.run_id,
            "mode": "stream",
            "stream_target": selector.source,
        },
    )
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

            if event.type == "reasoning":
                payload = event.payload or {}
                reason_node = str(payload.get("node_id") or "")
                reason_chunk = str(payload.get("chunk") or "")
                allowed = (
                    reason_node == plan.stream_node_id
                    if plan.stream_node_id
                    else reason_node in {
                        str(item.get("id")) for item in plan.stream_candidates
                    }
                )
                if reason_chunk and allowed:
                    yield _sse("reasoning.delta", {"node_id": reason_node, "chunk": reason_chunk})
                continue
            if event.type == "answer":
                accepted = selector.accept(event)
                if accepted is None:
                    continue
                node_id, chunk, just_started = accepted
                if just_started:
                    yield _sse(
                        "answer.started",
                        {
                            "node_id": node_id,
                            "node_title": selector.active_node_title,
                        },
                    )
                if chunk:
                    yield _sse("answer.delta", {"node_id": node_id, "chunk": chunk})
            elif event.type in _TERMINAL_EVENTS:
                await handle.finished.wait()
                # 会话轮次先回写完成，再发终态：调用方收到 run.completed 时
                # 历史已经可见（否则下一轮续聊可能读到旧历史）。
                if record_task is not None:
                    await record_task
                payload = await asyncio.to_thread(_load_payload, plan, handle.run_id)
                payload["mode"] = "stream"
                payload["stream_target"] = selector.source
                payload["answer_node_id"] = (
                    selector.active_node_id if selector.announced else None
                )
                payload["answer_node_title"] = (
                    selector.active_node_title if selector.announced else None
                )
                if selector.conflict_node_id:
                    log.warning(
                        "公开应用检测到多个最终节点同时输出：run_id=%s active=%s conflict=%s",
                        handle.run_id,
                        selector.active_node_id,
                        selector.conflict_node_id,
                    )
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
def get_public_app(token: str, request: Request, db: DbDep) -> WorkflowAppOut:
    app = app_service.get_app_by_token(db, token)
    if not app.is_enabled:
        raise HTTPException(status_code=404, detail="应用不存在或已停用")
    access.ensure_access(app, request, require_code=False)
    return _out(db, app)


def _public_conversation(db: Session, app, conversation_key: str) -> Optional[WfAppConversation]:
    key = conversation_service.make_external_key(
        conversation_service.CHANNEL_PUBLIC, app.id, conversation_key
    )
    return db.scalar(
        select(WfAppConversation).where(
            WfAppConversation.tenant_id == int(app.tenant_id),
            WfAppConversation.app_id == int(app.id),
            WfAppConversation.channel == conversation_service.CHANNEL_PUBLIC,
            WfAppConversation.external_key == key,
        )
    )


@router.get("/{token}/messages", summary="公开会话历史（分享页/嵌入页使用）")
def list_public_messages(
    token: str,
    request: Request,
    db: DbDep,
    conversation_id: str = "",
    limit: int = 30,
) -> dict[str, Any]:
    key = str(conversation_id or "").strip()
    if not key or len(key) > 128:
        raise HTTPException(status_code=400, detail="conversation_id 不合法")
    app = app_service.get_app_by_token(db, token)
    if not app.is_enabled:
        raise HTTPException(status_code=404, detail="应用不存在或已停用")
    access.ensure_access(app, request)
    conversation = _public_conversation(db, app, key)
    if conversation is None:
        return {"conversation_id": key, "messages": []}
    size = max(1, min(int(limit or 30), 100))
    turns = list(
        db.scalars(
            select(WfAppConversationTurn)
            .where(WfAppConversationTurn.conversation_id == int(conversation.id))
            .order_by(WfAppConversationTurn.id.desc())
            .limit(size)
        ).all()
    )
    messages: list[dict[str, Any]] = []
    for turn in reversed(turns):
        created = turn.created_at.isoformat() if turn.created_at else ""
        messages.append({
            "role": "user",
            "content": str(turn.user_content or ""),
            "created_at": created,
        })
        sources: list[dict[str, Any]] = []
        reasoning = ""
        steps: list[dict[str, Any]] = []
        if turn.run_id:
            sources = app_service.load_run_knowledge_sources(
                db,
                tenant_id=int(app.tenant_id),
                app_id=int(app.id),
                run_id=int(turn.run_id),
            )
            reasoning = app_service.load_run_reasoning(
                db, tenant_id=int(app.tenant_id), run_id=int(turn.run_id)
            )
            if bool(app.show_execution_detail):
                steps = app_service.load_run_execution_steps(
                    db, tenant_id=int(app.tenant_id), run_id=int(turn.run_id)
                )
        messages.append({
            "role": "assistant",
            "content": str(turn.assistant_content or ""),
            "reasoning_content": reasoning,
            "knowledge_sources": sources,
            "execution_steps": steps,
            "record_id": str(turn.record_uid or turn.id),
            "status": str(turn.status or ""),
            "created_at": created,
        })
    return {"conversation_id": key, "messages": messages}


@router.post("/{token}/auth", summary="校验公开访问口令")
def auth_public_app(
    token: str,
    body: WorkflowAppAuthRequest,
    request: Request,
    db: DbDep,
) -> dict[str, Any]:
    app = app_service.get_app_by_token(db, token)
    if not app.is_enabled:
        raise HTTPException(status_code=404, detail="应用不存在或已停用")
    access.ensure_access(app, request, require_code=False)
    if not app.access_code_hash:
        return {"grant": "", "expires_at": 0}
    if not access.code_matches(app, body.code):
        raise HTTPException(status_code=403, detail="访问口令不正确")
    grant, expires = access.issue_grant(app)
    return {"grant": grant, "expires_at": expires}


@router.post("/{token}/records/{record_id}/vote", summary="回答点赞/点踩")
def vote_public_record(
    token: str,
    record_id: str,
    body: WorkflowAppVoteRequest,
    request: Request,
    db: DbDep,
) -> dict[str, Any]:
    app = app_service.get_app_by_token(db, token)
    if not app.is_enabled:
        raise HTTPException(status_code=404, detail="应用不存在或已停用")
    client = access.ensure_access(app, request)
    turn = conversation_service.get_turn_by_record_id(
        db, tenant_id=int(app.tenant_id), app_id=int(app.id), record_id=record_id
    )
    if turn is None:
        raise HTTPException(status_code=404, detail="回答记录不存在")
    row = db.scalar(
        select(WfAppMessageVote).where(
            WfAppMessageVote.app_id == int(app.id),
            WfAppMessageVote.record_id == str(record_id),
            WfAppMessageVote.client_key == client,
        )
    )
    if row is None:
        row = WfAppMessageVote(
            tenant_id=int(app.tenant_id),
            app_id=int(app.id),
            record_id=str(record_id),
            vote=body.vote,
            reason=body.reason,
            client_key=client,
        )
        db.add(row)
    else:
        row.vote = body.vote
        row.reason = body.reason
    db.commit()
    counts = {
        str(vote): int(count)
        for vote, count in db.execute(
            select(WfAppMessageVote.vote, func.count())
            .where(WfAppMessageVote.app_id == int(app.id))
            .group_by(WfAppMessageVote.vote)
        ).all()
    }
    return {"vote": body.vote, "counts": counts}


@router.post(
    "/{token}/shares",
    response_model=WorkflowAppShareOut,
    summary="分享当前对话（只读链接）",
)
def create_public_share(
    token: str,
    body: WorkflowAppShareRequest,
    request: Request,
    db: DbDep,
) -> WorkflowAppShareOut:
    app = app_service.get_app_by_token(db, token)
    if not app.is_enabled:
        raise HTTPException(status_code=404, detail="应用不存在或已停用")
    access.ensure_access(app, request)
    conversation = _public_conversation(db, app, body.conversation_id)
    if conversation is None:
        raise HTTPException(status_code=404, detail="会话记录不存在")
    result = share_service.create_share(db, app=app, conversation=conversation)
    return WorkflowAppShareOut(**result)


@router.get("/shares/{share_token}", summary="读取分享的对话（只读，无需应用令牌）")
def read_public_share(share_token: str, db: DbDep) -> dict[str, Any]:
    resolved = share_service.resolve_share(db, share_token)
    if resolved is None:
        raise HTTPException(status_code=404, detail="分享链接不存在或已失效")
    row, app = resolved
    return {
        "app": share_service.display_payload(app),
        "messages": share_service.load_shared_messages(
            db, app=app, conversation_id=int(row.conversation_id)
        ),
        "expires_at": row.expires_at.isoformat() if row.expires_at else None,
    }


@router.post("/{token}/runs/{run_id}/stop", summary="停止本次运行")
async def stop_public_run(token: str, request: Request, run_id: int, db: DbDep) -> dict[str, Any]:
    app = app_service.get_app_by_token(db, token)
    access.ensure_access(app, request)
    run = db.get(WfWorkflowRun, int(run_id))
    if run is None or int(run.tenant_id) != int(app.tenant_id) or int(run.app_id or 0) != int(app.id):
        raise HTTPException(status_code=404, detail="运行记录不存在")
    handle = wf_runner.get_active_run(int(run_id))
    if handle is not None:
        handle.stop()
        return {"stopped": True, "status": "stopping"}
    # 排队执行时任务在别的进程里：写一个取消标记，worker 在节点之间检查后停下
    if (settings.RUN_DISPATCH or "inline").strip().lower() == "queue":
        from app.runtime import queue as run_queue

        if str(run.status or "") in {"queued", "running"}:
            await run_queue.request_cancel(int(run_id))
            return {"stopped": True, "status": "stopping"}
    return {"stopped": False, "status": str(run.status or "")}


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
    client = access.ensure_access(app, request)
    access.check_client_daily_limit(db, app, client)
    re_chat = (request.query_params.get("re_chat") or "").strip().lower() in (
        "1", "true", "yes", "on",
    )
    chat_record_id = (request.query_params.get("chat_record_id") or "").strip() or None
    exclude_turn_id: Optional[int] = None
    replace_turn_id: Optional[int] = None
    record_uid: Optional[str] = None
    if re_chat:
        if not conversation_key or not chat_record_id:
            raise HTTPException(status_code=400, detail="重新生成需要 conversation_id 和 chat_record_id")
        conversation = _public_conversation(db, app, conversation_key)
        if conversation is None:
            raise HTTPException(status_code=400, detail="会话记录不存在")
        turn = conversation_service.get_turn_by_record_id(
            db, tenant_id=int(app.tenant_id), app_id=int(app.id), record_id=chat_record_id
        )
        if turn is None or int(turn.conversation_id) != int(conversation.id):
            raise HTTPException(status_code=400, detail="会话记录不存在")
        exclude_turn_id = int(turn.id)
        replace_turn_id = int(turn.id)
        record_uid = str(turn.record_uid or turn.id)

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
        exclude_turn_id=exclude_turn_id,
        record_uid=record_uid,
        replace_turn_id=replace_turn_id,
        client_key=client,
    )
    # 执行分派：默认进程内跑；RUN_DISPATCH=queue 时只写排队记录 + 丢进待办表。
    # Redis 不可用/入队失败自动回退到进程内，公开调用不受影响。
    handle = None
    if (settings.RUN_DISPATCH or "inline").strip().lower() == "queue":
        from app.runtime import queue as run_queue

        if await run_queue.ping():
            try:
                handle = await app_service.start_invoke_run_queued(plan)
            except run_queue.QueueUnavailable:
                log.warning("运行队列不可用，回退到进程内执行")
                handle = None
        else:
            log.warning("Redis 不可用，回退到进程内执行")
    if handle is None:
        handle = await app_service.start_invoke_run(plan)
    record_task: Optional[asyncio.Task] = asyncio.create_task(
        _record_conversation_turn(plan, handle)
    )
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
        if record_task is not None:
            await record_task
        payload = await asyncio.to_thread(_load_payload, plan, handle.run_id)
        return WorkflowAppRunResult(**payload)

    return StreamingResponse(
        _stream_events(handle, plan, record_task),
        media_type="text/event-stream",
        headers=_SSE_HEADERS,
    )
