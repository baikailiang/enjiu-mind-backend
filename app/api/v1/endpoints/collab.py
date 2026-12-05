"""桌面端的同组织协作 API。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from datetime import date
from tempfile import SpooledTemporaryFile
from typing import Annotated, Literal
from urllib.parse import quote
from uuid import UUID

import httpx
from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, Response
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field, StringConstraints
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect

from app.api.deps import get_current_active_user, get_db
from app.core.config import settings
from app.core.security import decode_access_token
from app.db.session import SessionLocal
from app.models.agent_task import TASK_STATUS_RUNNING, AgentTask, AgentTaskArtifact
from app.models.user import User
from app.services import agent_task_audit_service, collab_file_service, collab_repo_service, collab_service as collab
from app.services.agent_engine_client import make_client
from app.services.storage import get_storage

router = APIRouter(prefix="/collab", tags=["协作项目"])
DB = Annotated[Session, Depends(get_db)]
Actor = Annotated[User, Depends(get_current_active_user)]
ResourceId = Annotated[str, Path(pattern=r"^[a-f0-9]{32}$")]
ShortText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]


class ProjectCreate(BaseModel):
    name: ShortText


class MemberChange(BaseModel):
    username: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]
    role: Literal["admin", "editor", "viewer"]


class ThreadCreate(BaseModel):
    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)]


class MessageCreate(BaseModel):
    text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=8000)]
    client_request_id: UUID
    file_ids: list[Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{32}$")]] = Field(default_factory=list, max_length=8)


class LocalTeamResult(BaseModel):
    client_request_id: UUID
    text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=8000)]
    result: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=12000)]


class RetryTurn(BaseModel):
    client_request_id: UUID


class CardUpdate(BaseModel):
    expected_version: int = Field(ge=0)
    board_status: Literal["todo", "in_progress", "done"]
    assignee_id: int | None = Field(ge=1)
    due_on: date | None
    note: Annotated[str, StringConstraints(strip_whitespace=True, max_length=2000)] = ""


class InputReply(BaseModel):
    request_id: Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{32}$")]
    answer: str | None = Field(default=None, max_length=8000)
    approved: bool | None = None


class RepositoryBinding(BaseModel):
    repository: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=180)]
    branch: Annotated[str, StringConstraints(strip_whitespace=True, max_length=150)] = ""


class RepositoryJobCreate(BaseModel):
    client_request_id: UUID
    instruction: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4000)]
    paths: list[Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=240)]] = Field(min_length=1, max_length=8)
    test_profile: Literal["none", "python-unittest"] = "none"


class RepositoryPublication(BaseModel):
    patch_digest: Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]


@router.get("/projects")
def list_projects(db: DB, actor: Actor) -> dict:
    return {"items": collab.list_projects(db, actor)}


@router.post("/projects", status_code=201)
def create_project(body: ProjectCreate, db: DB, actor: Actor) -> dict:
    return collab.create_project(db, actor, body.name)


@router.get("/projects/{project_id}")
def read_project(project_id: ResourceId, db: DB, actor: Actor) -> dict:
    return collab.get_project(db, project_id, actor)


@router.get("/projects/{project_id}/repository")
def read_project_repository(project_id: ResourceId, db: DB, actor: Actor) -> dict:
    return collab_repo_service.get_repository(db, project_id, actor)


@router.put("/projects/{project_id}/repository")
def bind_project_repository(project_id: ResourceId, body: RepositoryBinding, db: DB, actor: Actor) -> dict:
    return collab_repo_service.bind_repository(db, project_id, actor, body.repository, body.branch)


@router.get("/projects/{project_id}/files")
def list_project_files(
    project_id: ResourceId, db: DB, actor: Actor,
    q: Annotated[str, Query(max_length=180)] = "", offset: Annotated[int, Query(ge=0)] = 0,
) -> dict:
    return collab_file_service.list_files(db, project_id, collab.tenant_of(actor), actor.id, q, offset)


@router.post("/projects/{project_id}/files", status_code=201)
async def upload_project_file(
    project_id: ResourceId, request: Request, db: DB, actor: Actor,
    name: Annotated[str, Query(min_length=1, max_length=180)], client_request_id: UUID,
) -> dict:
    tenant_id, user_id = collab.tenant_of(actor), actor.id
    await run_in_threadpool(collab.access_project, db, project_id, tenant_id, user_id, roles=collab.SEND_ROLES)
    await run_in_threadpool(db.rollback)
    name = collab_file_service.file_name(name)
    limit = collab_file_service.MAX_BYTES
    length = request.headers.get("content-length")
    if length and length.isdecimal() and int(length) > limit:
        raise HTTPException(413, "单个项目文件最多 32 MB")
    with SpooledTemporaryFile(max_size=1024 * 1024) as content:
        digest, size = hashlib.sha256(), 0
        try:
            async for chunk in request.stream():
                if not chunk:
                    continue
                size += len(chunk)
                if size > limit:
                    raise HTTPException(413, "单个项目文件最多 32 MB")
                digest.update(chunk)
                await run_in_threadpool(content.write, chunk)
        except ClientDisconnect as exc:
            raise HTTPException(400, "文件上传已中断") from exc
        content.seek(0)
        return await run_in_threadpool(collab_file_service.upload_file, db, project_id, tenant_id,
                                      user_id, client_request_id, name, size, digest.hexdigest(), content)


@router.get("/projects/{project_id}/files/{file_id}")
def get_project_file(project_id: ResourceId, file_id: ResourceId, db: DB, actor: Actor) -> dict:
    return collab_file_service.get_file(db, project_id, file_id, collab.tenant_of(actor), actor.id)


@router.get("/projects/{project_id}/files/{file_id}/content")
def download_project_file(project_id: ResourceId, file_id: ResourceId, db: DB, actor: Actor):
    name, size, source = collab_file_service.open_file(db, project_id, file_id, collab.tenant_of(actor), actor.id)
    db.rollback()

    def chunks():
        try:
            while chunk := source.read(collab_file_service.CHUNK_BYTES):
                yield chunk
        finally:
            source.close()

    return StreamingResponse(chunks(), media_type="application/octet-stream", background=BackgroundTask(source.close), headers={
        "Content-Disposition": "attachment; filename*=UTF-8''" + quote(name, safe=""),
        "Content-Length": str(size), "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff",
    })


@router.delete("/projects/{project_id}/files/{file_id}", status_code=204)
def remove_project_file(project_id: ResourceId, file_id: ResourceId, db: DB, actor: Actor) -> Response:
    collab_file_service.remove_file(db, project_id, file_id, collab.tenant_of(actor), actor.id)
    return Response(status_code=204)


@router.put("/projects/{project_id}/members")
def set_member(project_id: ResourceId, body: MemberChange, db: DB, actor: Actor) -> dict:
    return collab.set_member(db, project_id, actor, body.username, body.role)


@router.delete("/projects/{project_id}/members/{user_id}", status_code=204)
def remove_member(project_id: ResourceId, user_id: int, db: DB, actor: Actor) -> Response:
    collab.remove_member(db, project_id, actor, user_id)
    return Response(status_code=204)


@router.post("/projects/{project_id}/threads", status_code=201)
def create_thread(project_id: ResourceId, body: ThreadCreate, db: DB, actor: Actor) -> dict:
    return collab.create_thread(db, project_id, actor, body.title)


@router.get("/threads/{thread_id}")
def read_thread(
    thread_id: ResourceId, db: DB, actor: Actor, before: int | None = Query(default=None, ge=0)
) -> dict:
    return collab.thread_snapshot(db, thread_id, collab.tenant_of(actor), actor.id, before)


@router.get("/threads/{thread_id}/repository-jobs")
def list_repository_jobs(thread_id: ResourceId, db: DB, actor: Actor) -> dict:
    return collab_repo_service.list_jobs(db, thread_id, actor)


@router.post("/threads/{thread_id}/repository-jobs", status_code=202)
def create_repository_job(thread_id: ResourceId, body: RepositoryJobCreate, db: DB, actor: Actor) -> dict:
    return collab_repo_service.create_job(db, thread_id, actor, body.client_request_id, body.instruction, body.paths, body.test_profile)


@router.get("/threads/{thread_id}/repository-jobs/{job_id}")
def read_repository_job(thread_id: ResourceId, job_id: ResourceId, db: DB, actor: Actor) -> dict:
    return collab_repo_service.get_job(db, thread_id, job_id, actor)


@router.get("/threads/{thread_id}/repository-jobs/{job_id}/patch")
def download_repository_patch(thread_id: ResourceId, job_id: ResourceId, db: DB, actor: Actor) -> Response:
    job = collab_repo_service.get_job(db, thread_id, job_id, actor)
    if not job["patch"]:
        raise HTTPException(404, "此任务没有可下载的 diff")
    return Response(job["patch"], media_type="application/octet-stream",
                    headers={"Content-Disposition": f'attachment; filename="collab-{job_id[:8]}.patch"',
                             "Cache-Control": "private, no-store"})


@router.post("/threads/{thread_id}/repository-jobs/{job_id}/cancel", status_code=204)
def cancel_repository_job(thread_id: ResourceId, job_id: ResourceId, db: DB, actor: Actor) -> Response:
    collab_repo_service.cancel_job(db, thread_id, job_id, actor)
    return Response(status_code=204)


@router.post("/threads/{thread_id}/repository-jobs/{job_id}/draft-pr")
def publish_repository_job(thread_id: ResourceId, job_id: ResourceId, body: RepositoryPublication, db: DB, actor: Actor) -> dict:
    return collab_repo_service.publish_job(db, thread_id, job_id, actor, body.patch_digest)


@router.post("/threads/{thread_id}/messages", status_code=202)
def add_message(thread_id: ResourceId, body: MessageCreate, db: DB, actor: Actor) -> dict:
    if not settings.AGENT_TASK_ENABLED:
        raise HTTPException(503, "任务执行服务暂未启用")
    task = collab.enqueue(db, thread_id, actor, body.text, body.client_request_id, file_ids=body.file_ids)
    return {"id": task.id, "position": task.turn_index, "status": task.status}


@router.post("/threads/{thread_id}/local-team-results", status_code=201)
def publish_local_team_result(thread_id: ResourceId, body: LocalTeamResult, db: DB, actor: Actor) -> dict:
    task = collab.publish_local_team_result(db, thread_id, actor, body.text, body.result, body.client_request_id)
    return {"id": task.id}


@router.patch("/threads/{thread_id}/card")
def update_card(thread_id: ResourceId, body: CardUpdate, db: DB, actor: Actor) -> dict:
    return collab.update_card(
        db, thread_id, actor, version=body.expected_version, board_status=body.board_status,
        assignee_id=body.assignee_id, due_on=body.due_on, note=body.note,
    )


@router.post("/threads/{thread_id}/turns/{task_id}/stop", status_code=202)
def stop_turn(thread_id: ResourceId, task_id: int, db: DB, actor: Actor) -> dict:
    task = collab.stop_turn(db, thread_id, task_id, actor)
    return {"id": task.id, "status": task.status}


@router.post("/threads/{thread_id}/turns/{task_id}/retry", status_code=202)
def retry_turn(thread_id: ResourceId, task_id: int, body: RetryTurn, db: DB, actor: Actor) -> dict:
    if not settings.AGENT_TASK_ENABLED:
        raise HTTPException(503, "任务执行服务暂未启用")
    task = collab.enqueue(db, thread_id, actor, "", body.client_request_id, retry_of_id=task_id)
    return {"id": task.id, "position": task.turn_index, "status": task.status}


def _snapshot_frame(thread_id: str, tenant_id: int, user_id: int) -> tuple[str, str]:
    with SessionLocal() as db:
        snapshot = collab.thread_snapshot(db, thread_id, tenant_id, user_id)
    data = json.dumps(snapshot, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(data.encode()).hexdigest(), data


@router.get("/threads/{thread_id}/events")
async def thread_events(thread_id: ResourceId, request: Request, db: DB, actor: Actor):
    tenant_id, user_id = collab.tenant_of(actor), actor.id
    collab.access_thread(db, thread_id, tenant_id, user_id)
    db.rollback()
    cursor = request.headers.get("last-event-id", "")
    _, _, token = request.headers.get("authorization", "").partition(" ")
    expiry = (decode_access_token(token) or {}).get("exp", 0) if token else None

    async def events():
        last_id = cursor
        last_ping = time.monotonic()
        while not await request.is_disconnected():
            if expiry is not None and time.time() >= expiry:
                yield 'event: auth_expired\ndata: {}\n\n'
                return
            try:
                event_id, data = await run_in_threadpool(_snapshot_frame, thread_id, tenant_id, user_id)
            except HTTPException as exc:
                if exc.status_code not in (403, 404):
                    raise
                yield 'event: revoked\ndata: {}\n\n'
                return
            if event_id != last_id:
                yield f"id: {event_id}\nevent: snapshot\ndata: {data}\n\n"
                last_id = event_id
                last_ping = time.monotonic()
            elif time.monotonic() - last_ping >= 15:
                yield ": ping\n\n"
                last_ping = time.monotonic()
            await asyncio.sleep(1)

    return StreamingResponse(
        events(), media_type="text/event-stream",
        headers={"Cache-Control": "no-store, no-transform", "X-Accel-Buffering": "no"},
    )


@router.post("/threads/{thread_id}/turns/{task_id}/input", status_code=204)
async def reply_to_input(
    thread_id: ResourceId, task_id: int, body: InputReply, db: DB, actor: Actor,
) -> Response:
    tenant_id, user_id = collab.tenant_of(actor), actor.id
    _, role = collab.access_thread(db, thread_id, tenant_id, user_id, roles=collab.SEND_ROLES)
    task = db.get(AgentTask, task_id)
    if task is None or task.collab_thread_id != thread_id:
        raise HTTPException(404, "执行轮次不存在")
    pending = json.loads(task.pending_input_json or "{}")
    if (
        task.status != TASK_STATUS_RUNNING or not task.engine_run_id
        or task.collab_stop_requested or pending.get("request_id") != body.request_id
    ):
        raise HTTPException(409, "这条输入已处理或已失效")
    kind = pending.get("kind")
    if kind == "ask" and body.answer and body.answer.strip():
        payload = {"answer": body.answer.strip()}
    elif kind == "approval" and body.approved is not None:
        if role != "admin" and task.user_id != user_id:
            raise HTTPException(403, "只有管理员和本轮发起者可以审批")
        payload = {"approved": body.approved}
    else:
        raise HTTPException(422, "请填写当前请求需要的回答或审批结果")
    target = collab.resolve_run_target(db, task)
    if target is None:
        raise HTTPException(503, "协作任务引擎暂不可用")
    run_id = task.engine_run_id
    db.rollback()
    try:
        async with make_client(target) as client:
            result = await client.post(
                f"/v1/runs/{run_id}/input", json={**payload, "request_id": body.request_id}, timeout=10.0
            )
            if result.status_code == 409:
                raise HTTPException(409, "这条输入已处理或已失效")
            result.raise_for_status()
    except httpx.HTTPError as exc:
        raise HTTPException(502, "提交输入时无法连接任务引擎") from exc
    agent_task_audit_service.record_audit(
        db, tenant_id=tenant_id, user_id=user_id, task_id=task_id, run_id=run_id,
        event_type="task.input", action=kind, args={"thread_id": thread_id},
        dedupe_key=f"collab-input:{body.request_id}",
    )
    return Response(status_code=204)


@router.post("/threads/{thread_id}/artifacts/{artifact_id}/archive", status_code=201)
def archive_project_artifact(thread_id: ResourceId, artifact_id: int, db: DB, actor: Actor) -> dict:
    return collab_file_service.archive_artifact(db, thread_id, artifact_id, collab.tenant_of(actor), actor.id)


@router.get("/threads/{thread_id}/artifacts/{artifact_id}")
def download_artifact(thread_id: ResourceId, artifact_id: int, db: DB, actor: Actor) -> FileResponse:
    collab.access_thread(db, thread_id, collab.tenant_of(actor), actor.id)
    artifact = db.scalar(
        select(AgentTaskArtifact).join(AgentTask, AgentTask.id == AgentTaskArtifact.task_id)
        .where(
            AgentTaskArtifact.id == artifact_id, AgentTask.collab_thread_id == thread_id,
            AgentTaskArtifact.tenant_id == collab.tenant_of(actor),
        )
    )
    if artifact is None:
        raise HTTPException(404, "项目产物不存在")
    try:
        path = get_storage().localize(artifact.storage_key)
    except Exception as exc:
        raise HTTPException(503, "产物存储暂不可用") from exc
    if path is None:
        raise HTTPException(404, "产物文件不存在")
    agent_task_audit_service.record_audit(
        db, tenant_id=collab.tenant_of(actor), user_id=actor.id, task_id=artifact.task_id,
        event_type="artifact.download", action="download", args={"artifact_id": artifact.id},
    )
    return FileResponse(path, filename=artifact.name, media_type="application/octet-stream")
