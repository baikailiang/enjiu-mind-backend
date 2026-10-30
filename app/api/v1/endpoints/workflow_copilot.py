"""工作流 AI 编排 API：会话、事件流、预览应用与多轮消息。"""
from __future__ import annotations

import asyncio
import json
from typing import Annotated, Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from fastapi.responses import JSONResponse, StreamingResponse
from sqlalchemy.orm import Session

from app.api.deps import get_current_active_user, get_db
from app.api.v1.endpoints.workflows import get_tenant_context
from app.core import request_limits
from app.models.user import User
from app.models.workflow_copilot import WfCopilotMessage, WfCopilotTurn
from app.schemas.workflow import (
    CopilotApplyRequest,
    CopilotMessageCreate,
    CopilotMessageOut,
    CopilotSessionCreate,
    CopilotSessionDetail,
    CopilotSessionOut,
    CopilotTurnOut,
)
from app.services import workflow_copilot_service as copilot
from app.services.workflow_service import TenantContext

router = APIRouter(prefix="/workflows/copilot", tags=["工作流"])

DbDep = Annotated[Session, Depends(get_db)]
UserDep = Annotated[User, Depends(get_current_active_user)]
TenantDep = Annotated[TenantContext, Depends(get_tenant_context)]


def _enforce_copilot_rate_limit(ctx: TenantDep, user: UserDep) -> None:
    request_limits.enforce_rate_limit(
        f"wf:copilot:{ctx.tenant_id}:{user.id}",
        limiter=request_limits.get_copilot_limiter(),
    )


def _copilot_error(exc: copilot.CopilotError) -> JSONResponse:
    """业务校验失败：`detail` 保持中文原文（前端按字符串解析，行为不变），
    额外带上稳定的 `code`，供前端按错误码编程匹配（真机缺陷 DEFECT-01）。
    """
    return JSONResponse(
        status_code=400,
        content={
            "detail": exc.message,
            "code": exc.code,
            "suggestion": exc.suggestion,
        },
    )


def _detail(session, tenant_id: int, db: Session) -> CopilotSessionDetail:
    base = CopilotSessionOut.model_validate(session).model_dump()
    working = None
    if session.working_graph_json:
        try:
            working = json.loads(session.working_graph_json)
        except (TypeError, ValueError):
            working = None
    messages = [
        CopilotMessageOut.model_validate(item)
        for item in db.query(WfCopilotMessage)
        .filter(
            WfCopilotMessage.session_id == session.id,
            WfCopilotMessage.tenant_id == tenant_id,
        )
        .order_by(WfCopilotMessage.id.asc())
        .limit(200)
        .all()
    ]
    turns = [
        CopilotTurnOut.model_validate(item)
        for item in db.query(WfCopilotTurn)
        .filter(
            WfCopilotTurn.session_id == session.id,
            WfCopilotTurn.tenant_id == tenant_id,
        )
        .order_by(WfCopilotTurn.turn_no.asc())
        .limit(100)
        .all()
    ]
    clarification = None
    if session.plan_json:
        try:
            plan = json.loads(session.plan_json)
            value = plan.get("clarification") if isinstance(plan, dict) else None
            if isinstance(value, dict) and value.get("question"):
                clarification = value
        except (TypeError, ValueError):
            clarification = None
    return CopilotSessionDetail(
        **base,
        working_graph=working,
        messages=messages,
        turns=turns,
        clarification=clarification,
    )


@router.post(
    "/sessions",
    response_model=CopilotSessionOut,
    dependencies=[Depends(_enforce_copilot_rate_limit)],
    summary="创建 AI 编排会话（新建或修改已有工作流）",
)
def create_session(
    body: CopilotSessionCreate,
    db: DbDep,
    ctx: TenantDep,
    user: UserDep,
) -> CopilotSessionOut | JSONResponse:
    try:
        session = copilot.create_session(
            db,
            tenant_id=ctx.tenant_id,
            user_id=user.id,
            prompt=body.prompt,
            client_session_id=body.client_session_id,
            mode=body.mode,
            workflow_id=body.workflow_id,
            scope_node_id=body.scope_node_id,
        )
    except copilot.CopilotError as exc:
        return _copilot_error(exc)
    return CopilotSessionOut.model_validate(session)


@router.get("/sessions/{session_id}", response_model=CopilotSessionDetail, summary="查询 AI 编排会话")
def get_session(
    session_id: int,
    db: DbDep,
    ctx: TenantDep,
    user: UserDep,
) -> CopilotSessionDetail:
    session = copilot.get_session(
        db, tenant_id=ctx.tenant_id, user_id=user.id, session_id=session_id
    )
    detail = _detail(session, ctx.tenant_id, db)
    db.close()
    return detail


