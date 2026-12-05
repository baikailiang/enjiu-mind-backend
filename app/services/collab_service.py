"""项目权限、共享消息队列和运行派发。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from datetime import date, datetime, timezone
from typing import Any
from uuid import UUID, uuid4, uuid5

import httpx
from fastapi import HTTPException
from sqlalchemy import func, or_, select, update
from sqlalchemy.orm import Session, aliased

from app.core.config import settings
from app.db.session import SessionLocal
from app.models.agent_engine import ENGINE_PURPOSE_TASK, AgentEngineInstance
from app.models.agent_task import (
    TASK_STATUS_COMPLETED, TASK_STATUS_FAILED, TASK_STATUS_QUEUED, TASK_STATUS_RUNNING, TASK_STATUS_STOPPED,
    AgentTask, AgentTaskArtifact,
)
from app.models.collab import CollabHandoff, CollabMember, CollabProject, CollabThread
from app.models.tenant import DEFAULT_TENANT_ID
from app.models.user import User
from app.services import agent_engine_registry, agent_task_audit_service, agent_task_quota_service
from app.services import agent_task_service, security_policy_service
from app.services.agent_engine_client import make_client
from app.services.agent_engine_registry import AgentEngineTarget
from app.services.agent_task_quota_service import AgentTaskQuotaExceeded

log = logging.getLogger(__name__)
ACTIVE = (TASK_STATUS_QUEUED, TASK_STATUS_RUNNING)
SEND_ROLES = ("admin", "editor")
PAGE_SIZE = 24
DISPATCH_BATCH = 8
DISPATCH_LEASE_SECONDS = 60
ENGINE_RETRY_SECONDS = 5
LOCAL_TEAM_AGENT_ID = "desktop-local-team"


def tenant_of(user: User) -> int:
    return user.tenant_id or DEFAULT_TENANT_ID


def _tenant_user(tenant_id: int):
    return func.coalesce(User.tenant_id, DEFAULT_TENANT_ID) == tenant_id


def access_project(
    db: Session, project_id: str, tenant_id: int, user_id: int, *,
    roles: tuple[str, ...] | None = None, lock: bool = False,
) -> tuple[CollabProject, str]:
    if lock:
        # Serialize writes against revocation. The UPDATE also takes the writer lock in SQLite.
        db.execute(
            update(CollabProject).where(
                CollabProject.id == project_id, CollabProject.tenant_id == tenant_id
            ).values(name=CollabProject.name)
        )
    query = (
        select(CollabProject, CollabMember.role)
        .join(CollabMember, CollabMember.project_id == CollabProject.id)
        .join(User, User.id == CollabMember.user_id)
        .where(
            CollabProject.id == project_id, CollabProject.tenant_id == tenant_id,
            CollabMember.user_id == user_id, User.is_active.is_(True), _tenant_user(tenant_id),
        )
    )
    if lock:
        query = query.with_for_update()
    row = db.execute(query).one_or_none()
    if row is None:
        raise HTTPException(404, "协作项目不存在或无权访问")
    project, role = row
    if roles is not None and role not in roles:
        raise HTTPException(403, "您没有执行此操作的权限")
    return project, role


def access_thread(
    db: Session, thread_id: str, tenant_id: int, user_id: int, *,
    roles: tuple[str, ...] | None = None, lock: bool = False,
) -> tuple[CollabThread, str]:
    thread = db.get(CollabThread, thread_id)
    if thread is None:
        raise HTTPException(404, "共享任务不存在或无权访问")
    _, role = access_project(db, thread.project_id, tenant_id, user_id, roles=roles, lock=lock)
    if lock:
        db.refresh(thread, with_for_update=True)
    return thread, role


def project_out(project: CollabProject, role: str) -> dict:
    return {"id": project.id, "name": project.name, "owner_id": project.owner_id, "role": role}


def thread_out(thread: CollabThread) -> dict:
    return {
        "id": thread.id, "project_id": thread.project_id, "title": thread.title,
        "board_status": thread.board_status, "assignee_id": thread.assignee_id,
        "due_on": thread.due_on.isoformat() if thread.due_on else None, "card_version": thread.card_version,
    }


def _handoffs(db: Session, thread_id: str) -> list[dict]:
    rows = list(db.scalars(
        select(CollabHandoff).where(CollabHandoff.thread_id == thread_id)
        .order_by(CollabHandoff.id.desc()).limit(20)
    ))
    users = {uid for row in rows for uid in (row.actor_id, row.from_user_id, row.to_user_id) if uid is not None}
    names = dict(db.execute(select(User.id, User.username).where(User.id.in_(users))).all()) if users else {}
    task_ids = {row.last_completed_task_id for row in rows if row.last_completed_task_id is not None}
    positions = dict(db.execute(select(AgentTask.id, AgentTask.turn_index).where(
        AgentTask.collab_thread_id == thread_id, AgentTask.id.in_(task_ids)
    )).all()) if task_ids else {}
    return [{
        "id": row.id, "actor": names.get(row.actor_id), "from_user": names.get(row.from_user_id),
        "to_user": names.get(row.to_user_id), "note": row.note,
        "last_completed_task_id": row.last_completed_task_id,
        "last_completed_position": positions.get(row.last_completed_task_id),
        "created_at": row.created_at.replace(tzinfo=timezone.utc).isoformat(),
    } for row in rows]


def update_card(
    db: Session, thread_id: str, actor: User, *, version: int, board_status: str,
    assignee_id: int | None, due_on: date | None, note: str,
) -> dict:
    tenant_id = tenant_of(actor)
    thread, _ = access_thread(db, thread_id, tenant_id, actor.id, roles=SEND_ROLES, lock=True)
    if thread.card_version != version:
        raise HTTPException(409, "任务卡片已被更新，请刷新后重试")
    reassigned = assignee_id != thread.assignee_id
    if reassigned and assignee_id is not None:
        member = db.scalar(
            select(CollabMember.user_id).join(User, User.id == CollabMember.user_id)
            .where(
                CollabMember.project_id == thread.project_id, CollabMember.user_id == assignee_id,
                CollabMember.role.in_(SEND_ROLES), User.is_active.is_(True), _tenant_user(tenant_id),
            ).with_for_update()
        )
        if member is None:
            raise HTTPException(422, "请选择有协作权限的项目成员")
    if reassigned and thread.assignee_id is not None and assignee_id is not None and not note:
        raise HTTPException(422, "转交给其他成员时，请填写交接说明")
    if not reassigned and (thread.board_status, thread.due_on) == (board_status, due_on):
        return thread_out(thread)
    if reassigned:
        last_task = db.scalar(
            select(AgentTask.id).where(
                AgentTask.collab_thread_id == thread.id, AgentTask.status == TASK_STATUS_COMPLETED
            ).order_by(AgentTask.turn_index.desc()).limit(1).with_for_update()
        )
        db.add(CollabHandoff(
            thread_id=thread.id, actor_id=actor.id, from_user_id=thread.assignee_id,
            to_user_id=assignee_id, last_completed_task_id=last_task, note=note,
        ))
    thread.assignee_id, thread.board_status, thread.due_on = assignee_id, board_status, due_on
    thread.card_version += 1
    db.commit()
    return thread_out(thread)


def _clear_assignments(db: Session, project_id: str, user_id: int) -> None:
    db.execute(update(CollabThread).where(
        CollabThread.project_id == project_id, CollabThread.assignee_id == user_id,
    ).values(assignee_id=None, card_version=CollabThread.card_version + 1))


def list_projects(db: Session, user: User) -> list[dict]:
    rows = db.execute(
        select(CollabProject, CollabMember.role)
        .join(CollabMember, CollabMember.project_id == CollabProject.id)
        .where(CollabMember.user_id == user.id, CollabProject.tenant_id == tenant_of(user))
        .order_by(CollabProject.created_at.desc(), CollabProject.id.desc())
    )
    return [project_out(project, role) for project, role in rows]


def create_project(db: Session, user: User, name: str) -> dict:
    project = CollabProject(id=uuid4().hex, tenant_id=tenant_of(user), owner_id=user.id, name=name)
    db.add(project)
    db.flush()
    db.add(CollabMember(project_id=project.id, user_id=user.id, role="admin"))
    db.commit()
    return project_out(project, "admin")


def get_project(db: Session, project_id: str, user: User) -> dict:
    tenant_id = tenant_of(user)
    project, role = access_project(db, project_id, tenant_id, user.id)
    members = db.execute(
        select(User.id, User.username, CollabMember.role)
        .join(CollabMember, CollabMember.user_id == User.id)
        .where(CollabMember.project_id == project.id, _tenant_user(tenant_id), User.is_active.is_(True))
        .order_by(User.username)
    )
    threads = db.scalars(
        select(CollabThread).where(CollabThread.project_id == project.id)
        .order_by(CollabThread.created_at.desc(), CollabThread.id.desc())
    )
    return {
        **project_out(project, role),
        "members": [{"id": uid, "username": username, "role": member_role}
                    for uid, username, member_role in members],
        "threads": [thread_out(thread) for thread in threads],
    }


def set_member(db: Session, project_id: str, actor: User, username: str, role: str) -> dict:
    tenant_id = tenant_of(actor)
    project, _ = access_project(db, project_id, tenant_id, actor.id, roles=("admin",), lock=True)
    user = db.scalar(
        select(User).where(User.username == username, _tenant_user(tenant_id), User.is_active.is_(True))
    )
    if user is None:
        raise HTTPException(404, "此组织内找不到启用的恩久账号")
    if user.id == project.owner_id:
        raise HTTPException(409, "项目创建者的权限固定为管理员")
    member = db.get(CollabMember, (project.id, user.id), with_for_update=True)
    if member is None:
        db.add(CollabMember(project_id=project.id, user_id=user.id, role=role))
    else:
        member.role = role
    if role == "viewer":
        _clear_assignments(db, project.id, user.id)
    db.commit()
    return {"id": user.id, "username": user.username, "role": role}


def remove_member(db: Session, project_id: str, actor: User, user_id: int) -> None:
    project, _ = access_project(db, project_id, tenant_of(actor), actor.id, roles=("admin",), lock=True)
    if user_id == project.owner_id:
        raise HTTPException(409, "项目创建者必须保留")
    member = db.get(CollabMember, (project.id, user_id), with_for_update=True)
    if member is not None:
        _clear_assignments(db, project.id, user_id)
        db.delete(member)
    db.commit()


def create_thread(db: Session, project_id: str, actor: User, title: str) -> dict:
    project, _ = access_project(db, project_id, tenant_of(actor), actor.id, roles=SEND_ROLES, lock=True)
    thread = CollabThread(id=uuid4().hex, project_id=project.id, created_by=actor.id, title=title)
    db.add(thread)
    db.commit()
    return thread_out(thread)


def _may_control(thread: CollabThread, role: str, task: AgentTask, user_id: int) -> bool:
    return role == "admin" or (role == "editor" and user_id in (task.user_id, thread.assignee_id))


def _get_controlled_turn(
    db: Session, thread: CollabThread, role: str, task_id: int, user_id: int,
) -> AgentTask:
    task = db.get(AgentTask, task_id, with_for_update=True)
    if task is None or task.collab_thread_id != thread.id:
        raise HTTPException(404, "执行轮次不存在")
    if not _may_control(thread, role, task, user_id):
        raise HTTPException(403, "只有发起者、负责人或管理员可以操作此轮任务")
    return task


def stop_turn(db: Session, thread_id: str, task_id: int, actor: User) -> AgentTask:
    thread, role = access_thread(db, thread_id, tenant_of(actor), actor.id, roles=SEND_ROLES, lock=True)
    task = _get_controlled_turn(db, thread, role, task_id, actor.id)
    if task.status not in ACTIVE or task.collab_stop_requested:
        return task
    task.collab_stop_requested = True
    if task.status == TASK_STATUS_QUEUED and task.collab_dispatch_after == 0:
        task.status = TASK_STATUS_STOPPED
        task.finished_at = datetime.now()
        task.error_message = None
    elif task.status == TASK_STATUS_RUNNING:
        task.collab_dispatch_after = 0
    db.commit()
    agent_task_audit_service.record_audit(
        db, tenant_id=task.tenant_id, user_id=actor.id, task_id=task.id, run_id=task.engine_run_id,
        event_type="task.stop", action="collab.stop", dedupe_key=f"collab-stop:{task.id}",
    )
    return task


def enqueue(
    db: Session, thread_id: str, actor: User, text: str, request_id: UUID, *, retry_of_id: int | None = None,
    file_ids: list[str] | None = None,
) -> AgentTask:
    from app.services.collab_file_service import task_file_snapshots

    file_ids = file_ids or []
    tenant_id = tenant_of(actor)
    thread, role = access_thread(db, thread_id, tenant_id, actor.id, roles=SEND_ROLES, lock=True)
    if retry_of_id is not None:
        source = _get_controlled_turn(db, thread, role, retry_of_id, actor.id)
        if source.status not in (TASK_STATUS_FAILED, TASK_STATUS_STOPPED):
            raise HTTPException(409, "只有失败或已停止的任务可以重试")
        existing_retry = db.scalar(
            select(AgentTask).where(AgentTask.collab_retry_of_id == source.id).with_for_update()
        )
        if existing_retry is not None:
            return existing_retry
        text = source.input_text
        file_ids = [item["id"] for item in json.loads(source.collab_files_json or "[]")]
    request_key = f"{thread.id}:{request_id.hex}" if retry_of_id is None else f"{thread.id}:{retry_of_id}:{request_id.hex}"
    key = hashlib.sha256(request_key.encode()).hexdigest()
    existing = db.scalar(
        select(AgentTask).where(
            AgentTask.collab_thread_id == thread.id, AgentTask.user_id == actor.id,
            AgentTask.client_request_id == key,
        ).with_for_update()
    )
    if existing is not None:
        if existing.input_text != text or file_ids != [item["id"] for item in json.loads(existing.collab_files_json or "[]")]:
            raise HTTPException(409, "同一发送编号已用于另一条消息")
        return existing
    files = task_file_snapshots(db, thread.project_id, file_ids)
    previous = db.scalar(
        select(AgentTask).where(AgentTask.collab_thread_id == thread.id, AgentTask.engine_agent_id != LOCAL_TEAM_AGENT_ID)
        .order_by(AgentTask.turn_index.desc()).limit(1).with_for_update()
    )
    target = (
        resolve_run_target(db, previous) if previous is not None
        else agent_engine_registry.resolve_task_target(db, tenant_id)
    )
    if target is None:
        raise HTTPException(503, "协作任务引擎暂未启用")
    try:
        agent_task_quota_service.admit_run(db, tenant_id=tenant_id, user_id=actor.id, commit=False)
    except AgentTaskQuotaExceeded as exc:
        raise HTTPException(429, exc.message, headers=exc.headers()) from exc
    task = AgentTask(
        tenant_id=tenant_id, user_id=actor.id, title=thread.title, input_text=text,
        client_request_id=key, engine_agent_id=target.agent_id, engine_instance_id=target.instance_id,
        collab_thread_id=thread.id, collab_dispatch_after=0, turn_index=thread.next_turn,
        collab_retry_of_id=retry_of_id,
        collab_files_json=json.dumps(files, ensure_ascii=False) if files else None,
        parent_task_id=previous.id if previous is not None else None,
        thread_id=previous.thread_id if previous is not None else None,
    )
    thread.next_turn += 1
    db.add(task)
    db.flush()
    if task.thread_id is None:
        task.thread_id = task.id
    db.commit()
    return task


def resolve_run_target(db: Session, task: AgentTask) -> AgentEngineTarget | None:
    if task.engine_agent_id == LOCAL_TEAM_AGENT_ID:
        return None
    if task.engine_instance_id is None:
        url = str(settings.AGENT_TASK_ENGINE_URL or "").strip()
        if not url:
            return None
        return AgentEngineTarget(None, url.rstrip("/"), settings.AGENT_TASK_ENGINE_TOKEN, task.engine_agent_id)
    instance = db.get(AgentEngineInstance, task.engine_instance_id)
    if instance is None or instance.tenant_id != task.tenant_id or instance.purpose != ENGINE_PURPOSE_TASK:
        return None
    target = agent_engine_registry.target_for_instance(instance)
    if target is None:
        return None
    return AgentEngineTarget(target.instance_id, target.base_url, target.token, task.engine_agent_id)


def publish_local_team_result(
    db: Session, thread_id: str, actor: User, text: str, result: str, request_id: UUID,
) -> AgentTask:
    tenant_id = tenant_of(actor)
    thread, _ = access_thread(db, thread_id, tenant_id, actor.id, roles=SEND_ROLES, lock=True)
    key = hashlib.sha256(f"local-team:{thread.id}:{request_id.hex}".encode()).hexdigest()
    existing = db.scalar(select(AgentTask).where(
        AgentTask.collab_thread_id == thread.id, AgentTask.user_id == actor.id, AgentTask.client_request_id == key,
    ).with_for_update())
    if existing is not None:
        if existing.input_text != text or existing.result_text != result:
            raise HTTPException(409, "同一发布编号已用于其他结果")
        return existing
    task = AgentTask(
        tenant_id=tenant_id, user_id=actor.id, title=thread.title, input_text=text,
        result_text=result, client_request_id=key, engine_agent_id=LOCAL_TEAM_AGENT_ID,
        collab_thread_id=thread.id, collab_dispatch_after=0, turn_index=thread.next_turn,
        status=TASK_STATUS_COMPLETED, finished_at=datetime.now(),
    )
    thread.next_turn += 1
    db.add(task)
    db.flush()
    task.thread_id = task.id
    db.commit()
    return task


def thread_snapshot(
    db: Session, thread_id: str, tenant_id: int, user_id: int, before: int | None = None
) -> dict:
    thread, role = access_thread(db, thread_id, tenant_id, user_id)
    query = (
        select(AgentTask, User.username)
        .outerjoin(User, User.id == AgentTask.user_id)
        .where(AgentTask.collab_thread_id == thread.id)
        .order_by(AgentTask.turn_index.desc()).limit(PAGE_SIZE + 1)
    )
    if before is not None:
        query = query.where(AgentTask.turn_index < before)
    rows = db.execute(query).all()
    visible = list(reversed(rows[:PAGE_SIZE]))
    # Keep the running turn visible if the queued messages fill the latest page.
    active = None
    if before is None and rows:
        active = db.execute(
            select(AgentTask, User.username).outerjoin(User, User.id == AgentTask.user_id)
            .where(AgentTask.collab_thread_id == thread.id, AgentTask.status.in_(ACTIVE))
            .order_by(AgentTask.turn_index).limit(1)
        ).one_or_none()
    cards = visible[:]
    if active is not None and all(active[0].id != row[0].id for row in visible):
        cards.append(active)
    artifacts: dict[int, list[dict]] = {}
    if cards:
        for artifact in db.scalars(
            select(AgentTaskArtifact).where(AgentTaskArtifact.task_id.in_([row[0].id for row in cards]))
            .order_by(AgentTaskArtifact.id)
        ):
            artifacts.setdefault(artifact.task_id, []).append(agent_task_service.serialize_artifact(artifact))
    queue = {
        task_id: position for position, task_id in enumerate(db.scalars(
            select(AgentTask.id).where(
                AgentTask.collab_thread_id == thread.id, AgentTask.status == TASK_STATUS_QUEUED
            ).order_by(AgentTask.turn_index)
        ), start=1)
    } if before is None else {}
    retried = set(db.scalars(select(AgentTask.collab_retry_of_id).where(
        AgentTask.collab_retry_of_id.in_([task.id for task, _ in cards])
    ))) if cards else set()
    turns = {}
    for task, username in cards:
        view = agent_task_service.serialize(task)
        process = (
            agent_task_service.list_process_message_items(db, task.id)[-8:]
            if task.status == TASK_STATUS_RUNNING else []
        )
        turns[task.id] = {
            "id": task.id, "position": task.turn_index, "author_id": task.user_id,
            "author": username or "已注销账号", "text": view["input"], "status": task.status,
            "files": json.loads(task.collab_files_json or "[]"),
            "source": "local-team" if task.engine_agent_id == LOCAL_TEAM_AGENT_ID else "backend",
            "created_at": view["created_at"], "result": view["result"], "error": view["error"],
            "plan": view["plan"], "progress": [item["text"] for item in process],
            "pending_input": view["pending_input"],
            "can_approve": role in SEND_ROLES and (role == "admin" or task.user_id == user_id),
            "artifacts": artifacts.get(task.id, []),
            "queue_position": queue.get(task.id),
            "dispatch_state": (
                "stopping" if task.collab_stop_requested and task.status in ACTIVE
                else ("confirming" if task.collab_dispatch_after else "waiting") if task.status == TASK_STATUS_QUEUED
                else None
            ),
            "can_stop": _may_control(thread, role, task, user_id) and task.status in ACTIVE and not task.collab_stop_requested,
            "can_retry": _may_control(thread, role, task, user_id)
                and task.status in (TASK_STATUS_FAILED, TASK_STATUS_STOPPED) and task.id not in retried,
            "retry_of_id": task.collab_retry_of_id,
        }
    return {
        "thread": thread_out(thread), "role": role,
        "handoffs": _handoffs(db, thread.id) if before is None else [],
        "turns": [turns[task.id] for task, _ in visible],
        "active_turn": turns[active[0].id] if active is not None else None,
        "before": visible[0][0].turn_index if len(rows) > PAGE_SIZE else None,
    }


def _candidate_tasks(db: Session) -> list[int]:
    older = aliased(AgentTask)
    earlier_active = (
        select(older.id).where(
            older.collab_thread_id == AgentTask.collab_thread_id,
            older.turn_index < AgentTask.turn_index, older.status.in_(ACTIVE),
        ).exists()
    )
    return list(db.scalars(
        select(AgentTask.id).where(
            AgentTask.collab_thread_id.is_not(None),
            AgentTask.collab_dispatch_after <= int(time.time()),
            or_(AgentTask.collab_stop_requested.is_(True) & AgentTask.status.in_(ACTIVE),
                (AgentTask.status == TASK_STATUS_QUEUED) & ~earlier_active),
        ).order_by(AgentTask.collab_stop_requested.desc(), AgentTask.collab_dispatch_after, AgentTask.id)
        .limit(DISPATCH_BATCH)
    ))


def _claim(db: Session, task_id: int) -> int | None:
    now = int(time.time())
    deadline = now + DISPATCH_LEASE_SECONDS
    result = db.execute(
        update(AgentTask).where(
            AgentTask.id == task_id, AgentTask.collab_thread_id.is_not(None),
            or_(AgentTask.status == TASK_STATUS_QUEUED,
                (AgentTask.status == TASK_STATUS_RUNNING) & AgentTask.collab_stop_requested.is_(True)),
            AgentTask.collab_dispatch_after <= now,
        ).values(collab_dispatch_after=deadline)
    )
    db.commit()
    return deadline if result.rowcount == 1 else None


def _prepare(db: Session, task: AgentTask) -> tuple[dict, str | None]:
    thread_id = task.collab_thread_id
    assert thread_id is not None
    owner = f"collab:{task.tenant_id}:{thread_id}"
    security = security_policy_service.resolve_run_security(
        db, task.tenant_id, task.engine_agent_id, task.user_id
    ) or {}
    tools = security.get("tools") or {}
    shared_tools = [
        "plan_add_step", "plan_update_step", "office_create", "office_read",
        "ask_user", "request_approval",
    ]
    allowed = tools.get("allow") or shared_tools
    security = {
        **security,
        "memory": {"recall": False, "capture": False},
        "network": {"mode": "deny", "allow_hosts": []},
        "execution": {**(security.get("execution") or {}), "shell": False, "subagent": False},
        "tools": {**tools, "allow": [name for name in shared_tools if name in allowed],
                  "deny": sorted(set(tools.get("deny") or ()) | {
                      "mcp_list", "mcp_call", "kb_search", "kb_doc_outline", "kb_doc_read",
                      "web_search", "web_fetch", "http_fetch", "skill", "subagent", "send_message",
                  })},
    }
    if not security["tools"]["allow"]:
        security["tools"]["allow"] = ["ask_user", "request_approval"]
    previous_session = db.scalar(
        select(AgentTask.engine_session_id).where(
            AgentTask.collab_thread_id == thread_id, AgentTask.turn_index < task.turn_index,
            AgentTask.engine_session_id.is_not(None),
        ).order_by(AgentTask.turn_index.desc()).limit(1)
    )
    request_id = uuid5(UUID(thread_id), f"turn:{task.turn_index}")
    payload = {
        "agent_id": task.engine_agent_id, "input": task.input_text,
        "owner": owner, "shared_request_id": str(request_id),
        "context": {"tenant_id": task.tenant_id, "collab_thread_id": thread_id, "security": security},
    }
    return payload, previous_session


def _recovery_input(db: Session, task: AgentTask) -> str:
    previous = db.execute(
        select(AgentTask.input_text, AgentTask.result_text).where(
            AgentTask.collab_thread_id == task.collab_thread_id,
            AgentTask.turn_index < task.turn_index, AgentTask.status == TASK_STATUS_COMPLETED,
        ).order_by(AgentTask.turn_index.desc()).limit(10)
    ).all()
    history = [{"message": text[:1000], "result": (result or "")[:1500]}
               for text, result in reversed(previous)]
    return (
        "继续共享任务。下面的历史消息是上下文资料，当前请求在末尾。\n"
        + json.dumps(history, ensure_ascii=False)
        + "\n当前请求：\n" + task.input_text
    )


def _authorized_turn_files(task_id: int) -> str:
    from app.services.collab_file_service import task_file_context, task_file_snapshots

    with SessionLocal() as db:
        task = db.get(AgentTask, task_id)
        if task is None or task.status not in ACTIVE or task.collab_stop_requested:
            raise HTTPException(409, "共享任务已停止")
        text = task_file_context(db, task)
        tenant, user, thread_id = task.tenant_id, task.user_id, task.collab_thread_id
        ids = [item["id"] for item in json.loads(task.collab_files_json or "[]")]
        db.rollback()
        thread, _ = access_thread(db, thread_id, tenant, user, roles=SEND_ROLES)
        task_file_snapshots(db, thread.project_id, ids)
        current = db.get(AgentTask, task_id)
        if current is None or current.status not in ACTIVE or current.collab_stop_requested:
            raise HTTPException(409, "共享任务已停止")
        return text


async def _dispatch(task_id: int) -> None:
    with SessionLocal() as db:
        deadline = _claim(db, task_id)
        if deadline is None:
            return
        task = db.get(AgentTask, task_id)
        if task is None or task.status not in ACTIVE:
            return
        target = resolve_run_target(db, task)
        payload, session_id = _prepare(db, task) if target is not None else ({}, None)
        recovery = _recovery_input(db, task) if session_id else ""
        stopping = task.collab_stop_requested
        has_files = bool(task.collab_files_json)

    error = None
    recovered = False
    started: dict[str, Any] | None = None
    if target is None:
        error = "协作任务引擎暂不可用"
    else:
        expected = f"run-collab-{UUID(payload['shared_request_id']).hex}"
        try:
            async with make_client(target) as client:
                if stopping:
                    response = await client.post("/v1/runs/shared/cancel", json={
                        "request_id": payload["shared_request_id"], "agent_id": payload["agent_id"],
                        "owner": payload["owner"],
                    }, timeout=10.0)
                    response.raise_for_status()
                    started = response.json()
                else:
                    caps = await client.get("/v1/runs/capabilities", timeout=5.0)
                    if caps.status_code in (401, 403):
                        error = "协作任务引擎认证失败，请联系管理员"
                    elif caps.status_code == 404 or (
                        caps.is_success and caps.json().get("shared_run_idempotency") is not True
                    ):
                        error = "任务引擎版本不支持共享会话，请升级任务引擎"
                    else:
                        caps.raise_for_status()
                        # A timed-out POST may already have created a durable run.
                        response = await client.get(f"/v1/runs/{expected}", timeout=5.0)
                        if response.status_code == 404:
                            documents = await asyncio.to_thread(_authorized_turn_files, task_id) if has_files else ""
                            payload["input"] += documents
                            if session_id:
                                payload["session_id"] = session_id
                            response = await client.post("/v1/runs", json=payload, timeout=15.0)
                            if session_id and response.status_code == 404:
                                payload.pop("session_id")
                                payload["input"] = recovery + documents
                                response = await client.post("/v1/runs", json=payload, timeout=15.0)
                                recovered = True
                        if response.status_code in (400, 401, 403, 404, 409, 422):
                            error = "任务引擎拒绝启动该共享会话"
                        else:
                            response.raise_for_status()
                            started = response.json()
                            # Lookup uses the normal run representation, which names the ID "id".
                            started["run_id"] = started.get("run_id") or started.get("id")
                if started is not None and (
                    started.get("run_id") != expected
                    or (not started.get("session_id") and started.get("status") != "cancelled")
                ):
                    raise ValueError("invalid shared run identity")
        except HTTPException as exc:
            error = str(exc.detail)
        except (httpx.HTTPError, ValueError):
            log.warning("共享任务引擎状态暂未确认 task_id=%s", task_id, exc_info=True)
            with SessionLocal.begin() as db:
                db.execute(
                    update(AgentTask).where(
                        AgentTask.id == task_id, AgentTask.status.in_(ACTIVE),
                        AgentTask.collab_dispatch_after == deadline,
                    ).values(
                        error_message="任务引擎暂未响应，正在等待恢复。",
                        collab_dispatch_after=int(time.time()) + ENGINE_RETRY_SECONDS,
                    )
                )
            return

    with SessionLocal() as db:
        task = db.get(AgentTask, task_id, with_for_update=True)
        if task is None or task.status not in ACTIVE or task.collab_dispatch_after != deadline:
            return
        if error:
            if stopping:
                task.error_message = error
                db.commit()
            else:
                agent_task_service.mark_failed(db, task.id, error)
            return
        assert target is not None and started is not None
        run_id = started["run_id"]
        if started.get("status") == "cancelled" and not started.get("session_id"):
            task.collab_stop_requested = True
            task.status = TASK_STATUS_STOPPED
            task.finished_at = datetime.now()
            task.error_message = None
            db.commit()
            return
        if task.collab_stop_requested:
            task.collab_dispatch_after = int(time.time()) + ENGINE_RETRY_SECONDS if stopping else 0
        if task.status == TASK_STATUS_RUNNING:
            task.error_message = None
            db.commit()
            return
        agent_task_service.mark_running(db, task.id, run_id=run_id, session_id=started["session_id"])
        if recovered or (session_id and session_id != started["session_id"]):
            agent_task_service.append_lifecycle(db, task, "shared_context_restored")
            agent_task_service.append_event(
                db, task_id=task.id, tenant_id=task.tenant_id, run_id=f"collab:{task.id}",
                engine_seq=0, event_type="narration",
                payload={"text": "运行会话已恢复，并带入最近的共享对话。"},
            )
        agent_task_service.start_watcher(task.id, target, run_id)
        agent_task_audit_service.record_audit(
            db, tenant_id=task.tenant_id, user_id=task.user_id, task_id=task.id, run_id=run_id,
            event_type="task.start", action="collab.start", args={"thread_id": task.collab_thread_id},
            dedupe_key=f"collab-start:{task.id}",
        )


async def dispatch_loop() -> None:
    while True:
        try:
            with SessionLocal() as db:
                ids = _candidate_tasks(db)
            results = await asyncio.gather(*(_dispatch(task_id) for task_id in ids), return_exceptions=True)
            for result in results:
                if isinstance(result, Exception):
                    log.error("共享任务派发失败", exc_info=(type(result), result, result.__traceback__))
        except Exception:
            log.exception("扫描共享任务队列失败")
        await asyncio.sleep(1)
