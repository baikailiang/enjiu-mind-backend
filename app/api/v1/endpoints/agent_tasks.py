"""通用智能体任务：创建、列表、详情、SSE、停止。

与文档智能体问答分开：
- 文档问答绑定导入任务/知识地图，失败可降级 RAG；
- 通用任务只需要“输入 → 计划/工具/回答 → 终态”，由独立 task-agent 执行。
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import json
import logging
import time
from typing import Annotated, Any, AsyncIterator, Optional

from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, Response, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.api.deps import PermissionDep, get_current_active_user, get_db
from app.core.config import settings
from app.core.path_redaction import redact_internal_paths
from app.db.session import SessionLocal
from app.models.agent_task import (
    TASK_STATUS_COMPLETED,
    TASK_STATUS_FAILED,
    TASK_STATUS_QUEUED,
    TASK_STATUS_RUNNING,
    TASK_STATUS_STOPPED,
    AgentTask,
    AgentTaskArtifact,
)
from app.models.ai_model import AiModel
from app.models.user import User
from app.services import (
    agent_definition_service,
    agent_engine_registry,
    agent_task_audit_service,
    agent_task_quota_service,
    agent_task_service,
    ai_model_service,
    security_policy_service,
    team_router_service,
)
from app.services.agent_task_quota_service import AgentTaskQuotaExceeded
from app.services.agent_engine_client import engine_ready, make_client
from app.services.storage import get_storage

log = logging.getLogger(__name__)

router = APIRouter(prefix="/agent-tasks", tags=["通用智能体任务"])

ACTIVE_STATUSES = (TASK_STATUS_QUEUED, TASK_STATUS_RUNNING)

_SHELL_TOOL_NAMES = {"bash", "pwsh", "shell", "terminal", "code_execute"}
_WRITE_TOOL_NAMES = {"write", "edit", "str_replace_editor", "office_create"}


def _scope_within(scope: str, parents: list[str]) -> bool:
    base = scope.strip().strip("/")
    return any(
        parent.strip().strip("/") in (".", "") or base == parent.strip().strip("/")
        or base.startswith(f"{parent.strip().strip('/')}/")
        for parent in parents
    )
TERMINAL_STATUSES = (TASK_STATUS_COMPLETED, TASK_STATUS_FAILED, TASK_STATUS_STOPPED)


class AgentTaskAttachment(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    content_base64: str = Field(min_length=1, max_length=20_000_000)
    size: int = Field(default=0, ge=0, le=8 * 1024 * 1024)


class AgentTaskCreate(BaseModel):
    model_config = ConfigDict(protected_namespaces=())

    input: str = Field(min_length=1, max_length=8000)
    client_request_id: Optional[str] = Field(default=None, max_length=64)
    permission_mode: str = Field(default="default", max_length=16)
    model_id: Optional[int] = Field(default=None, ge=1)
    attachments: list[AgentTaskAttachment] = Field(default_factory=list, max_length=8)
    attachment_ids: list[int] = Field(default_factory=list, max_length=8)


class AgentTaskInput(BaseModel):
    answer: Optional[str] = Field(default=None, max_length=4000)
    approved: Optional[bool] = None
    comment: str = Field(default="", max_length=2000)


class AgentTaskContinue(BaseModel):
    model_config = ConfigDict(protected_namespaces=())

    input: str = Field(min_length=1, max_length=8000)
    client_request_id: Optional[str] = Field(default=None, max_length=64)
    model_id: Optional[int] = Field(default=None, ge=1)
    attachments: list[AgentTaskAttachment] = Field(default_factory=list, max_length=8)
    attachment_ids: list[int] = Field(default_factory=list, max_length=8)


def _attachments_payload(items: list[AgentTaskAttachment]) -> list[dict[str, Any]]:
    """旧版 Base64 附件参数；新链路使用 attachment_ids。"""
    result: list[dict[str, Any]] = []
    total = 0
    for item in items:
        try:
            raw = base64.b64decode(item.content_base64, validate=True)
        except (ValueError, binascii.Error) as exc:
            raise HTTPException(status_code=422, detail=f"附件编码无效：{item.name}") from exc
        if len(raw) > 8 * 1024 * 1024:
            raise HTTPException(status_code=413, detail=f"附件过大：{item.name}")
        total += len(raw)
        if total > 20 * 1024 * 1024:
            raise HTTPException(status_code=413, detail="附件总大小不能超过 20MB")
        result.append(
            {
                "name": item.name,
                "content_base64": item.content_base64,
                "size": len(raw),
            }
        )
    return result


def _merge_attachment_payloads(
    legacy: list[dict[str, Any]], stored: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    merged = [*legacy, *stored]
    if len(merged) > agent_task_service.MAX_ATTACHMENTS_PER_TASK:
        raise HTTPException(
            status_code=422,
            detail=f"每轮最多 {agent_task_service.MAX_ATTACHMENTS_PER_TASK} 个附件",
        )
    total = sum(int(item.get("size") or 0) for item in merged)
    if total > agent_task_service.MAX_ATTACHMENTS_TOTAL_BYTES:
        raise HTTPException(status_code=413, detail="附件总大小不能超过 20MB")
    return merged


def _resolve_stored_attachments(
    db: Session,
    *,
    attachment_ids: list[int],
    tenant_id: int,
    user_id: int,
    thread_id: Optional[int],
) -> tuple[list[Any], list[dict[str, Any]]]:
    try:
        rows = agent_task_service.validate_attachments(
            db,
            attachment_ids=attachment_ids,
            tenant_id=tenant_id,
            user_id=user_id,
            thread_id=thread_id,
        )
        payloads = agent_task_service.attachment_payloads(rows)
    except agent_task_service.AttachmentNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except agent_task_service.AttachmentLimitError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 - 存储不可用时给明确错误
        log.warning("读取任务附件失败", exc_info=True)
        raise HTTPException(status_code=503, detail="附件存储暂不可用") from exc
    return rows, payloads


@router.post("/attachments", status_code=201)
async def upload_agent_task_attachment(
    db: Annotated[Session, Depends(get_db)],
    ctx: PermissionDep,
    user: Annotated[User, Depends(get_current_active_user)],
    file: UploadFile = File(...),
) -> dict[str, Any]:
    """上传任务附件到对象存储；文件本体不进入数据库。"""
    data = await file.read(agent_task_service.MAX_ATTACHMENT_BYTES + 1)
    if not data:
        raise HTTPException(status_code=422, detail="附件内容为空")
    if len(data) > agent_task_service.MAX_ATTACHMENT_BYTES:
        raise HTTPException(status_code=413, detail="单个附件不能超过 8MB")
    try:
        row = agent_task_service.store_attachment(
            db,
            tenant_id=ctx.tenant_id,
            user_id=user.id,
            name=file.filename or "attachment",
            mime=file.content_type or "",
            data=data,
        )
    except agent_task_service.AttachmentLimitError as exc:
        raise HTTPException(status_code=413, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        log.warning("任务附件上传失败", exc_info=True)
        raise HTTPException(status_code=503, detail="附件存储暂不可用") from exc
    return agent_task_service.serialize_attachment(row)


@router.get("/{task_id}/attachments")
def list_agent_task_attachments(
    task_id: int,
    db: Annotated[Session, Depends(get_db)],
    ctx: PermissionDep,
) -> dict[str, Any]:
    task = _get_owned_or_404(db, task_id, ctx)
    return {
        "items": [
            agent_task_service.serialize_attachment(row)
            for row in agent_task_service.list_task_attachments(db, task.id)
        ]
    }


@router.get("/threads/{thread_id}/attachments")
def list_agent_thread_attachments(
    thread_id: int,
    db: Annotated[Session, Depends(get_db)],
    ctx: PermissionDep,
) -> dict[str, Any]:
    return {
        "items": [
            agent_task_service.serialize_attachment(row)
            for row in agent_task_service.list_thread_attachments(
                db,
                tenant_id=ctx.tenant_id,
                user_id=ctx.user_id,
                thread_id=thread_id,
            )
        ]
    }


@router.get("/attachments/{attachment_id}/download")
def download_agent_task_attachment(
    attachment_id: int,
    db: Annotated[Session, Depends(get_db)],
    ctx: PermissionDep,
    user: Annotated[User, Depends(get_current_active_user)],
) -> FileResponse:
    row = agent_task_service.get_attachment(
        db, attachment_id, tenant_id=ctx.tenant_id, user_id=user.id
    )
    if row is None:
        raise HTTPException(status_code=404, detail="附件不存在")
    try:
        path = get_storage().localize(row.storage_key)
    except Exception as exc:  # noqa: BLE001
        log.warning("附件存储读取失败", exc_info=True)
        raise HTTPException(status_code=503, detail="附件存储暂不可用") from exc
    if path is None:
        raise HTTPException(status_code=404, detail="附件文件不存在")
    return FileResponse(
        path,
        media_type=row.mime or "application/octet-stream",
        filename=row.name,
    )


@router.get("/attachments/{attachment_id}/content")
def read_agent_task_attachment_content(
    attachment_id: int,
    db: Annotated[Session, Depends(get_db)],
    ctx: PermissionDep,
    user: Annotated[User, Depends(get_current_active_user)],
) -> Response:
    row = agent_task_service.get_attachment(
        db, attachment_id, tenant_id=ctx.tenant_id, user_id=user.id
    )
    if row is None:
        raise HTTPException(status_code=404, detail="附件不存在")
    if agent_task_service.artifact_kind_for(row.name) not in ("md", "txt"):
        raise HTTPException(status_code=415, detail="该附件不支持文本预览")
    try:
        handle = get_storage().open(row.storage_key)
        try:
            data = handle.read(2 * 1024 * 1024)
        finally:
            handle.close()
    except Exception as exc:  # noqa: BLE001
        log.warning("附件存储读取失败", exc_info=True)
        raise HTTPException(status_code=503, detail="附件存储暂不可用") from exc
    return Response(
        content=data.decode("utf-8", errors="replace"),
        media_type="text/plain; charset=utf-8",
    )


def _sse(event: str, data: dict[str, Any], event_id: Optional[int] = None) -> str:
    lines: list[str] = []
    if event_id is not None:
        lines.append(f"id: {event_id}")
    lines.append(f"event: {event}")
    lines.append(f"data: {json.dumps(data, ensure_ascii=False)}")
    return "\n".join(lines) + "\n\n"


def _target_or_503(db: Session, tenant_id: int):
    if not settings.AGENT_TASK_ENABLED:
        raise HTTPException(status_code=503, detail="任务服务暂未启用")
    target = agent_engine_registry.resolve_task_target(db, tenant_id)
    if target is None:
        raise HTTPException(status_code=503, detail="任务服务暂不可用")
    return target


def _team_target_or_503():
    """Team 使用独立引擎，避免 Team 模式/工具影响普通 task-agent。"""
    url = str(settings.AGENT_TEAM_ENGINE_URL or "").strip()
    if not url:
        raise HTTPException(status_code=503, detail="团队服务暂未启用")
    return agent_engine_registry.AgentEngineTarget(
        instance_id=None,
        base_url=url.rstrip("/"),
        token=str(settings.AGENT_TEAM_ENGINE_TOKEN or "").strip(),
        agent_id=settings.AGENT_TEAM_AGENT_ID or "team-agent",
    )


def _target_for_task(db: Session, tenant_id: int, team_json: Optional[str]):
    return _team_target_or_503() if team_json else _target_or_503(db, tenant_id)


def _scopes_overlap(left: list[str], right: list[str]) -> bool:
    def covers(scope: str, path: str) -> bool:
        base = scope.strip("/")
        return base == "." or path == base or path.startswith(f"{base}/")

    for a in left:
        for b in right:
            if covers(a, b) or covers(b, a):
                return True
    return False


def _member_model(
    db: Session, tenant_id: int, model_id: Optional[int]
) -> Optional[dict[str, Any]]:
    """成员模型：只透传 provider/model，不把 API Key 写进任务快照。"""
    if not model_id:
        return None
    record = db.get(AiModel, int(model_id))
    if (
        record is None
        or record.model_type != "llm"
        or record.tenant_id not in (0, tenant_id)
        # 平台模型还要求本租户有有效授权；本组织模型要求同租户（上面已判）
        or not ai_model_service.is_model_usable(db, record, tenant_id)
    ):
        return None
    vendor = (record.vendor or "").strip().lower()
    if vendor in ("", "deepseek", "deepseek-official"):
        provider = "deepseek-official"
    else:
        mapping = {}
        for item in (settings.AGENT_TEAM_PROVIDER_MAP or "").split(","):
            if "=" in item:
                key, value = item.split("=", 1)
                mapping[key.strip().lower()] = value.strip()
        provider = mapping.get(vendor, "")
        if not provider:
            # 未配置该厂商的引擎路由时回退到任务模型，避免把 Key 塞进任务快照。
            return None
    return {"provider": provider, "model": record.model_name}


def _team_config(
    db: Session, tenant_id: int, ids: list[str]
) -> dict[str, Any]:
    try:
        members = agent_definition_service.resolve_team_members(db, tenant_id, ids)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    for index, member in enumerate(members):
        for other in members[index + 1:]:
            if _scopes_overlap(
                list(member.get("write_scopes") or []),
                list(other.get("write_scopes") or []),
            ):
                raise HTTPException(
                    status_code=400,
                    detail=(
                        f"成员 {member['id']} 与 {other['id']} 的写入范围重叠，"
                        "请拆分目录后再组队"
                    ),
                )
    payload_members: list[dict[str, Any]] = []
    team_approvals: set[str] = set()
    for item in members:
        policy = security_policy_service.effective_agent(db, tenant_id, item["id"])
        team_approvals.update(policy["approval"]["required_for"])
        tools = list(item.get("tools") or [])
        scopes = list(item.get("write_scopes") or [])
        deny = set(policy["tools"]["deny"])
        allow = set(policy["tools"]["allow"])
        tools = [name for name in tools if name not in deny]
        if allow:
            tools = [name for name in tools if name in allow]
        if not policy["execution"]["shell"]:
            tools = [name for name in tools if name not in _SHELL_TOOL_NAMES]
        if not policy["execution"]["editor"]:
            tools = [name for name in tools if name not in _WRITE_TOOL_NAMES]
        if policy["read_only"]:
            tools = [
                name for name in tools
                if name not in _WRITE_TOOL_NAMES and name not in _SHELL_TOOL_NAMES
            ]
            scopes = []
        elif policy["write_scopes"]:
            scopes = [scope for scope in scopes if _scope_within(scope, policy["write_scopes"])]
        payload_members.append({
            "id": item["id"],
            "name": item["name"],
            "description": item["description"],
            "persona": item["persona"],
            "write_scopes": scopes,
            "tools": tools,
            "read_only": bool(item.get("read_only")) or bool(policy["read_only"]),
            "output_contract": item.get("output_contract") or {},
            "model_id": item.get("model_id"),
            "model": _member_model(db, tenant_id, item.get("model_id")),
            "max_tokens": item.get("max_tokens"),
            "version": item.get("version"),
        })
    return {
        "enabled": True,
        "lead_id": "team-lead",
        "members": payload_members,
        "approval_required_for": sorted(team_approvals),
    }


@router.get("/team-agents", summary="可加入团队的智能体")
def list_team_agents(
    db: Annotated[Session, Depends(get_db)],
    user: Annotated[User, Depends(get_current_active_user)],
    ctx: PermissionDep,
) -> dict[str, Any]:
    agent_definition_service.ensure_seed(db, ctx.tenant_id, user_id=user.id)
    items = agent_definition_service.list_definitions(
        db, ctx.tenant_id, published_only=True, team_only=True
    )
    return {
        "items": [
            {
                "id": item["slug"],
                "name": item["name"],
                "role": item["role"],
                "description": item["description"],
                "tools": item["tools"],
                "write_scopes": item["write_scopes"],
                "read_only": item["read_only"],
            }
            for item in items
        ]
    }


def _get_owned_or_404(
    db: Session, task_id: int, ctx: PermissionDep
) -> AgentTask:
    task = agent_task_service.get_owned(
        db, task_id, tenant_id=ctx.tenant_id, user_id=ctx.user_id
    )
    if task is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    return task


def _resolve_model_or_400(
    db: Session, model_id: Optional[int], ctx: PermissionDep
):
    """显式选择的模型不可用时报 400；未选择时回落到模型中心默认模型。"""
    record = ai_model_service.resolve_agent_model(db, model_id, ctx)
    if model_id is not None and record is None:
        raise HTTPException(status_code=400, detail="选择的模型不可用")
    return record


def _ensure_team_quota(db: Session, tenant_id: int, user_id: int) -> None:
    active_team = db.scalar(
        select(func.count())
        .select_from(AgentTask)
        .where(
            AgentTask.tenant_id == tenant_id,
            AgentTask.user_id == user_id,
            AgentTask.team_json.isnot(None),
            AgentTask.status.in_(ACTIVE_STATUSES),
        )
    ) or 0
    if (
        settings.AGENT_TEAM_MAX_ACTIVE_PER_USER > 0
        and active_team >= settings.AGENT_TEAM_MAX_ACTIVE_PER_USER
    ):
        raise HTTPException(
            status_code=429,
            detail=(
                "同时运行的团队任务已达上限 "
                f"({settings.AGENT_TEAM_MAX_ACTIVE_PER_USER})，请等待完成或停止后再试"
            ),
            headers={"Retry-After": "60"},
        )
    if settings.AGENT_TEAM_MAX_ACTIVE_PER_TENANT > 0:
        tenant_active = db.scalar(
            select(func.count())
            .select_from(AgentTask)
            .where(
                AgentTask.tenant_id == tenant_id,
                AgentTask.team_json.isnot(None),
                AgentTask.status.in_(ACTIVE_STATUSES),
            )
        ) or 0
        if tenant_active >= settings.AGENT_TEAM_MAX_ACTIVE_PER_TENANT:
            raise HTTPException(
                status_code=429,
                detail=(
                    "租户团队任务并发已达上限 "
                    f"({settings.AGENT_TEAM_MAX_ACTIVE_PER_TENANT})"
                ),
                headers={"Retry-After": "60"},
            )


@router.post("", status_code=201)
async def create_agent_task(
    body: AgentTaskCreate,
    request: Request,
    db: Annotated[Session, Depends(get_db)],
    user: Annotated[User, Depends(get_current_active_user)],
    ctx: PermissionDep,
) -> dict[str, Any]:
    text = body.input.strip()
    if not text:
        raise HTTPException(status_code=422, detail="任务内容不能为空")
    attachments = _attachments_payload(body.attachments)
    client_ip = request.client.host if request.client else ""

    # 幂等重放不能消耗配额，也不能重复审计
    if body.client_request_id:
        existing = agent_task_service.get_by_client_request_id(
            db, user_id=user.id, client_request_id=body.client_request_id
        )
        if existing is not None:
            target = _target_for_task(db, ctx.tenant_id, existing.team_json)
            if existing.engine_run_id and existing.status in ACTIVE_STATUSES:
                after = agent_task_service.last_engine_seq(
                    db, existing.id, existing.engine_run_id
                )
                agent_task_service.start_watcher(
                    existing.id, target, existing.engine_run_id, after=after
                )
            return agent_task_service.serialize(existing)

    model_record = _resolve_model_or_400(db, body.model_id, ctx)
    team_payload: dict[str, Any] = {}
    team_target = None
    if settings.AGENT_TEAM_AUTO_ENABLED and settings.AGENT_TEAM_ENGINE_URL:
        agent_definition_service.ensure_seed(db, ctx.tenant_id, user_id=user.id)
        decision = await team_router_service.decide_team(
            db,
            ctx.tenant_id,
            text,
            team_router_service.build_llm_config(model_record),
            timeout_s=settings.AGENT_TEAM_AUTO_TIMEOUT_S,
        )
        if decision:
            try:
                candidate = _team_target_or_503()
                if await engine_ready(candidate):
                    _ensure_team_quota(db, ctx.tenant_id, user.id)
                    team_payload = _team_config(
                        db, ctx.tenant_id, decision["member_ids"]
                    )
                    team_payload["auto"] = True
                    team_payload["reason"] = decision["reason"]
                    team_target = candidate
            except HTTPException:
                # 自动组队失败时回退单 Agent，不能把正常任务打成 503/429。
                team_payload = {}
                team_target = None
    target = team_target or _target_or_503(db, ctx.tenant_id)
    if not await engine_ready(target):
        raise HTTPException(status_code=503, detail="团队服务暂不可用" if team_payload else "任务服务暂不可用")

    stored_rows, stored_payloads = _resolve_stored_attachments(
        db,
        attachment_ids=body.attachment_ids,
        tenant_id=ctx.tenant_id,
        user_id=user.id,
        thread_id=None,
    )
    attachments = _merge_attachment_payloads(attachments, stored_payloads)

    try:
        agent_task_quota_service.admit_run(
            db, tenant_id=ctx.tenant_id, user_id=user.id
        )
    except AgentTaskQuotaExceeded as exc:
        raise HTTPException(
            status_code=429,
            detail=exc.message,
            headers=exc.headers(),
        ) from exc

    try:
        task, created = agent_task_service.create_task(
            db,
            tenant_id=ctx.tenant_id,
            user_id=user.id,
            input_text=text,
            client_request_id=body.client_request_id,
            target=target,
            permission_mode=body.permission_mode or "default",
            model_id=model_record.id if model_record is not None else None,
            model_name=model_record.model_name if model_record is not None else None,
            team_json=json.dumps(team_payload, ensure_ascii=False) if team_payload else None,
        )
    except Exception:
        agent_task_quota_service.refund_run(
            db, tenant_id=ctx.tenant_id, user_id=user.id
        )
        raise
    if not created:
        # 并发重复请求：另一个进程刚创建成功，退回本次预占的运行额度
        agent_task_quota_service.refund_run(
            db, tenant_id=ctx.tenant_id, user_id=user.id
        )
        if task.engine_run_id and task.status in ACTIVE_STATUSES:
            after = agent_task_service.last_engine_seq(
                db, task.id, task.engine_run_id
            )
            agent_task_service.start_watcher(
                task.id, target, task.engine_run_id, after=after
            )
        return agent_task_service.serialize(task)

    agent_task_service.link_attachments(db, task=task, rows=stored_rows)

    agent_task_audit_service.record_audit(
        db,
        tenant_id=ctx.tenant_id,
        user_id=user.id,
        task_id=task.id,
        event_type="task.create",
        action="create",
        args={
            "title": task.title,
            "input_chars": len(text),
            "permission_mode": task.permission_mode,
            "model_id": task.model_id,
            "model_name": task.model_name,
        },
        client_ip=client_ip,
        dedupe_key=f"create:{task.id}",
    )
    if team_payload:
        agent_task_audit_service.record_audit(
            db,
            tenant_id=ctx.tenant_id,
            user_id=user.id,
            task_id=task.id,
            event_type="team.create",
            action="create",
            args={
                "member_count": len(team_payload.get("members") or []),
                "members": [
                    {
                        "id": member.get("id"),
                        "name": member.get("name"),
                        "write_scopes": member.get("write_scopes") or [],
                    }
                    for member in team_payload.get("members") or []
                ],
            },
            client_ip=client_ip,
            dedupe_key=f"team-create:{task.id}",
        )
    return await _start_engine_run(
        db,
        task,
        target,
        user_id=user.id,
        tenant_id=ctx.tenant_id,
        permission_ctx=ctx,
        client_ip=client_ip,
        attachments=attachments,
    )


@router.post("/{task_id}/continue", status_code=201)
async def continue_agent_task(
    task_id: int,
    body: AgentTaskContinue,
    request: Request,
    db: Annotated[Session, Depends(get_db)],
    user: Annotated[User, Depends(get_current_active_user)],
    ctx: PermissionDep,
) -> dict[str, Any]:
    """基于上一轮任务的引擎会话继续追问，新建同一线程的下一轮任务。"""
    parent = _get_owned_or_404(db, task_id, ctx)
    if parent.status in ACTIVE_STATUSES:
        raise HTTPException(status_code=409, detail="上一轮仍在执行，请完成后再追问")
    if not parent.engine_session_id:
        raise HTTPException(status_code=409, detail="上一轮没有可续聊的会话")
    text = body.input.strip()
    if not text:
        raise HTTPException(status_code=422, detail="追问内容不能为空")
    attachments = _attachments_payload(body.attachments)
    thread_id = parent.thread_id or parent.id
    client_ip = request.client.host if request.client else ""
    model_record = (
        _resolve_model_or_400(db, body.model_id, ctx)
        if body.model_id is not None
        else None
    )
    # 追问优先继承上一轮模型；上一轮没有记录时才回落到模型中心默认
    if model_record is None and parent.model_id is None:
        model_record = ai_model_service.resolve_agent_model(db, None, ctx)
    model_id = (
        model_record.id if model_record is not None else parent.model_id
    )
    model_name = (
        model_record.model_name if model_record is not None else parent.model_name
    )

    if body.client_request_id:
        existing = agent_task_service.get_by_client_request_id(
            db, user_id=user.id, client_request_id=body.client_request_id
        )
        if existing is not None:
            target = _target_for_task(db, ctx.tenant_id, existing.team_json)
            if existing.engine_run_id and existing.status in ACTIVE_STATUSES:
                after = agent_task_service.last_engine_seq(
                    db, existing.id, existing.engine_run_id
                )
                agent_task_service.start_watcher(
                    existing.id, target, existing.engine_run_id, after=after
                )
            return agent_task_service.serialize(existing)

    target = _target_for_task(db, ctx.tenant_id, parent.team_json)
    if not await engine_ready(target):
        raise HTTPException(status_code=503, detail="团队服务暂不可用" if parent.team_json else "任务服务暂不可用")

    stored_rows, stored_payloads = _resolve_stored_attachments(
        db,
        attachment_ids=body.attachment_ids,
        tenant_id=ctx.tenant_id,
        user_id=user.id,
        thread_id=thread_id,
    )
    attachments = _merge_attachment_payloads(attachments, stored_payloads)

    try:
        agent_task_quota_service.admit_run(
            db, tenant_id=ctx.tenant_id, user_id=user.id
        )
    except AgentTaskQuotaExceeded as exc:
        raise HTTPException(
            status_code=429,
            detail=exc.message,
            headers=exc.headers(),
        ) from exc

    turn_index = int(parent.turn_index or 0) + 1
    try:
        task, created = agent_task_service.create_task(
            db,
            tenant_id=ctx.tenant_id,
            user_id=user.id,
            input_text=text,
            client_request_id=body.client_request_id,
            target=target,
            permission_mode=parent.permission_mode,
            model_id=model_id,
            model_name=model_name,
            team_json=parent.team_json,
            thread_id=thread_id,
            parent_task_id=parent.id,
            turn_index=turn_index,
        )
    except Exception:
        agent_task_quota_service.refund_run(
            db, tenant_id=ctx.tenant_id, user_id=user.id
        )
        raise
    if not created:
        agent_task_quota_service.refund_run(
            db, tenant_id=ctx.tenant_id, user_id=user.id
        )
        if task.engine_run_id and task.status in ACTIVE_STATUSES:
            after = agent_task_service.last_engine_seq(
                db, task.id, task.engine_run_id
            )
            agent_task_service.start_watcher(
                task.id, target, task.engine_run_id, after=after
            )
        return agent_task_service.serialize(task)

    agent_task_service.link_attachments(db, task=task, rows=stored_rows)

    agent_task_audit_service.record_audit(
        db,
        tenant_id=ctx.tenant_id,
        user_id=user.id,
        task_id=task.id,
        event_type="task.continue",
        action="continue",
        args={
            "parent_task_id": parent.id,
            "thread_id": thread_id,
            "turn_index": turn_index,
            "input_chars": len(text),
            "model_id": model_id,
            "model_name": model_name,
        },
        client_ip=client_ip,
        dedupe_key=f"continue:{task.id}",
    )
    return await _start_engine_run(
        db,
        task,
        target,
        user_id=user.id,
        tenant_id=ctx.tenant_id,
        permission_ctx=ctx,
        client_ip=client_ip,
        resume_session_id=parent.engine_session_id,
        allow_session_fallback=True,
        attachments=attachments,
    )


async def _start_engine_run(
    db: Session,
    task: AgentTask,
    target: Any,
    *,
    user_id: int,
    tenant_id: int,
    permission_ctx: Any = None,
    client_ip: str = "",
    resume_session_id: Optional[str] = None,
    allow_session_fallback: bool = False,
    attachments: Optional[list[dict[str, Any]]] = None,
) -> dict[str, Any]:
    team_config: dict[str, Any] = {}
    if task.team_json:
        try:
            parsed = json.loads(task.team_json)
            if isinstance(parsed, dict):
                team_config = parsed
        except (TypeError, ValueError):
            team_config = {}
    payload: dict[str, Any] = {
        "agent_id": task.engine_agent_id or target.agent_id,
        "input": task.input_text,
        "owner": str(user_id),
        "context": {
            "task_id": task.id,
            "thread_id": task.thread_id,
            "user_id": user_id,
            "tenant_id": tenant_id,
            "permission_mode": task.permission_mode,
            "model_id": task.model_id,
            **({"team": team_config} if team_config else {}),
            **({"_attachments": attachments} if attachments else {}),
            # 平台记忆来源：同一任务线程共享 task 层记忆
            "memory_source_type": "team_agent" if team_config else "task_agent",
            "memory_source_id": f"task:{task.thread_id or task.id}",
            "memory_user_id": f"tenant:{tenant_id}:user:{user_id}",
        },
    }
    if task.model_id and permission_ctx is not None:
        model_record = ai_model_service.resolve_agent_model(
            db, task.model_id, permission_ctx
        )
        model_override = ai_model_service.agent_model_override(model_record)
        if model_override:
            payload["model"] = model_override
        else:
            log.warning(
                "任务选择的模型已不可用，回落到引擎默认：task_id=%s model_id=%s",
                task.id,
                task.model_id,
            )
    if resume_session_id:
        payload["session_id"] = resume_session_id
    security = security_policy_service.resolve_run_security(
        db, tenant_id, getattr(target, "agent_id", ""), user_id
    )
    extra_approvals = (
        team_config.get("approval_required_for")
        if isinstance(team_config, dict) else None
    )
    if security and extra_approvals:
        approval = dict(security.get("approval") or {})
        approval["required_for"] = sorted(
            set(approval.get("required_for") or []) | set(extra_approvals)
        )
        security = {**security, "approval": approval}
    if security:
        payload["security"] = security
        payload["context"]["security"] = security
    agent_task_service.append_lifecycle(db, task, "dispatching")
    session_reset = False
    try:
        async with make_client(target, timeout=30.0) as client:
            response = await client.post("/v1/runs", json=payload)
            if (
                response.status_code == 404
                and resume_session_id
                and allow_session_fallback
            ):
                # 会话过期/引擎实例变更：退化成新会话继续，不能让任务直接失败
                payload.pop("session_id", None)
                response = await client.post("/v1/runs", json=payload)
                session_reset = True
            if response.status_code == 503:
                # 引擎正在安装插件（维护态）；不把它当成普通失败，给可重试的明确文案
                agent_task_service.mark_failed(
                    db, task.id, "任务引擎正在安装插件，请 1-2 分钟后重试"
                )
                db.refresh(task)
                return agent_task_service.serialize(task, db=db)
            response.raise_for_status()
            started = response.json()
        run_id = str(started["run_id"])
        session_id = str(started.get("session_id") or "") or None
    except Exception as exc:  # noqa: BLE001
        agent_task_service.mark_failed(
            db, task.id, f"任务启动失败：{type(exc).__name__}: {exc}"
        )
        db.refresh(task)
        return agent_task_service.serialize(task, db=db)

    agent_task_service.mark_running(
        db, task.id, run_id=run_id, session_id=session_id
    )
    db.refresh(task)
    agent_task_service.append_lifecycle(db, task, "run_started")
    if session_reset:
        agent_task_service.append_event(
            db,
            task_id=task.id,
            tenant_id=tenant_id,
            run_id=run_id,
            engine_seq=0,
            event_type="status",
            payload={
                "phase": "running",
                "message": "上一轮上下文已失效，已开启新会话",
                "session_reset": True,
            },
        )
    agent_task_audit_service.record_audit(
        db,
        tenant_id=tenant_id,
        user_id=user_id,
        task_id=task.id,
        run_id=run_id,
        event_type="task.start",
        action="start",
        args={
            "engine_agent_id": target.agent_id,
            "permission_mode": task.permission_mode,
            "resumed": bool(resume_session_id) and not session_reset,
            "session_reset": session_reset,
        },
        client_ip=client_ip,
        dedupe_key=f"start:{task.id}:{run_id}",
    )
    agent_task_service.start_watcher(task.id, target, run_id)
    return agent_task_service.serialize(task, db=db)


@router.get("")
def list_agent_tasks(
    db: Annotated[Session, Depends(get_db)],
    ctx: PermissionDep,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
) -> dict[str, Any]:
    items = agent_task_service.list_owned(
        db, tenant_id=ctx.tenant_id, user_id=ctx.user_id, limit=limit, offset=offset
    )
    total = db.scalar(
        select(func.count())
        .select_from(AgentTask)
        .where(
            AgentTask.tenant_id == ctx.tenant_id,
            AgentTask.user_id == ctx.user_id,
            AgentTask.collab_thread_id.is_(None),
        )
    )
    return {
        "items": [agent_task_service.serialize(item) for item in items],
        "total": int(total or 0),
    }


@router.get("/{task_id}")
def get_agent_task(
    task_id: int,
    db: Annotated[Session, Depends(get_db)],
    ctx: PermissionDep,
) -> dict[str, Any]:
    task = _get_owned_or_404(db, task_id, ctx)
    data = agent_task_service.serialize(task, db=db)
    process_items = agent_task_service.list_process_message_items(db, task.id)
    data["process_messages"] = [item["text"] for item in process_items]
    data["process_message_steps"] = [item.get("step_id") for item in process_items]
    return data


def _artifact_out(task_id: int, artifact: AgentTaskArtifact) -> dict[str, Any]:
    data = agent_task_service.serialize_artifact(artifact)
    base = f"/api/v1/agent-tasks/{task_id}/artifacts/{artifact.id}"
    data["download_url"] = f"{base}/download"
    data["content_url"] = f"{base}/content"
    return data


def _get_artifact(
    db: Session, task_id: int, artifact_id: int, ctx: PermissionDep
) -> AgentTaskArtifact:
    task = _get_owned_or_404(db, task_id, ctx)
    artifact = db.scalar(
        select(AgentTaskArtifact).where(
            AgentTaskArtifact.id == artifact_id,
            AgentTaskArtifact.task_id == task.id,
        )
    )
    if artifact is None:
        raise HTTPException(status_code=404, detail="产物不存在")
    return artifact


@router.get("/{task_id}/artifacts")
def list_agent_task_artifacts(
    task_id: int,
    db: Annotated[Session, Depends(get_db)],
    ctx: PermissionDep,
) -> dict[str, Any]:
    task = _get_owned_or_404(db, task_id, ctx)
    return {
        "items": [
            _artifact_out(task.id, artifact)
            for artifact in agent_task_service.list_artifacts(db, task.id)
        ]
    }


@router.get("/{task_id}/artifacts/{artifact_id}/download")
def download_agent_task_artifact(
    task_id: int,
    artifact_id: int,
    request: Request,
    db: Annotated[Session, Depends(get_db)],
    ctx: PermissionDep,
) -> FileResponse:
    artifact = _get_artifact(db, task_id, artifact_id, ctx)
    try:
        path = get_storage().localize(artifact.storage_key)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=503, detail="产物存储暂不可用") from exc
    if path is None:
        raise HTTPException(status_code=404, detail="产物文件不存在")
    agent_task_audit_service.record_audit(
        db,
        tenant_id=ctx.tenant_id,
        user_id=ctx.user_id,
        task_id=task_id,
        event_type="artifact.download",
        action="download",
        args={"artifact_id": artifact.id, "name": artifact.name},
        client_ip=request.client.host if request.client else "",
    )
    return FileResponse(
        path,
        media_type=artifact.mime or "application/octet-stream",
        filename=artifact.name,
    )


@router.get("/{task_id}/artifacts/{artifact_id}/content")
def read_agent_task_artifact_content(
    task_id: int,
    artifact_id: int,
    db: Annotated[Session, Depends(get_db)],
    ctx: PermissionDep,
) -> Response:
    artifact = _get_artifact(db, task_id, artifact_id, ctx)
    if artifact.kind not in ("md", "txt"):
        raise HTTPException(status_code=415, detail="该产物不支持文本预览")
    try:
        with get_storage().open(artifact.storage_key) as handle:
            data = handle.read(2 * 1024 * 1024)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=503, detail="产物存储暂不可用") from exc
    return Response(
        content=data.decode("utf-8", errors="replace"),
        media_type="text/plain; charset=utf-8",
    )


@router.post("/{task_id}/input")
async def submit_agent_task_input(
    task_id: int,
    body: AgentTaskInput,
    request: Request,
    db: Annotated[Session, Depends(get_db)],
    ctx: PermissionDep,
) -> dict[str, Any]:
    task = _get_owned_or_404(db, task_id, ctx)
    if task.status in TERMINAL_STATUSES:
        raise HTTPException(status_code=409, detail="任务已结束")
    if not task.engine_run_id:
        raise HTTPException(status_code=409, detail="任务尚未启动")
    try:
        pending = json.loads(task.pending_input_json or "{}")
    except (TypeError, ValueError):
        pending = {}
    kind = pending.get("kind") if isinstance(pending, dict) else None
    if kind not in ("ask", "approval"):
        raise HTTPException(status_code=409, detail="当前没有等待中的确认或回答")

    if kind == "ask":
        if not body.answer or not body.answer.strip():
            raise HTTPException(status_code=400, detail="请填写回答")
        payload = {"answer": body.answer.strip()}
    else:
        if not isinstance(body.approved, bool):
            raise HTTPException(status_code=400, detail="请选择允许或拒绝")
        payload = {"approved": body.approved, "comment": body.comment}

    target = _target_for_task(db, ctx.tenant_id, task.team_json)
    try:
        async with make_client(target, timeout=15.0) as client:
            response = await client.post(
                f"/v1/runs/{task.engine_run_id}/input", json=payload
            )
            if response.status_code == 409:
                raise HTTPException(status_code=409, detail="审批已失效，请刷新任务")
            response.raise_for_status()
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(
            status_code=502, detail=f"提交确认失败：{type(exc).__name__}"
        ) from exc

    with SessionLocal() as session_db:
        agent_task_service.clear_pending_input(session_db, task.id)
    agent_task_audit_service.record_audit(
        db,
        tenant_id=ctx.tenant_id,
        user_id=ctx.user_id,
        task_id=task.id,
        run_id=task.engine_run_id,
        event_type="task.input",
        action=kind,
        result_status=(
            ("approved" if body.approved else "denied")
            if kind == "approval"
            else "answered"
        ),
        detail={
            "approved": body.approved if kind == "approval" else None,
            "answer_chars": len(body.answer or "") if kind == "ask" else 0,
            "comment_chars": len(body.comment or ""),
        },
        client_ip=request.client.host if request.client else "",
    )
    db.refresh(task)
    return agent_task_service.serialize(task, db=db)


@router.post("/{task_id}/stop")
async def stop_agent_task(
    task_id: int,
    request: Request,
    db: Annotated[Session, Depends(get_db)],
    ctx: PermissionDep,
) -> dict[str, Any]:
    task = _get_owned_or_404(db, task_id, ctx)
    if task.status in TERMINAL_STATUSES:
        return agent_task_service.serialize(task, db=db)
    if not task.engine_run_id:
        raise HTTPException(status_code=409, detail="任务尚未启动")
    target = _target_for_task(db, ctx.tenant_id, task.team_json)
    try:
        async with make_client(target, timeout=15.0) as client:
            response = await client.post(f"/v1/runs/{task.engine_run_id}/cancel")
            response.raise_for_status()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(
            status_code=502, detail=f"停止任务失败：{type(exc).__name__}"
        ) from exc
    tools = agent_task_service.mark_running_tools_stopped(db, task.id)
    agent_task_service.finalize(
        db, task.id, status=TASK_STATUS_STOPPED, tools=tools
    )
    agent_task_audit_service.record_audit(
        db,
        tenant_id=ctx.tenant_id,
        user_id=ctx.user_id,
        task_id=task.id,
        run_id=task.engine_run_id,
        event_type="task.stop",
        action="stop",
        result_status=TASK_STATUS_STOPPED,
        client_ip=request.client.host if request.client else "",
        dedupe_key=f"stop:{task.id}:{task.engine_run_id or '-'}",
    )
    db.refresh(task)
    return agent_task_service.serialize(task, db=db)


@router.post("/{task_id}/retry")
async def retry_agent_task(
    task_id: int,
    request: Request,
    db: Annotated[Session, Depends(get_db)],
    user: Annotated[User, Depends(get_current_active_user)],
    ctx: PermissionDep,
) -> dict[str, Any]:
    task = _get_owned_or_404(db, task_id, ctx)
    if task.status in ACTIVE_STATUSES:
        raise HTTPException(status_code=409, detail="任务仍在执行，不能重试")
    target = _target_for_task(db, ctx.tenant_id, task.team_json)
    if not await engine_ready(target):
        raise HTTPException(status_code=503, detail="团队服务暂不可用" if task.team_json else "任务服务暂不可用")
    try:
        agent_task_quota_service.admit_run(
            db, tenant_id=ctx.tenant_id, user_id=user.id
        )
    except AgentTaskQuotaExceeded as exc:
        raise HTTPException(
            status_code=429,
            detail=exc.message,
            headers=exc.headers(),
        ) from exc
    previous_run_id = task.engine_run_id
    attachment_rows = agent_task_service.list_task_attachments(db, task.id)
    try:
        retry_attachments = agent_task_service.attachment_payloads(attachment_rows)
    except Exception as exc:  # noqa: BLE001
        log.warning("重试读取任务附件失败", exc_info=True)
        raise HTTPException(status_code=503, detail="附件存储暂不可用") from exc
    task = agent_task_service.reset_for_retry(db, task.id)
    if task is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    agent_task_audit_service.record_audit(
        db,
        tenant_id=ctx.tenant_id,
        user_id=user.id,
        task_id=task.id,
        event_type="task.retry",
        action="retry",
        args={"previous_run_id": previous_run_id},
        client_ip=request.client.host if request.client else "",
    )
    return await _start_engine_run(
        db,
        task,
        target,
        user_id=user.id,
        tenant_id=ctx.tenant_id,
        permission_ctx=ctx,
        client_ip=request.client.host if request.client else "",
        attachments=retry_attachments,
    )


@router.get("/{task_id}/events")
async def agent_task_events(
    task_id: int,
    request: Request,
    db: Annotated[Session, Depends(get_db)],
    ctx: PermissionDep,
    after: int = Query(0, ge=0),
) -> StreamingResponse:
    task = _get_owned_or_404(db, task_id, ctx)
    if not task.engine_run_id and task.status not in TERMINAL_STATUSES:
        raise HTTPException(status_code=409, detail="任务尚未启动")

    header_after = request.headers.get("last-event-id")
    if after <= 0 and header_after:
        try:
            after = max(0, int(header_after))
        except ValueError:
            after = 0

    async def event_stream() -> AsyncIterator[str]:
        yield _sse(
            "meta",
            {
                "task_id": task.id,
                "run_id": task.engine_run_id,
                "session_id": task.engine_session_id,
            },
        )
        last_id = after
        done_seen = False
        last_ping = time.monotonic()
        while True:
            with SessionLocal() as session:
                events = agent_task_service.list_events(
                    session, task_id, after_id=last_id, limit=200
                )
                fresh = session.get(AgentTask, task_id)
            if events:
                for event in events:
                    last_id = event.id
                    if event.type == "done":
                        done_seen = True
                    payload = agent_task_service.serialize_event(event)["payload"]
                    yield _sse(event.type, payload, event.id)
                if done_seen:
                    return
                continue
            if fresh is None:
                return
            if fresh.status in TERMINAL_STATUSES:
                if not done_seen:
                    yield _sse(
                        "done",
                        {
                            "status": fresh.status,
                            # 兜底路径同样要脱敏：done 事件没落库时，这里直接读数据库原文
                            "output": redact_internal_paths(fresh.result_text or ""),
                            "error": redact_internal_paths(fresh.error_message or ""),
                        },
                        last_id or None,
                    )
                return
            now = time.monotonic()
            if now - last_ping >= 15.0:
                yield ": ping\n\n"
                last_ping = now
            await asyncio.sleep(0.5)

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