@router.get(
    "/sessions/{session_id}/messages",
    response_model=list[CopilotMessageOut],
    summary="查询多轮对话消息",
)
def get_messages(
    session_id: int,
    db: DbDep,
    ctx: TenantDep,
    user: UserDep,
) -> list[CopilotMessageOut]:
    copilot.get_session(db, tenant_id=ctx.tenant_id, user_id=user.id, session_id=session_id)
    return [
        CopilotMessageOut.model_validate(item)
        for item in db.query(WfCopilotMessage)
        .filter(
            WfCopilotMessage.session_id == session_id,
            WfCopilotMessage.tenant_id == ctx.tenant_id,
        )
        .order_by(WfCopilotMessage.id.asc())
        .limit(200)
        .all()
    ]


@router.post(
    "/sessions/{session_id}/messages",
    response_model=CopilotSessionOut,
    summary="追加一轮多轮修改",
)
def post_message(
    session_id: int,
    body: CopilotMessageCreate,
    db: DbDep,
    ctx: TenantDep,
    user: UserDep,
) -> CopilotSessionOut | JSONResponse:
    try:
        session = copilot.add_message(
            session_id,
            ctx.tenant_id,
            user.id,
            body.prompt,
            scope_node_id=body.scope_node_id,
        )
    except copilot.CopilotError as exc:
        return _copilot_error(exc)
    return CopilotSessionOut.model_validate(session)


@router.post(
    "/sessions/{session_id}/stream",
    summary="实时生成/修改工作流（SSE，支持 after_seq 续传）",
)
async def stream_session(
    session_id: int,
    db: DbDep,
    ctx: TenantDep,
    user: UserDep,
    after_seq: int = Query(default=0, ge=0),
    last_event_id: Optional[str] = Header(default=None, alias="Last-Event-ID"),
) -> StreamingResponse:
    copilot.get_session(db, tenant_id=ctx.tenant_id, user_id=user.id, session_id=session_id)
    tenant_id = ctx.tenant_id
    user_id = user.id
    db.close()
    if last_event_id and str(last_event_id).isdigit():
        after_seq = max(after_seq, int(last_event_id))
    try:
        await copilot.ensure_generation_started(session_id, tenant_id, user_id)
    except HTTPException:
        raise

    async def event_gen():
        cursor = after_seq
        idle_ticks = 0
        while True:
            events = await asyncio.to_thread(
                copilot.get_events, session_id, tenant_id, cursor
            )
            for row in events:
                cursor = int(row.seq)
                yield (
                    f"id: {row.seq}\n"
                    f"event: {row.event_type}\n"
                    f"data: {row.payload_json}\n\n"
                )
                if copilot.is_terminal_event(row.event_type):
                    return
            snapshot = await asyncio.to_thread(copilot._session_snapshot, session_id)
            if snapshot is not None:
                terminal = copilot._terminal_event_type(snapshot["status"])
                if terminal is not None:
                    # 状态和事件不是同一行写进去的：状态变为终态时，同轮事件
                    # （clarification / graph.preview）可能刚提交。先补读一次，
                    # 避免合成的终态帧抢在事件前把订阅关掉。
                    await asyncio.sleep(0.2)
                    pending = await asyncio.to_thread(
                        copilot.get_events, session_id, tenant_id, cursor
                    )
                    if pending:
                        continue
                    # 终端事件可能已被续传游标跨过：补一帧，前端才能结束
                    payload = copilot._terminal_payload(snapshot["status"], snapshot)
                    yield (
                        f"event: {terminal}\n"
                        f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
                    )
                    return
            idle_ticks += 1
            if idle_ticks % 60 == 0:
                yield ": ping\n\n"
            await asyncio.sleep(0.25)

    return StreamingResponse(
        event_gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache, no-transform", "Connection": "keep-alive", "X-Accel-Buffering": "no"},
    )


@router.post(
    "/sessions/{session_id}/stop",
    summary="停止 AI 编排生成",
)
async def stop_session(
    session_id: int,
    db: DbDep,
    ctx: TenantDep,
    user: UserDep,
) -> dict:
    await copilot.stop_generation(session_id, ctx.tenant_id, user.id)
    return {"msg": "stopping"}


@router.post(
    "/sessions/{session_id}/apply",
    summary="应用预览中的工作流修改",
)
def apply_session(
    session_id: int,
    body: CopilotApplyRequest,
    db: DbDep,
    ctx: TenantDep,
    user: UserDep,
) -> dict:
    revision = copilot.apply_preview(
        session_id,
        ctx.tenant_id,
        user.id,
        expected_revision=body.expected_revision,
    )
    return {"revision": revision}


@router.post(
    "/sessions/{session_id}/reject",
    summary="放弃预览中的工作流修改",
)
def reject_session(
    session_id: int,
    db: DbDep,
    ctx: TenantDep,
    user: UserDep,
) -> dict:
    copilot.reject_preview(session_id, ctx.tenant_id, user.id)
    return {"msg": "rejected"}


@router.post(
    "/sessions/{session_id}/turns/{turn_no}/undo",
    summary="撤销某一轮已应用的 AI 修改",
)
def undo_turn(
    session_id: int,
    turn_no: int,
    db: DbDep,
    ctx: TenantDep,
    user: UserDep,
) -> dict:
    revision = copilot.undo_turn(session_id, ctx.tenant_id, user.id, turn_no)
    return {"revision": revision}
