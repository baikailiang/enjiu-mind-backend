"""通用智能体任务的服务层：建任务、归属校验、时间线落库、后台消费引擎事件。"""
from __future__ import annotations

import asyncio
import base64
import difflib
import hashlib
import json
import logging
import mimetypes
import os
import random
import re
import socket
import time
import uuid
from contextlib import suppress
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

from sqlalchemy import func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.path_redaction import (
    redact_file_name,
    redact_internal_paths,
    redact_paths_in_obj,
)
from app.db.session import SessionLocal
from app.models.agent_task import (
    ATTACHMENT_STATUS_READY,
    TASK_STATUS_COMPLETED,
    TASK_STATUS_FAILED,
    TASK_STATUS_QUEUED,
    TASK_STATUS_RUNNING,
    TASK_STATUS_STOPPED,
    AgentTask,
    AgentTaskArtifact,
    AgentTaskAttachment,
    AgentTaskAttachmentLink,
    AgentTaskEvent,
)
from app.services.storage import get_storage
from app.services import (
    agent_engine_registry,
    agent_task_audit_service,
    agent_task_quota_service,
)
from app.services.agent_engine_client import (
    event_data,
    iter_engine_events,
    make_client,
)
from app.services.agent_engine_registry import AgentEngineTarget

log = logging.getLogger(__name__)

#: task_id -> 后台消费任务；进程内去重，避免同一任务重复起 watcher
_watchers: dict[int, asyncio.Task] = {}

#: 多进程部署时标识本进程；租约只认 owner 字符串，不依赖机器名或 pid
_WATCHER_ID = f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"

#: 正在优雅下线：watcher 被取消后不要再查引擎兜底，把任务留给其他 worker 接管
_shutting_down = False

#: 租约时长与续期间隔。任务单次最长 900s，45s 租约可容忍两次续期失败；
#: 进程崩溃后租约过期，其他 worker 下次对账时可以接管。
_WATCHER_LEASE_SECONDS = 45
_WATCHER_RENEW_SECONDS = 15


def _lease_now() -> datetime:
    """租约时间统一用 naive UTC，与 DateTime 列的类型保持一致。"""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def acquire_watcher_lease(
    db: Session,
    task_id: int,
    *,
    owner: Optional[str] = None,
    lease_seconds: int = _WATCHER_LEASE_SECONDS,
) -> bool:
    """尝试独占某任务的事件消费权；已有未过期租约时返回 False。"""
    owner = owner or _WATCHER_ID
    now = _lease_now()
    result = db.execute(
        update(AgentTask)
        .where(
            AgentTask.id == task_id,
            AgentTask.status.in_((TASK_STATUS_QUEUED, TASK_STATUS_RUNNING)),
            or_(
                AgentTask.watcher_lease_until.is_(None),
                AgentTask.watcher_lease_until < now,
                AgentTask.watcher_owner == owner,
            ),
        )
        .values(
            watcher_owner=owner,
            watcher_lease_until=now + timedelta(seconds=lease_seconds),
        )
    )
    db.commit()
    return bool(result.rowcount)


def renew_watcher_lease(
    db: Session,
    task_id: int,
    *,
    owner: Optional[str] = None,
    lease_seconds: int = _WATCHER_LEASE_SECONDS,
) -> bool:
    """续期；任务已结束或被其他进程接管时返回 False。"""
    owner = owner or _WATCHER_ID
    result = db.execute(
        update(AgentTask)
        .where(
            AgentTask.id == task_id,
            AgentTask.watcher_owner == owner,
            AgentTask.status.in_((TASK_STATUS_QUEUED, TASK_STATUS_RUNNING)),
        )
        .values(watcher_lease_until=_lease_now() + timedelta(seconds=lease_seconds))
    )
    db.commit()
    return bool(result.rowcount)


def release_watcher_lease(
    db: Session, task_id: int, *, owner: Optional[str] = None
) -> None:
    """主动放掉租约；只清理自己持有的那一份，避免误伤接管者。"""
    owner = owner or _WATCHER_ID
    db.execute(
        update(AgentTask)
        .where(AgentTask.id == task_id, AgentTask.watcher_owner == owner)
        .values(watcher_owner=None, watcher_lease_until=None)
    )
    db.commit()


def _loads(raw: Optional[str], default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return default


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def normalize_title(text: str) -> str:
    return " ".join(text.split())[:160]


def create_task(
    db: Session,
    *,
    tenant_id: int,
    user_id: int,
    input_text: str,
    client_request_id: Optional[str],
    target: AgentEngineTarget,
    permission_mode: str = "default",
    model_id: Optional[int] = None,
    model_name: Optional[str] = None,
    team_json: Optional[str] = None,
    thread_id: Optional[int] = None,
    parent_task_id: Optional[int] = None,
    turn_index: int = 0,
) -> tuple[AgentTask, bool]:
    """返回 (task, created)；client_request_id 命中时直接返回已有任务。"""
    if client_request_id:
        existing = db.scalar(
            select(AgentTask).where(
                AgentTask.user_id == user_id,
                AgentTask.collab_thread_id.is_(None),
                AgentTask.client_request_id == client_request_id,
            )
        )
        if existing is not None:
            return existing, False

    task = AgentTask(
        tenant_id=tenant_id,
        user_id=user_id,
        title=normalize_title(input_text),
        input_text=input_text.strip(),
        status=TASK_STATUS_QUEUED,
        permission_mode=permission_mode,
        model_id=model_id,
        model_name=(model_name or "")[:128] or None,
        engine_instance_id=target.instance_id,
        engine_agent_id=target.agent_id,
        client_request_id=client_request_id,
        thread_id=thread_id,
        parent_task_id=parent_task_id,
        turn_index=max(0, int(turn_index or 0)),
        plan_json="[]",
        team_json=team_json,
        tools_json="[]",
        usage_json="{}",
    )
    db.add(task)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        if client_request_id:
            existing = db.scalar(
                select(AgentTask).where(
                    AgentTask.user_id == user_id,
                    AgentTask.collab_thread_id.is_(None),
                    AgentTask.client_request_id == client_request_id,
                )
            )
            if existing is not None:
                return existing, False
        raise
    db.refresh(task)
    if task.thread_id is None:
        # 首轮任务自己就是一个线程
        task.thread_id = task.id
        db.commit()
        db.refresh(task)
    append_lifecycle(db, task, "queued")
    return task, True


def get_by_client_request_id(
    db: Session, *, user_id: int, client_request_id: str
) -> Optional[AgentTask]:
    return db.scalar(
        select(AgentTask).where(
            AgentTask.user_id == user_id,
            AgentTask.collab_thread_id.is_(None),
            AgentTask.client_request_id == client_request_id,
        )
    )


def get_owned(
    db: Session, task_id: int, *, tenant_id: int, user_id: int
) -> Optional[AgentTask]:
    return db.scalar(
        select(AgentTask).where(
            AgentTask.id == task_id,
            AgentTask.tenant_id == tenant_id,
            AgentTask.user_id == user_id,
            AgentTask.collab_thread_id.is_(None),
        )
    )


def list_owned(
    db: Session, *, tenant_id: int, user_id: int, limit: int = 50, offset: int = 0
) -> list[AgentTask]:
    return list(
        db.scalars(
            select(AgentTask)
            .where(
                AgentTask.tenant_id == tenant_id,
                AgentTask.user_id == user_id,
                AgentTask.collab_thread_id.is_(None),
            )
            .order_by(AgentTask.updated_at.desc(), AgentTask.id.desc())
            .limit(limit)
            .offset(offset)
        ).all()
    )


def reset_for_retry(db: Session, task_id: int) -> Optional[AgentTask]:
    task = db.get(AgentTask, task_id)
    if task is None:
        return None
    task.status = TASK_STATUS_QUEUED
    task.engine_run_id = None
    task.engine_session_id = None
    task.plan_json = "[]"
    task.tools_json = "[]"
    task.usage_json = "{}"
    task.result_text = None
    task.error_message = None
    task.pending_input_json = None
    task.started_at = None
    task.finished_at = None
    task.watcher_owner = None
    task.watcher_lease_until = None
    task.usage_counted_run_id = None
    db.query(AgentTaskEvent).filter(AgentTaskEvent.task_id == task_id).delete(
        synchronize_session=False
    )
    keys = clear_artifacts(db, task_id)
    db.commit()
    for key in keys:
        try:
            get_storage().delete(key)
        except Exception:  # noqa: BLE001
            log.warning("重试清理旧产物失败：%s", key, exc_info=True)
    db.refresh(task)
    append_lifecycle(db, task, "queued")
    return task


def mark_running(
    db: Session, task_id: int, *, run_id: str, session_id: Optional[str]
) -> None:
    task = db.get(AgentTask, task_id)
    if task is None:
        return
    task.status = TASK_STATUS_RUNNING
    task.engine_run_id = run_id
    task.engine_session_id = session_id or task.engine_session_id
    task.started_at = task.started_at or datetime.now()
    task.error_message = None
    db.commit()


_TOOL_STRING_LIMIT = 2000


def _compact_tool_value(value: Any) -> Any:
    if isinstance(value, str):
        return value[:_TOOL_STRING_LIMIT] + ("…" if len(value) > _TOOL_STRING_LIMIT else "")
    if isinstance(value, list):
        return [_compact_tool_value(item) for item in value[:50]]
    if isinstance(value, dict):
        return {str(key): _compact_tool_value(item) for key, item in value.items()}
    return value


def _compact_tools_for_storage(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """工具时间线只保存展示所需摘要，避免编辑器补丁/长命令把 JSON 撑爆。"""
    return [_compact_tool_value(item) for item in tools]


def save_timeline(
    db: Session,
    task_id: int,
    *,
    plan: Optional[list[dict[str, Any]]] = None,
    tools: Optional[list[dict[str, Any]]] = None,
    usage: Optional[dict[str, Any]] = None,
) -> None:
    task = db.get(AgentTask, task_id)
    if task is None:
        return
    if plan is not None:
        task.plan_json = _dumps(plan)
    if tools is not None:
        task.tools_json = _dumps(_compact_tools_for_storage(tools))
    if usage is not None:
        task.usage_json = _dumps(usage)
    db.commit()


def save_team_state(
    db: Session, task_id: int, state: Optional[dict[str, Any]]
) -> None:
    task = db.get(AgentTask, task_id)
    if task is None:
        return
    task.team_state_json = _dumps(state) if state else None
    db.commit()


def set_pending_input(
    db: Session, task_id: int, payload: Optional[dict[str, Any]]
) -> None:
    task = db.get(AgentTask, task_id)
    if task is None:
        return
    task.pending_input_json = _dumps(payload) if payload else None
    db.commit()


def clear_pending_input(db: Session, task_id: int) -> None:
    set_pending_input(db, task_id, None)


def mark_running_tools_terminal(
    db: Session, task_id: int, status: str
) -> list[dict[str, Any]]:
    """任务终态时收尾所有仍 running 的工具，避免前端一直转圈。"""
    task = db.get(AgentTask, task_id)
    if task is None:
        return []
    terminal = (
        "stopped"
        if status == TASK_STATUS_STOPPED
        else "failed"
        if status == TASK_STATUS_FAILED
        else "ok"
    )
    tools = _loads(task.tools_json, [])
    changed = False
    for item in tools:
        if isinstance(item, dict) and item.get("status") == "running":
            item["status"] = terminal
            if terminal == "failed" and not item.get("summary"):
                item["summary"] = "工具未返回结果，任务已结束"
            changed = True
    if changed:
        task.tools_json = _dumps(_compact_tools_for_storage(tools))
        db.commit()
    return tools


def mark_running_tools_stopped(
    db: Session, task_id: int
) -> list[dict[str, Any]]:
    return mark_running_tools_terminal(db, task_id, TASK_STATUS_STOPPED)


def finalize(
    db: Session,
    task_id: int,
    *,
    status: str,
    result: Optional[str] = None,
    error: Optional[str] = None,
    plan: Optional[list[dict[str, Any]]] = None,
    tools: Optional[list[dict[str, Any]]] = None,
    usage: Optional[dict[str, Any]] = None,
) -> None:
    task = db.get(AgentTask, task_id)
    if task is None:
        return
    task.status = status
    task.pending_input_json = None
    if result is not None:
        task.result_text = result
    if error:
        task.error_message = error[:1000]
    elif status in (TASK_STATUS_COMPLETED, TASK_STATUS_STOPPED):
        task.error_message = None
    if plan is not None:
        task.plan_json = _dumps(plan)
    if tools is not None:
        task.tools_json = _dumps(_compact_tools_for_storage(tools))
    if usage is not None:
        task.usage_json = _dumps(usage)
    task.finished_at = datetime.now()
    # 终态任务不再需要消费租约；清空后其他进程的对账不会误判为“仍有 watcher”
    task.watcher_owner = None
    task.watcher_lease_until = None
    db.commit()

    final_usage = usage if usage is not None else _loads(task.usage_json, {})
    tokens = agent_task_quota_service.total_tokens(final_usage)
    run_key = task.engine_run_id or f"task-{task.id}"
    if tokens > 0 and task.usage_counted_run_id != run_key:
        task.usage_counted_run_id = run_key
        db.commit()
        agent_task_quota_service.add_tokens(
            db=db,
            tenant_id=task.tenant_id,
            user_id=task.user_id,
            tokens=tokens,
        )
    agent_task_audit_service.record_audit(
        db,
        tenant_id=task.tenant_id,
        user_id=task.user_id,
        task_id=task.id,
        run_id=task.engine_run_id,
        event_type="task.finish",
        action=status,
        result_status=status,
        detail={"tokens": tokens},
        dedupe_key=f"finish:{task.id}:{run_key}",
    )


_TECH_ERROR_RE = re.compile(
    r"(DataError|IntegrityError|OperationalError|pymysql|\[SQL:|parameters:|"
    r"sqlalchemy\.exc|Traceback \(most recent call last\))",
    re.IGNORECASE,
)


def _public_error(message: Any) -> str:
    """对外错误只保留用户可理解的信息，数据库/SQL/堆栈细节只进日志。"""
    text = _redact_internal_paths(str(message or "")).strip()
    if not text:
        return ""
    lowered = text.lower()
    if (
        "insufficient balance" in lowered
        or "quota" in lowered
        or "402" in lowered
        or "余额不足" in text
    ):
        return "模型账户余额不足或额度已用尽，请充值或更换模型后重试。"
    if "timeout" in lowered or "timed out" in lowered:
        return "任务执行超时，请检查任务引擎或模型状态后重试。"
    if (
        "connecterror" in lowered
        or "all connection attempts failed" in lowered
        or "connection refused" in lowered
        or "connection reset" in lowered
    ):
        return "无法连接任务服务，请确认服务已启动后重试。"
    if (
        "transportclosederror" in lowered
        or "transport closed" in lowered
        or "broken pipe" in lowered
    ):
        return "任务执行进程异常退出，请重试。"
    if "unicodeencodeerror" in lowered or "unicodedecodeerror" in lowered:
        return "任务输出编码异常，请重试。"
    if "dsh 模型调用失败" in text or "模型调用失败" in text:
        return "模型调用失败，请检查模型配置或账户额度后重试。"
    if _TECH_ERROR_RE.search(text):
        return "任务执行过程中出现存储异常，已保留已完成结果，请重试。"
    if lowered in ("runtime_error", "internal", "internal_error"):
        return "任务执行过程中出现异常，已结束；请重试。"
    return text


def _iso_utc(value: Optional[datetime]) -> Optional[str]:
    """统一把数据库里的 naive 本地时间或 aware 时间输出为带偏移的 ISO。"""
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.astimezone()
    return value.astimezone(timezone.utc).isoformat()


def mark_failed(db: Session, task_id: int, error: str) -> None:
    finalize(
        db,
        task_id,
        status=TASK_STATUS_FAILED,
        error=_public_error(error),
    )


def _tool_action(name: str, args: Any) -> str:
    """把技术工具调用翻译成用户能看懂的动作，不输出内部路径。"""
    tool = str(name or "").strip()
    data = args if isinstance(args, dict) else {}
    path = str(data.get("file_path") or data.get("path") or "")
    base = os.path.basename(path.replace("\\", "/")) if path else ""

    if tool in ("pwsh", "bash", "shell", "terminal"):
        command = str(data.get("command") or data.get("cmd") or "")
        lowered = command.lower()
        if "pip install" in lowered or "pip3 install" in lowered:
            return "安装运行依赖"
        if (
            "python --version" in lowered
            or "get-location" in lowered
            or "get-childitem" in lowered
            or "where " in lowered
            or "which " in lowered
        ):
            return "检查运行环境"
        if "select-string" in lowered or "get-content" in lowered or "type " in lowered:
            return "检查文件内容"
        if (
            "set-content" in lowered
            or "out-file" in lowered
            or "new-item" in lowered
            or " > " in lowered
        ):
            return "写入文件"
        if "python " in lowered or "py " in lowered:
            return "运行脚本"
        return "运行命令"

    if tool == "str_replace_editor":
        command = str(data.get("command") or "")
        action = {
            "view": "查看文件",
            "create": "创建文件",
            "str_replace": "修改文件",
            "insert": "修改文件",
        }.get(command, "编辑文件")
        return f"{action}：{base}" if base else action

    labels = {
        "kb_search": "检索知识库",
        "web_search": "搜索公开资料",
        "web_fetch": "读取网页",
        "http_fetch": "读取链接",
        "read_image": "查看图片",
        "subagent": "委派专业成员",
        "mcp_list": "查看可用工具",
        "mcp_call": "调用企业工具",
        "skill": "加载技能",
    }
    if tool.startswith("doc_"):
        return "读取文档内容"
    if tool in ("kb_doc_outline", "kb_doc_read"):
        return "读取知识库文档"
    if tool == "office_create":
        fmt = str(data.get("format") or "").strip().lower().lstrip(".")
        if not fmt:
            name = str(data.get("filename") or "")
            fmt = os.path.splitext(name)[1].strip().lower().lstrip(".")
        return {
            "xlsx": "生成 Excel 表格",
            "pptx": "生成 PPT 演示文稿",
        }.get(fmt, "生成 Word 文档")
    if tool == "office_read":
        return "读取 Office 文件"
    return labels.get(tool, f"调用 {tool}" if tool else "调用工具")


def _fallback_narration(action: str) -> str:
    """模型没有过程旁白时，用工具动作生成一句具体、非阶段化的兜底。"""
    text = " ".join(str(action or "").split()).strip().rstrip("。！？!?")
    if not text:
        return ""
    if text.startswith(("先", "我", "正在")):
        return f"{text}。"
    if text == "调用工具":
        return "先确认当前可用的工具。"
    return f"先{text}。"


def _short_value(value: Any, limit: int = 80) -> str:
    text = " ".join(str(value or "").split())
    return text[:limit]


def _display_tool_status(status: str) -> str:
    return {"ok": "done", "error": "failed"}.get(status, status or "done")


def _line_diff_stats(old: str, new: str) -> tuple[int, int]:
    old_lines = (old or "").splitlines()
    new_lines = (new or "").splitlines()
    if not old_lines:
        return len(new_lines), 0
    if not new_lines:
        return 0, len(old_lines)
    added = removed = 0
    matcher = difflib.SequenceMatcher(a=old_lines, b=new_lines)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag in ("replace", "delete"):
            removed += i2 - i1
        if tag in ("replace", "insert"):
            added += j2 - j1
    return added, removed


def _tool_context_event(tool: dict[str, Any], args: dict[str, Any]) -> dict[str, Any] | None:
    name = str(tool.get("name") or "")
    command = str(args.get("command") or "")
    source = ""
    target = ""
    if name in ("kb_search", "search"):
        source, target = "知识库", args.get("query")
    elif name in ("kb_doc_outline", "kb_doc_read", "doc_brief", "doc_outline",
                  "doc_section", "doc_table", "doc_search"):
        source, target = "知识库文档", args.get("doc_id") or args.get("query")
    elif name == "office_read":
        source, target = "Office 文件", args.get("filename")
    elif name == "read_image":
        source, target = "图片", args.get("path") or args.get("file_path")
    elif name in ("web_fetch", "http_fetch"):
        source, target = "网页", args.get("url")
    elif name == "web_search":
        source, target = "公开资料", args.get("query")
    elif name == "str_replace_editor" and command == "view":
        source, target = "文件", args.get("path") or args.get("file_path")
    elif name in ("pwsh", "bash", "shell", "terminal"):
        lowered = command.lower()
        if any(token in lowered for token in ("get-content", "select-string",
                                               "cat ", "type ", "head ", "tail ",
                                               "findstr")):
            source, target = "命令输出", _short_value(command, 60)
    elif name.startswith("memory_"):
        source, target = "记忆", args.get("query") or args.get("name")
    if not source:
        return None
    count = 1
    summary = str(tool.get("summary") or "")
    try:
        parsed = json.loads(summary)
        if isinstance(parsed, dict):
            candidate = parsed.get("count")
            if isinstance(candidate, int):
                count = candidate
    except (TypeError, ValueError):
        pass
    return {
        "kind": "context_read",
        "id": f"context-{tool.get('id')}",
        "source": source,
        "target": _short_value(target),
        "count": max(0, count),
        "status": _display_tool_status(str(tool.get("status") or "")),
        "duration_ms": int(tool.get("duration_ms") or 0),
        "at": tool.get("started_at"),
    }


def _tool_file_change(tool: dict[str, Any], args: dict[str, Any]) -> dict[str, Any] | None:
    name = str(tool.get("name") or "")
    command = str(args.get("command") or "")
    path = str(args.get("path") or args.get("file_path") or "").strip()
    additions = deletions = 0
    generated = False
    if name == "str_replace_editor":
        if command == "view":
            return None
        if not path:
            return None
        if command == "create":
            additions, deletions = _line_diff_stats("", str(args.get("file_text") or ""))
        elif command == "insert":
            additions, deletions = _line_diff_stats("", str(args.get("new_str") or ""))
        else:
            additions, deletions = _line_diff_stats(
                str(args.get("old_str") or ""),
                str(args.get("new_str") or ""),
            )
    elif name == "office_create":
        path = str(args.get("filename") or args.get("title") or "").strip()
        generated = True
    elif name in ("write", "edit", "apply_patch"):
        if not path:
            return None
        additions, deletions = _line_diff_stats(
            str(args.get("old_str") or args.get("old") or ""),
            str(args.get("new_str") or args.get("new") or args.get("content") or ""),
        )
    else:
        return None
    if not path:
        return None
    return {
        "kind": "file_change",
        "id": f"file-{tool.get('id')}",
        "files": [
            {
                "path": _redact_internal_paths(path),
                "additions": additions,
                "deletions": deletions,
                "generated": generated,
            }
        ],
        "additions": additions,
        "deletions": deletions,
        "status": _display_tool_status(str(tool.get("status") or "")),
        "at": tool.get("ended_at") or tool.get("started_at"),
    }


def _expand_timeline_tools(
    blocks: list[dict[str, Any]],
    tool_args: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    """把连续工具组拆成上下文/文件/错误/工具明细块。"""
    expanded: list[dict[str, Any]] = []
    for block in blocks:
        if block.get("kind") != "tool_group":
            expanded.append(block)
            continue
        pending: list[dict[str, Any]] = []

        def flush_pending_tools() -> None:
            if not pending:
                return
            expanded.append(
                {
                    "kind": "tool_group",
                    "id": f"{block.get('id')}-{len(expanded)}",
                    "tools": list(pending),
                    "started_at": pending[0].get("started_at"),
                    "ended_at": pending[-1].get("ended_at"),
                }
            )
            pending.clear()

        for tool in block.get("tools") or []:
            if not isinstance(tool, dict):
                continue
            args = tool_args.get(str(tool.get("id") or "")) or {}
            if _display_tool_status(str(tool.get("status") or "")) == "failed":
                flush_pending_tools()
                expanded.append(
                    {
                        "kind": "error",
                        "id": f"error-{tool.get('id')}",
                        "tool": str(tool.get("name") or ""),
                        "message": _short_value(
                            tool.get("summary") or tool.get("action") or "执行失败",
                            300,
                        ),
                        "at": tool.get("ended_at") or tool.get("started_at"),
                    }
                )
                continue
            context = _tool_context_event(tool, args)
            if context is not None:
                flush_pending_tools()
                expanded.append(context)
                continue
            file_change = _tool_file_change(tool, args)
            if file_change is not None:
                flush_pending_tools()
                last = expanded[-1] if expanded else None
                if last and last.get("kind") == "file_change":
                    last["files"].extend(file_change["files"])
                    last["additions"] += file_change["additions"]
                    last["deletions"] += file_change["deletions"]
                    last["status"] = file_change["status"]
                    last["at"] = file_change["at"]
                else:
                    expanded.append(file_change)
                continue
            pending.append(tool)
        flush_pending_tools()
    return expanded


def _terminal_tools_for_display(items: list[Any], status: str) -> list[Any]:
    """终态任务的历史快照里若仍有 running 工具，出站时收尾，避免前端转圈。"""
    terminal = (
        "stopped" if status == TASK_STATUS_STOPPED
        else "error" if status == TASK_STATUS_FAILED
        else "ok"
    )
    for item in items:
        if isinstance(item, dict) and item.get("status") == "running":
            item["status"] = terminal
    return items


def _sanitize_tools(items: list[Any]) -> list[Any]:
    for item in items:
        if not isinstance(item, dict):
            continue
        summary = item.get("summary")
        if isinstance(summary, str):
            summary = _redact_internal_paths(summary)
            item["summary"] = summary
            if item.get("status") != "error" and (
                summary.startswith("Error:") or "工作区权限初始化失败" in summary
            ):
                item["status"] = "error"
    return items


def _event_time(row: AgentTaskEvent, payload: dict[str, Any]) -> Optional[str]:
    value = payload.get("at")
    if isinstance(value, str) and value:
        return value
    return _iso_utc(row.created_at)


def build_timeline_blocks(db: Session, task: AgentTask) -> list[dict[str, Any]]:
    """把按序事件投影成 narration / tool_group / lifecycle 块。

    时间线只看事实事件；最终回答会在 `_timeline_process_text` 中裁掉，
    因此这里不会把最终回答重复放进过程。
    """
    rows = db.scalars(
        select(AgentTaskEvent)
        .where(
            AgentTaskEvent.task_id == task.id,
            AgentTaskEvent.type.in_(
                (
                    "narration",
                    "assistant.message",
                    "tool.start",
                    "tool.end",
                    "lifecycle",
                    "subagent.started",
                    "subagent.finished",
                    "team.member.activity",
                    "error",
                )
            ),
        )
        .order_by(AgentTaskEvent.id.asc())
    ).all()
    final_text = task.result_text or ""
    snapshot = {
        str(item.get("id")): item
        for item in _loads(task.tools_json, [])
        if isinstance(item, dict) and item.get("id")
    }
    blocks: list[dict[str, Any]] = []
    tools_by_id: dict[str, dict[str, Any]] = {}
    tool_args: dict[str, dict[str, Any]] = {}

    def close_lifecycle(at: Optional[str]) -> None:
        if blocks and blocks[-1].get("kind") == "lifecycle" and not blocks[-1].get("ended_at"):
            blocks[-1]["ended_at"] = at

    for row in rows:
        payload = _loads(row.payload_json, {})
        at = _event_time(row, payload)
        if row.type == "lifecycle":
            phase = str(payload.get("phase") or "")
            if not phase:
                continue
            if blocks and blocks[-1].get("kind") == "lifecycle":
                blocks[-1]["phase"] = phase
                continue
            close_lifecycle(at)
            blocks.append(
                {
                    "kind": "lifecycle",
                    "id": f"lifecycle-{row.id}",
                    "phase": phase,
                    "started_at": at,
                    "ended_at": None,
                }
            )
            continue
        if row.type in ("narration", "assistant.message"):
            text = _redact_internal_paths(str(payload.get("text") or "")).strip()
            close_lifecycle(at)
            if row.type == "assistant.message":
                if bool(payload.get("is_final")):
                    continue
                process_text = str(payload.get("process_text") or "").strip()
                if process_text:
                    text = process_text
                else:
                    text = _timeline_process_text(text, final_text)
            if not text:
                continue
            source = str(
                payload.get("source")
                or ("system" if row.type == "narration" else "model")
            )
            blocks.append(
                {
                    "kind": "narration",
                    "id": f"narration-{row.id}",
                    "text": text,
                    "source": source,
                    "step_id": payload.get("plan_step_id"),
                    "at": at,
                }
            )
            continue
        if row.type in ("subagent.started", "subagent.finished"):
            name = str(payload.get("name") or payload.get("label") or "子代理")
            blocks.append(
                {
                    "kind": "agent_message",
                    "id": f"agent-{row.id}",
                    "from": name,
                    "message_kind": "status",
                    "text": "已委派" if row.type == "subagent.started" else "已返回",
                    "at": at,
                }
            )
            continue
        if row.type == "team.member.activity":
            activity = payload.get("activity") or []
            last_activity = activity[-1] if isinstance(activity, list) and activity else {}
            tool_name = str(
                (last_activity or {}).get("tool") or payload.get("last_tool") or ""
            )
            if tool_name == "send_message":
                blocks.append(
                    {
                        "kind": "agent_message",
                        "id": f"agent-message-{row.id}",
                        "from": str(payload.get("name") or "成员"),
                        "message_kind": "incoming",
                        "text": "收到消息",
                        "at": at,
                    }
                )
            continue
        if row.type == "error":
            message = _public_error(str(payload.get("message") or ""))
            if message:
                blocks.append(
                    {
                        "kind": "error",
                        "id": f"error-{row.id}",
                        "message": message,
                        "at": at,
                    }
                )
            continue
        if row.type == "tool.start":
            tool_id = str(payload.get("id") or "")
            if not tool_id:
                continue
            close_lifecycle(at)
            tool_args[tool_id] = (
                payload.get("args") if isinstance(payload.get("args"), dict) else {}
            )
            tool = {
                "id": tool_id,
                "name": str(payload.get("name") or ""),
                "action": str(payload.get("action") or ""),
                "status": "running",
                "summary": "",
                "duration_ms": 0,
                "plan_step_id": payload.get("plan_step_id"),
                "started_at": at,
                "ended_at": None,
            }
            tools_by_id[tool_id] = tool
            if blocks and blocks[-1].get("kind") == "tool_group":
                blocks[-1]["tools"].append(tool)
                blocks[-1]["ended_at"] = None
            else:
                blocks.append(
                    {
                        "kind": "tool_group",
                        "id": f"tool-group-{row.id}",
                        "tools": [tool],
                        "started_at": at,
                        "ended_at": None,
                    }
                )
            continue
        if row.type == "tool.end":
            tool_id = str(payload.get("id") or "")
            tool = tools_by_id.get(tool_id)
            if tool is None:
                continue
            tool["status"] = str(payload.get("status") or "ok")
            tool["summary"] = _redact_internal_paths(
                str(payload.get("summary") or "")
            )[:300]
            tool["duration_ms"] = int(payload.get("duration_ms") or 0)
            tool["ended_at"] = at
            for block in reversed(blocks):
                if block.get("kind") == "tool_group" and tool in block.get("tools", []):
                    if all(item.get("ended_at") for item in block["tools"]):
                        block["ended_at"] = at
                    break

    # 用任务快照校正在途/历史工具状态（事件缺失时也能正确收尾）
    for tool in tools_by_id.values():
        saved = snapshot.get(tool["id"]) or {}
        if not saved:
            continue
        if saved.get("name"):
            tool["name"] = str(saved.get("name"))
        if saved.get("action"):
            tool["action"] = str(saved.get("action"))
        if saved.get("status"):
            tool["status"] = str(saved.get("status"))
        if saved.get("summary"):
            tool["summary"] = str(saved.get("summary"))[:300]
        if saved.get("duration_ms"):
            tool["duration_ms"] = int(saved.get("duration_ms") or 0)

    blocks = _expand_timeline_tools(blocks, tool_args)

    if task.status in (TASK_STATUS_COMPLETED, TASK_STATUS_FAILED, TASK_STATUS_STOPPED):
        finish = _iso_utc(task.finished_at or task.updated_at)
        terminal = (
            "stopped" if task.status == TASK_STATUS_STOPPED
            else "error" if task.status == TASK_STATUS_FAILED
            else "ok"
        )
        close_lifecycle(finish)
        for block in blocks:
            if block.get("kind") != "tool_group":
                continue
            for tool in block.get("tools", []):
                if tool.get("status") == "running":
                    tool["status"] = terminal
                if not tool.get("ended_at"):
                    tool["ended_at"] = finish
            if not block.get("ended_at"):
                block["ended_at"] = finish

    if task.status == TASK_STATUS_FAILED and task.error_message:
        if not any(block.get("kind") == "error" for block in blocks):
            blocks.append(
                {
                    "kind": "error",
                    "id": f"task-error-{task.id}",
                    "message": _public_error(task.error_message),
                    "at": _iso_utc(task.finished_at or task.updated_at),
                }
            )
    return blocks


def serialize(
    task: AgentTask, *, db: Optional[Session] = None
) -> dict[str, Any]:
    """任务出站唯一出口：递归脱敏所有字符串字段（含 plan / tools / pending_input）。"""
    data: dict[str, Any] = {
        "id": task.id,
        "title": task.title or normalize_title(task.input_text),
        "input": task.input_text,
        "status": task.status,
        "permission_mode": task.permission_mode,
        "model_id": task.model_id,
        "model_name": task.model_name,
        "result": _redact_internal_paths(task.result_text or ""),
        "error": _public_error(task.error_message),
        "plan": _loads(task.plan_json, []),
        "team": _loads(task.team_json, {}) if task.team_json else {},
        "team_state": _loads(task.team_state_json, {})
        if task.team_state_json
        else {},
        "tools": _terminal_tools_for_display(
            _sanitize_tools(_loads(task.tools_json, [])), task.status
        ),
        "usage": _loads(task.usage_json, {}),
        "pending_input": _loads(task.pending_input_json, None)
        if task.pending_input_json
        else None,
        "engine_run_id": task.engine_run_id,
        "engine_session_id": task.engine_session_id,
        "thread_id": task.thread_id,
        "parent_task_id": task.parent_task_id,
        "turn_index": int(task.turn_index or 0),
        "created_at": _iso_utc(task.created_at),
        "updated_at": _iso_utc(task.updated_at),
        "started_at": _iso_utc(task.started_at),
        "finished_at": _iso_utc(task.finished_at),
    }
    if db is not None:
        data["timeline_blocks"] = build_timeline_blocks(db, task)
        data["attachments"] = [
            serialize_attachment(row) for row in list_task_attachments(db, task.id)
        ]
        data["thread_attachments"] = (
            [
                serialize_attachment(row)
                for row in list_thread_attachments(
                    db,
                    tenant_id=task.tenant_id,
                    user_id=task.user_id,
                    thread_id=task.thread_id,
                )
            ]
            if task.thread_id
            else []
        )
    return redact_paths_in_obj(data)


def append_lifecycle(
    db: Session,
    task: AgentTask,
    phase: str,
    *,
    at: Optional[datetime] = None,
) -> None:
    """任务级生命周期事件；只给前端计时节点使用，不写可见阶段文案。"""
    moment = at or datetime.now(timezone.utc)
    append_event(
        db,
        task_id=task.id,
        tenant_id=task.tenant_id,
        run_id=f"lifecycle:{task.id}",
        engine_seq=uuid.uuid4().int % 2_000_000_000,
        event_type="lifecycle",
        payload={"phase": phase, "at": moment.isoformat()},
    )


def append_event(
    db: Session,
    *,
    task_id: int,
    tenant_id: int,
    run_id: str,
    engine_seq: int,
    event_type: str,
    payload: dict[str, Any],
) -> None:
    event = AgentTaskEvent(
        task_id=task_id,
        tenant_id=tenant_id,
        run_id=run_id,
        engine_seq=max(0, int(engine_seq or 0)),
        type=event_type,
        payload_json=_dumps(payload),
    )
    db.add(event)
    try:
        db.commit()
    except IntegrityError:
        # 同一个引擎事件被重复消费（watcher 重启/多进程）时幂等跳过
        db.rollback()


def list_events(
    db: Session, task_id: int, *, after_id: int = 0, limit: int = 200
) -> list[AgentTaskEvent]:
    return list(
        db.scalars(
            select(AgentTaskEvent)
            .where(
                AgentTaskEvent.task_id == task_id,
                AgentTaskEvent.id > after_id,
            )
            .order_by(AgentTaskEvent.id.asc())
            .limit(limit)
        ).all()
    )


# 路径脱敏已抽到 `app/core/path_redaction.py`（出站唯一出口）。
# 这里保留内部别名，既有调用点不用改。
_redact_internal_paths = redact_internal_paths


def _input_timeout_notice(payload: dict[str, Any]) -> str:
    kind = str(payload.get("kind") or "")
    if kind == "ask":
        option = str(payload.get("default_option") or "").strip()
        label = str(payload.get("default_label") or "").strip()
        if option:
            suffix = f"「{label}」" if label else ""
            return f"系统提示：询问超时，未收到回答，已按默认选项 {option}{suffix}继续执行"
        return "系统提示：询问超时，未收到回答，已按保守策略继续执行"
    if kind == "approval":
        return "系统提示：审批超时，未收到确认，已按拒绝处理，相关操作不会执行"
    return ""


def _normalize_process_text(text: str) -> str:
    return re.sub(r"\s+", " ", _redact_internal_paths(text or "")).strip()


def _is_final_process_message(message: str, final_text: str) -> bool:
    """判断过程消息是否只是最终回答的重复。"""
    normalized_message = _normalize_process_text(message)
    normalized_final = _normalize_process_text(final_text)
    if not normalized_message or not normalized_final:
        return False
    if normalized_message == normalized_final:
        return True
    if len(normalized_final) >= 20 and normalized_final in normalized_message:
        return True
    marker = "## 假设与限制"
    if marker in normalized_final:
        return normalized_final.split(marker, 1)[0].strip() == normalized_message
    return False


def _timeline_process_text(message: str, final_text: str) -> str:
    """过程消息里若包含最终回答，只保留它前面的思考部分。"""
    if not final_text:
        return message
    if final_text in message:
        return message.split(final_text, 1)[0].rstrip()
    if _is_final_process_message(message, final_text):
        return ""
    # 流式消息可能在最终回答中途被截断：消息尾部是 final 的前缀时也要裁掉。
    for size in range(min(len(message), len(final_text)), 7, -1):
        if message.endswith(final_text[:size]):
            return message[:-size].rstrip()
    return message


def list_process_message_items(db: Session, task_id: int) -> list[dict[str, Any]]:
    """按落库顺序取出过程消息和系统提示，并保留所属计划步骤。"""
    rows = db.scalars(
        select(AgentTaskEvent)
        .where(
            AgentTaskEvent.task_id == task_id,
            AgentTaskEvent.type.in_(
                ("narration", "assistant.message", "input.answered")
            ),
        )
        .order_by(AgentTaskEvent.id.asc())
    ).all()
    task = db.get(AgentTask, task_id)
    final_text = (task.result_text or "") if task is not None else ""
    items: list[dict[str, Any]] = []
    for row in rows:
        payload = _loads(row.payload_json, {})
        if row.type in ("narration", "assistant.message"):
            if row.type == "assistant.message" and bool(payload.get("is_final")):
                continue
            text = payload.get("text")
            if isinstance(text, str) and text.strip():
                if row.type == "assistant.message":
                    process_text = str(payload.get("process_text") or "").strip()
                    processed = process_text or _timeline_process_text(
                        _redact_internal_paths(text), final_text
                    )
                else:
                    processed = _redact_internal_paths(text)
                if processed:
                    items.append(
                        {
                            "text": processed,
                            "step_id": payload.get("plan_step_id"),
                        }
                    )
            continue
        if str(payload.get("status") or "") == "timeout":
            notice = _input_timeout_notice(payload)
            if notice:
                items.append({"text": notice, "step_id": None})
    return items


def list_process_messages(db: Session, task_id: int) -> list[str]:
    """按落库顺序取出过程消息文本，供旧调用方使用。"""
    return [item["text"] for item in list_process_message_items(db, task_id)]


def last_engine_seq(db: Session, task_id: int, run_id: str) -> int:
    value = db.scalar(
        select(func.max(AgentTaskEvent.engine_seq)).where(
            AgentTaskEvent.task_id == task_id,
            AgentTaskEvent.run_id == run_id,
        )
    )
    return int(value or 0)


def delete_events(db: Session, task_id: int) -> None:
    db.query(AgentTaskEvent).filter(AgentTaskEvent.task_id == task_id).delete(
        synchronize_session=False
    )
    db.commit()


def serialize_event(event: AgentTaskEvent) -> dict[str, Any]:
    return {
        "id": event.id,
        "type": event.type,
        # SSE 是流式主通道：payload 里的 delta / assistant_message 同样可能带
        # 工作区绝对路径，必须在这里脱敏，不能指望前端兜底。
        "payload": redact_paths_in_obj(_loads(event.payload_json, {})),
        "created_at": _iso_utc(event.created_at),
    }


ARTIFACT_KIND_BY_EXT = {
    ".md": "md",
    ".markdown": "md",
    ".txt": "txt",
    ".doc": "docx",
    ".docx": "docx",
    ".pptx": "pptx",
    ".xlsx": "xlsx",
    ".xls": "xlsx",
    ".csv": "xlsx",
    ".pdf": "pdf",
    ".png": "image",
    ".jpg": "image",
    ".jpeg": "image",
    ".webp": "image",
}
MAX_ARTIFACT_BYTES = 50 * 1024 * 1024


def artifact_kind_for(name: str) -> str:
    return ARTIFACT_KIND_BY_EXT.get(Path(name).suffix.lower(), "other")


def _safe_artifact_name(name: str) -> str:
    base = Path(name).name
    cleaned = "".join(ch if ch.isalnum() or ch in "._-()" else "_" for ch in base)
    return cleaned[:160] or "artifact"


def list_artifacts(db: Session, task_id: int) -> list[AgentTaskArtifact]:
    return list(
        db.scalars(
            select(AgentTaskArtifact)
            .where(AgentTaskArtifact.task_id == task_id)
            .order_by(AgentTaskArtifact.id.asc())
        ).all()
    )


def serialize_artifact(artifact: AgentTaskArtifact) -> dict[str, Any]:
    return {
        "id": artifact.id,
        # 产物名可能夹带工作区路径：只保留文件名，避免出现「工作区/a.md」
        "name": redact_file_name(artifact.name),
        "kind": artifact.kind,
        "mime": artifact.mime,
        "size": artifact.size_bytes,
        "created_at": artifact.created_at.isoformat()
        if artifact.created_at
        else None,
    }


# ---------- 附件 ----------

MAX_ATTACHMENT_BYTES = 8 * 1024 * 1024
MAX_ATTACHMENTS_PER_TASK = 8
MAX_ATTACHMENTS_TOTAL_BYTES = 20 * 1024 * 1024


class AttachmentNotFound(LookupError):
    pass


class AttachmentLimitError(ValueError):
    pass


def _attachment_display_name(name: str) -> str:
    candidate = Path(str(name or "").replace("\\", "/")).name.strip()
    return candidate[:512] or "attachment"


def serialize_attachment(attachment: AgentTaskAttachment) -> dict[str, Any]:
    base = f"/api/v1/agent-tasks/attachments/{attachment.id}"
    return {
        "id": attachment.id,
        "name": redact_file_name(attachment.name),
        "kind": artifact_kind_for(attachment.name),
        "mime": attachment.mime,
        "size": attachment.size_bytes,
        "sha256": attachment.sha256,
        "thread_id": attachment.thread_id,
        "uploaded_task_id": attachment.uploaded_task_id,
        "created_at": _iso_utc(attachment.created_at),
        "download_url": f"{base}/download",
        "content_url": f"{base}/content",
    }


def store_attachment(
    db: Session,
    *,
    tenant_id: int,
    user_id: int,
    name: str,
    mime: str,
    data: bytes,
) -> AgentTaskAttachment:
    """把附件写入对象存储并登记元数据；文件本体不进入数据库。"""
    if not data:
        raise AttachmentLimitError("附件内容为空")
    if len(data) > MAX_ATTACHMENT_BYTES:
        raise AttachmentLimitError("单个附件不能超过 8MB")
    display_name = _attachment_display_name(name)
    safe_name = _safe_artifact_name(display_name)
    guessed_mime = mimetypes.guess_type(display_name)[0] or ""
    resolved_mime = (mime or "").strip()
    if not resolved_mime or resolved_mime == "application/octet-stream":
        resolved_mime = guessed_mime or resolved_mime
    key = (
        f"tenants/{tenant_id}/agent_task_attachments/{user_id}/"
        f"{datetime.now(timezone.utc).strftime('%Y/%m')}/"
        f"{uuid.uuid4().hex[:10]}_{safe_name}"
    )
    storage = get_storage()
    stored = storage.save_bytes(key, data, resolved_mime)
    attachment = AgentTaskAttachment(
        tenant_id=tenant_id,
        user_id=user_id,
        name=display_name,
        mime=resolved_mime[:128],
        size_bytes=int(stored.size),
        sha256=hashlib.sha256(data).hexdigest(),
        storage_key=stored.key,
        status=ATTACHMENT_STATUS_READY,
    )
    db.add(attachment)
    try:
        db.commit()
    except Exception:
        db.rollback()
        try:
            storage.delete(stored.key)
        except Exception:  # noqa: BLE001 - 清理失败不覆盖原始错误
            log.warning("清理失败的附件对象：%s", stored.key, exc_info=True)
        raise
    db.refresh(attachment)
    return attachment


def get_attachment(
    db: Session, attachment_id: int, *, tenant_id: int, user_id: int
) -> Optional[AgentTaskAttachment]:
    return db.scalar(
        select(AgentTaskAttachment).where(
            AgentTaskAttachment.id == attachment_id,
            AgentTaskAttachment.tenant_id == tenant_id,
            AgentTaskAttachment.user_id == user_id,
            AgentTaskAttachment.status == ATTACHMENT_STATUS_READY,
            AgentTaskAttachment.deleted_at.is_(None),
        )
    )


def list_task_attachments(db: Session, task_id: int) -> list[AgentTaskAttachment]:
    rows = db.scalars(
        select(AgentTaskAttachment)
        .join(
            AgentTaskAttachmentLink,
            AgentTaskAttachmentLink.attachment_id == AgentTaskAttachment.id,
        )
        .where(
            AgentTaskAttachmentLink.task_id == task_id,
            AgentTaskAttachment.status == ATTACHMENT_STATUS_READY,
            AgentTaskAttachment.deleted_at.is_(None),
        )
        .order_by(AgentTaskAttachmentLink.id.asc())
    ).all()
    return list(rows)


def list_thread_attachments(
    db: Session, *, tenant_id: int, user_id: int, thread_id: int
) -> list[AgentTaskAttachment]:
    rows = db.scalars(
        select(AgentTaskAttachment)
        .where(
            AgentTaskAttachment.tenant_id == tenant_id,
            AgentTaskAttachment.user_id == user_id,
            AgentTaskAttachment.thread_id == thread_id,
            AgentTaskAttachment.status == ATTACHMENT_STATUS_READY,
            AgentTaskAttachment.deleted_at.is_(None),
        )
        .order_by(AgentTaskAttachment.created_at.asc(), AgentTaskAttachment.id.asc())
    ).all()
    return list(rows)


def validate_attachments(
    db: Session,
    *,
    attachment_ids: list[int],
    tenant_id: int,
    user_id: int,
    thread_id: Optional[int],
) -> list[AgentTaskAttachment]:
    """在创建任务前校验附件归属、数量和线程范围。"""
    ordered: list[int] = []
    seen: set[int] = set()
    for raw_id in attachment_ids:
        try:
            attachment_id = int(raw_id)
        except (TypeError, ValueError):
            raise AttachmentNotFound("附件参数不正确") from None
        if attachment_id not in seen:
            seen.add(attachment_id)
            ordered.append(attachment_id)
    if not ordered:
        return []
    if len(ordered) > MAX_ATTACHMENTS_PER_TASK:
        raise AttachmentLimitError(
            f"每轮最多 {MAX_ATTACHMENTS_PER_TASK} 个附件"
        )
    rows = list(
        db.scalars(
            select(AgentTaskAttachment).where(
                AgentTaskAttachment.id.in_(ordered),
                AgentTaskAttachment.tenant_id == tenant_id,
                AgentTaskAttachment.user_id == user_id,
                AgentTaskAttachment.status == ATTACHMENT_STATUS_READY,
                AgentTaskAttachment.deleted_at.is_(None),
            )
        ).all()
    )
    by_id = {row.id: row for row in rows}
    missing = [attachment_id for attachment_id in ordered if attachment_id not in by_id]
    if missing:
        raise AttachmentNotFound("附件不存在或已删除")
    total = sum(int(by_id[attachment_id].size_bytes or 0) for attachment_id in ordered)
    if total > MAX_ATTACHMENTS_TOTAL_BYTES:
        raise AttachmentLimitError("附件总大小不能超过 20MB")
    for attachment_id in ordered:
        row = by_id[attachment_id]
        if row.thread_id is not None and row.thread_id != thread_id:
            raise AttachmentLimitError("附件属于其他任务线程，不能跨线程使用")
    return [by_id[attachment_id] for attachment_id in ordered]


def link_attachments(
    db: Session, *, task: AgentTask, rows: list[AgentTaskAttachment]
) -> None:
    """任务创建后把附件挂到本轮，并补齐线程/首次任务归属。"""
    if not rows:
        return
    ordered_ids = [row.id for row in rows]
    linked = set(
        db.scalars(
            select(AgentTaskAttachmentLink.attachment_id).where(
                AgentTaskAttachmentLink.task_id == task.id,
                AgentTaskAttachmentLink.attachment_id.in_(ordered_ids),
            )
        ).all()
    )
    for row in rows:
        if row.thread_id is None:
            row.thread_id = task.thread_id
        if row.uploaded_task_id is None:
            row.uploaded_task_id = task.id
        if row.id not in linked:
            db.add(
                AgentTaskAttachmentLink(
                    task_id=task.id,
                    attachment_id=row.id,
                )
            )
    db.commit()


def bind_attachments(
    db: Session,
    *,
    task: AgentTask,
    attachment_ids: list[int],
    tenant_id: int,
    user_id: int,
) -> list[AgentTaskAttachment]:
    """校验并把附件绑定到本轮任务/线程；同一附件可被多轮复用。"""
    rows = validate_attachments(
        db,
        attachment_ids=attachment_ids,
        tenant_id=tenant_id,
        user_id=user_id,
        thread_id=task.thread_id,
    )
    link_attachments(db, task=task, rows=rows)
    return rows


def attachment_payloads(rows: list[AgentTaskAttachment]) -> list[dict[str, Any]]:
    """按引擎现有协议把附件转成 Base64；MinIO 是唯一长期来源。"""
    storage = get_storage()
    payloads: list[dict[str, Any]] = []
    for row in rows:
        handle = storage.open(row.storage_key)
        try:
            data = handle.read(MAX_ATTACHMENT_BYTES + 1)
        finally:
            try:
                handle.close()
            except Exception:  # noqa: BLE001
                pass
        if len(data) > MAX_ATTACHMENT_BYTES:
            raise AttachmentLimitError(f"附件文件异常：{row.name}")
        payloads.append(
            {
                "name": row.name,
                "content_base64": base64.b64encode(data).decode("ascii"),
                "size": len(data),
                "attachment_id": row.id,
            }
        )
    return payloads


def clear_artifacts(db: Session, task_id: int) -> list[str]:
    rows = list_artifacts(db, task_id)
    keys = [row.storage_key for row in rows]
    db.query(AgentTaskArtifact).filter(
        AgentTaskArtifact.task_id == task_id
    ).delete(synchronize_session=False)
    db.commit()
    return keys


def _append_runtime_notes(output: str, assumptions: list[str], warnings: list[str]) -> str:
    """把系统已知的假设/限制补到最终回答末尾，保持正文可读。"""
    notes: list[str] = []
    for item in assumptions:
        if item and item not in notes:
            notes.append(f"- 假设：{item}")
    for item in warnings:
        if item and item not in notes:
            notes.append(f"- 限制：{item}")
    if not notes:
        return output
    body = output.rstrip()
    block = "\n\n## 假设与限制\n" + "\n".join(notes)
    return (body + block) if body else block.lstrip()


def _is_temporary_workspace_file(source_path: str, name: str) -> bool:
    """临时/隐藏/测试文件不进入任务产物。"""
    candidate = (name or Path(source_path).name).strip()
    if not candidate:
        return True
    if candidate.startswith(("_", "~$", ".")):
        return True
    return candidate.lower().endswith((".tmp", ".temp", ".log", ".bak"))


async def collect_artifacts(
    task_id: int,
    tenant_id: int,
    target: AgentEngineTarget,
    run_id: str,
) -> list[dict[str, Any]]:
    """任务结束后从引擎工作区收集文件，写入对象存储并登记产物。"""
    collected: list[dict[str, Any]] = []
    try:
        async with make_client(target, timeout=60.0) as client:
            listing = await client.get(f"/v1/runs/{run_id}/workspace/files")
            if listing.status_code != 200:
                return collected
            files = listing.json().get("files") or []
            for item in files:
                if not isinstance(item, dict):
                    continue
                source_path = str(item.get("path") or "")
                name = str(item.get("name") or Path(source_path).name)
                # 用户附件是输入，不是任务产物；归档由附件表负责。
                if source_path.startswith("attachments/"):
                    continue
                kind = artifact_kind_for(name)
                if kind == "other" or not source_path:
                    continue
                if _is_temporary_workspace_file(source_path, name):
                    continue
                size = int(item.get("size") or 0)
                if size <= 0 or size > MAX_ARTIFACT_BYTES:
                    continue
                with SessionLocal() as db:
                    exists = db.scalar(
                        select(AgentTaskArtifact.id).where(
                            AgentTaskArtifact.task_id == task_id,
                            AgentTaskArtifact.source_path == source_path,
                        )
                    )
                    if exists is not None:
                        continue
                response = await client.get(
                    f"/v1/runs/{run_id}/workspace/file",
                    params={"path": source_path},
                )
                if response.status_code != 200:
                    continue
                data = response.content
                if len(data) > MAX_ARTIFACT_BYTES:
                    continue
                mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
                safe_name = _safe_artifact_name(name)
                key = (
                    f"tenants/{tenant_id}/agent_tasks/{task_id}/artifacts/"
                    f"{uuid.uuid4().hex[:10]}_{safe_name}"
                )
                stored = get_storage().save_bytes(key, data, mime)
                with SessionLocal() as db:
                    duplicate = db.scalar(
                        select(AgentTaskArtifact.id).where(
                            AgentTaskArtifact.task_id == task_id,
                            AgentTaskArtifact.source_path == source_path,
                        )
                    )
                    if duplicate is not None:
                        continue
                    artifact = AgentTaskArtifact(
                        task_id=task_id,
                        tenant_id=tenant_id,
                        name=safe_name,
                        kind=kind,
                        mime=mime,
                        size_bytes=stored.size,
                        storage_key=stored.key,
                        source_path=source_path,
                    )
                    db.add(artifact)
                    db.commit()
                    db.refresh(artifact)
                    collected.append(serialize_artifact(artifact))
        if collected:
            with SessionLocal() as db:
                append_event(
                    db,
                    task_id=task_id,
                    tenant_id=tenant_id,
                    run_id=run_id,
                    engine_seq=0,
                    event_type="artifacts",
                    payload={"items": collected},
                )
    except Exception:  # noqa: BLE001 - 产物失败不能影响任务终态
        log.warning(
            "任务产物收集失败：task_id=%s run_id=%s", task_id, run_id, exc_info=True
        )
    return collected


def start_watcher(
    task_id: int, target: AgentEngineTarget, run_id: str, after: int = 0
) -> None:
    task = _watchers.get(task_id)
    if task is not None and not task.done():
        return
    watcher = asyncio.create_task(_watch_run(task_id, target, run_id, after))
    _watchers[task_id] = watcher

    def _cleanup(_: asyncio.Task) -> None:
        if _watchers.get(task_id) is watcher:
            _watchers.pop(task_id, None)

    watcher.add_done_callback(_cleanup)


async def _renew_watcher_lease_loop(
    task_id: int,
    owner: str,
    lease_lost: asyncio.Event,
    consumer: Optional[asyncio.Task],
) -> None:
    while True:
        await asyncio.sleep(_WATCHER_RENEW_SECONDS)
        try:
            with SessionLocal() as db:
                renewed = renew_watcher_lease(db, task_id, owner=owner)
        except Exception:  # noqa: BLE001 - 单次续期失败继续重试，租约到期前还有机会
            log.warning("任务 watcher 续租失败：task_id=%s", task_id, exc_info=True)
            continue
        if renewed:
            continue
        lease_lost.set()
        log.info("任务 watcher 租约已丢失，停止本进程消费：task_id=%s", task_id)
        if consumer is not None and not consumer.done():
            consumer.cancel()
        return


async def _watch_run(
    task_id: int,
    target: AgentEngineTarget,
    run_id: str,
    after: int = 0,
) -> None:
    """独立消费引擎事件并落库；与前端 SSE 客户端解耦，断开页面不会中断收尾。

    多 worker 下先抢数据库租约，只有持有者消费引擎事件；进程崩溃后租约过期，
    其他 worker 的对账可以接管。
    """
    owner = _WATCHER_ID
    with SessionLocal() as db:
        acquired = acquire_watcher_lease(db, task_id, owner=owner)
    if not acquired:
        log.info("任务已由其他进程消费，跳过 watcher：task_id=%s", task_id)
        return

    lease_lost = asyncio.Event()
    consumer = asyncio.current_task()
    renewer = asyncio.create_task(
        _renew_watcher_lease_loop(task_id, owner, lease_lost, consumer)
    )
    try:
        await _consume_run_events(
            task_id, target, run_id, after=after, lease_lost=lease_lost
        )
    finally:
        renewer.cancel()
        with suppress(asyncio.CancelledError):
            await renewer
        with SessionLocal() as db:
            release_watcher_lease(db, task_id, owner=owner)


async def _consume_run_events(
    task_id: int,
    target: AgentEngineTarget,
    run_id: str,
    after: int = 0,
    *,
    lease_lost: asyncio.Event,
) -> None:
    """持有租约期间的事件消费主体。"""
    plan: list[dict[str, Any]] = []
    tools: list[dict[str, Any]] = []
    tool_by_id: dict[str, dict[str, Any]] = {}
    ignored_calls: set[str] = set()
    last_tool_id: Optional[str] = None
    usage: dict[str, Any] = {}
    text_parts: list[str] = []
    message_parts: list[str] = []
    assistant_messages: list[str] = []
    warnings: list[str] = []
    assumptions: list[str] = []
    terminal = False
    seq = after
    delta_parts: list[str] = []
    last_flush = time.monotonic()
    in_tool_batch = False
    narration_before_next_tool = False
    #: 最后一条 assistant 消息先不落时间线；tool.call/下一条消息/run.completed 时再定界。
    pending_assistant_text = ""
    pending_assistant_seq = 0
    team_state: dict[str, Any] = {"enabled": False, "members": [], "tasks": []}

    with SessionLocal() as db:
        task_row = db.get(AgentTask, task_id)
        tenant_id = task_row.tenant_id if task_row is not None else 0
        user_id = task_row.user_id if task_row is not None else 0
        shared = task_row is not None and task_row.collab_thread_id is not None
        if task_row is not None:
            # 恢复 watcher（重启/幂等重放）时不能把已有计划和工具清空
            plan = _loads(task_row.plan_json, [])
            tools = _loads(task_row.tools_json, [])
            usage = _loads(task_row.usage_json, {})
            tool_by_id = {
                str(item.get("id")): item
                for item in tools
                if isinstance(item, dict) and item.get("id")
            }
            if tool_by_id:
                last_tool_id = next(reversed(tool_by_id))
            config = _loads(task_row.team_json, {})
            previous_state = _loads(task_row.team_state_json, {})
            if isinstance(config, dict) and config.get("enabled"):
                previous_members = {
                    str(item.get("id") or item.get("name") or ""): item
                    for item in (previous_state.get("members") or [])
                    if isinstance(item, dict)
                }
                members = []
                for item in config.get("members") or []:
                    if not isinstance(item, dict):
                        continue
                    agent_id = str(item.get("id") or "").strip()
                    if not agent_id:
                        continue
                    previous = previous_members.get(agent_id) or {}
                    members.append({
                        "id": agent_id,
                        "name": str(item.get("name") or agent_id),
                        "description": str(item.get("description") or ""),
                        "status": str(previous.get("status") or "idle"),
                        "session_id": str(previous.get("session_id") or ""),
                        "write_scopes": [
                            str(scope)
                            for scope in (item.get("write_scopes") or [])
                            if scope
                        ],
                        "tools": [
                            str(tool)
                            for tool in (item.get("tools") or [])
                            if tool
                        ],
                    })
                team_state = {
                    "enabled": True,
                    "members": members,
                    "tasks": [
                        task for task in (previous_state.get("tasks") or [])
                        if isinstance(task, dict)
                    ],
                }
        if after > 0:
            # 续传时把已落库的流式文本接上，避免失败/停止时只剩后半段
            with SessionLocal() as event_db:
                rows = event_db.scalars(
                    select(AgentTaskEvent)
                    .where(
                        AgentTaskEvent.task_id == task_id,
                        AgentTaskEvent.run_id == run_id,
                        AgentTaskEvent.type == "message.delta",
                        AgentTaskEvent.engine_seq <= after,
                    )
                    .order_by(AgentTaskEvent.id.asc())
                ).all()
                for event in rows:
                    piece = _loads(event.payload_json, {}).get("text")
                    if isinstance(piece, str):
                        text_parts.append(piece)

    def tool_id_for(call_id: str, seq: int) -> str:
        return call_id or f"tool-{seq}"

    def persist_event(
        event_type: str, payload: dict[str, Any], seq: int
    ) -> None:
        with SessionLocal() as db:
            append_event(
                db,
                task_id=task_id,
                tenant_id=tenant_id,
                run_id=run_id,
                engine_seq=seq,
                event_type=event_type,
                payload=payload,
            )

    def current_step_id() -> Optional[str]:
        return next(
            (
                str(step.get("id"))
                for step in plan
                if step.get("status") == "running"
            ),
            None,
        )

    def commit_narration(
        text: str, seq: int, *, source: str = "model"
    ) -> str:
        nonlocal message_parts, narration_before_next_tool
        normalized = _redact_internal_paths(text or "").strip()
        if not normalized:
            return ""
        message_parts.clear()
        narration_before_next_tool = True
        persist_event(
            "narration",
            {
                "text": normalized,
                "source": source,
                "plan_step_id": current_step_id(),
            },
            seq,
        )
        return normalized

    def flush_pending_narration(seq: int) -> None:
        """把已经确定是过程的消息提交成旁白。"""
        nonlocal pending_assistant_text, pending_assistant_seq
        text = pending_assistant_text.strip()
        if not text:
            pending_assistant_text = ""
            pending_assistant_seq = 0
            return
        commit_narration(text, pending_assistant_seq or seq, source="model")
        pending_assistant_text = ""
        pending_assistant_seq = 0

    def settle_pending_final(seq: int, output: str) -> None:
        """收尾时一次性确定最终回答；混合消息只在这里切一次。"""
        nonlocal pending_assistant_text, pending_assistant_seq
        text = pending_assistant_text.strip()
        if not text:
            pending_assistant_text = ""
            pending_assistant_seq = 0
            return
        process_text = _timeline_process_text(text, output).strip()
        if process_text:
            commit_narration(process_text, pending_assistant_seq or seq, source="model")
        persist_event(
            "assistant.message",
            {
                "text": text,
                "is_final": True,
                "process_text": process_text,
                "index": len(assistant_messages) - 1,
                "plan_step_id": current_step_id(),
            },
            pending_assistant_seq or seq,
        )
        pending_assistant_text = ""
        pending_assistant_seq = 0

    def save_team(seq: int, event_type: str, payload: dict[str, Any]) -> None:
        nonlocal team_state
        with SessionLocal() as db:
            save_team_state(db, task_id, team_state)
        persist_event(event_type, payload, seq)

    def upsert_team_member(
        payload: dict[str, Any], status: str, seq: int, *, create_unknown: bool = True
    ) -> None:
        nonlocal team_state
        if not team_state.get("enabled"):
            return
        child_id = str(payload.get("id") or payload.get("childSessionId") or "")
        name = str(payload.get("name") or "").strip()
        label = str(payload.get("label") or "").strip()
        members = team_state.setdefault("members", [])
        target = next(
            (
                item for item in members
                if (child_id and item.get("session_id") == child_id)
                or (name and item.get("id") == name)
                or (name and item.get("name") == name)
            ),
            None,
        )
        if target is None:
            # catalog 的首个事件只有子会话 ID，还没有 preset 名；
            # 此时建成员会产生和 preset 成员重复的"影子成员"。
            if not create_unknown or not name or name == child_id:
                return
            target = {
                "id": name,
                "name": name,
                "description": label,
                "status": status,
                "session_id": child_id,
            }
            members.append(target)
        else:
            # name 是 preset id 时不要覆盖成员显示名；只更新会话、状态和交付标签。
            if name and name != target.get("id"):
                target["name"] = name
            if label:
                target["description"] = label
            if child_id:
                target["session_id"] = child_id
            target["status"] = status
        save_team(seq, "team.member", dict(target))

    def upsert_team_task(payload: dict[str, Any], seq: int) -> None:
        nonlocal team_state
        if not team_state.get("enabled"):
            return
        task = payload.get("task") if isinstance(payload.get("task"), dict) else payload
        task_id_value = str(task.get("id") or "")
        if not task_id_value:
            return
        tasks = team_state.setdefault("tasks", [])
        for index, item in enumerate(tasks):
            if str(item.get("id") or "") == task_id_value:
                tasks[index] = task
                break
        else:
            tasks.append(task)
        save_team(seq, "team.task", task)

    def apply_member_activity(payload: dict[str, Any], seq: int) -> None:
        nonlocal team_state
        if not team_state.get("enabled"):
            return
        session_id = str(payload.get("session_id") or payload.get("id") or "")
        members = team_state.setdefault("members", [])
        target = next(
            (
                item for item in members
                if session_id
                and (
                    item.get("session_id") == session_id
                    or item.get("id") == session_id
                )
            ),
            None,
        )
        if target is None:
            return
        kind = str(payload.get("kind") or "")
        if kind == "usage":
            target["prompt_tokens"] = int(payload.get("prompt_tokens") or 0)
            target["completion_tokens"] = int(payload.get("completion_tokens") or 0)
            target["total_tokens"] = (
                target["prompt_tokens"] + target["completion_tokens"]
            )
        else:
            tool = str(payload.get("tool") or "")
            is_error = bool(payload.get("is_error"))
            if tool:
                target["last_tool"] = tool
            if kind == "tool_end":
                target["tool_calls"] = int(target.get("tool_calls") or 0) + 1
            if is_error:
                target["last_error"] = str(payload.get("preview") or "")[:200]
            activity = target.setdefault("activity", [])
            activity.append({
                "kind": kind,
                "tool": tool,
                "is_error": is_error,
                "preview": str(payload.get("preview") or "")[:200],
            })
            del activity[:-12]
        save_team(seq, "team.member.activity", dict(target))
        if payload.get("is_error"):
            with SessionLocal() as audit_db:
                agent_task_audit_service.record_audit(
                    audit_db,
                    tenant_id=tenant_id,
                    user_id=user_id,
                    task_id=task_id,
                    run_id=run_id,
                    event_type="team.member.error",
                    tool_name=str(payload.get("tool") or ""),
                    action="error",
                    result_status="error",
                    detail={"preview": str(payload.get("preview") or "")[:300]},
                    dedupe_key=(
                        f"team-member-error:{run_id}:"
                        f"{payload.get('call_id') or seq}"
                    ),
                )

    def flush_delta(seq: int, force: bool = False) -> None:
        nonlocal last_flush
        if not delta_parts:
            return
        text = "".join(delta_parts)
        now = time.monotonic()
        if not force and len(text) < 1200 and now - last_flush < 0.5:
            return
        delta_parts.clear()
        last_flush = now
        persist_event("message.delta", {"text": text}, seq)

    async def close_with_event(
        status: str,
        *,
        output: Optional[str],
        error: Optional[str],
    ) -> None:
        # 租约丢失说明其他进程已接管；本进程不能再写终态，避免覆盖对方结果
        if lease_lost.is_set():
            return
        # 产物在 done 之前收集，前端能看到 artifacts 后再结束时间线
        with SessionLocal() as db:
            clear_pending_input(db, task_id)
        await collect_artifacts(task_id, tenant_id, target, run_id)
        if lease_lost.is_set():
            return
        # 运行结束后不会再收到成员生命周期事件，收尾时统一落为非活跃，
        # 避免任务已完成而成员面板还显示"执行中"。
        if team_state.get("enabled"):
            changed = False
            for member in team_state.get("members", []):
                if isinstance(member, dict) and member.get("status") == "active":
                    member["status"] = "inactive"
                    changed = True
            if changed:
                with SessionLocal() as db:
                    save_team_state(db, task_id, team_state)
        output = _append_runtime_notes(
            _redact_internal_paths(output or ""), assumptions, warnings
        )
        error = _public_error(error) if error else error
        payload: dict[str, Any] = {"status": status, "output": output or ""}
        if error:
            payload["error"] = error
        if usage:
            payload["usage"] = usage
        persist_event("done", payload, 0)
        final_tools = tools
        if status in (TASK_STATUS_STOPPED, TASK_STATUS_FAILED, TASK_STATUS_COMPLETED):
            with SessionLocal() as db:
                final_tools = mark_running_tools_terminal(db, task_id, status)
        try:
            with SessionLocal() as db:
                finalize(
                    db,
                    task_id,
                    status=status,
                    result=output,
                    error=error,
                    plan=plan,
                    tools=final_tools,
                    usage=usage,
                )
        except Exception as exc:
            # 时间线/工具快照再异常也不能让任务永久停在 running。
            log.exception("任务收尾失败，使用最小时间线重试: task=%s", task_id)
            with SessionLocal() as db:
                finalize(
                    db,
                    task_id,
                    status=TASK_STATUS_FAILED,
                    result=output,
                    error=_public_error(f"任务收尾失败：{exc}"),
                    plan=plan,
                    tools=[],
                    usage=usage,
                )
        if team_state.get("enabled"):
            with SessionLocal() as audit_db:
                agent_task_audit_service.record_audit(
                    audit_db,
                    tenant_id=tenant_id,
                    user_id=user_id,
                    task_id=task_id,
                    run_id=run_id,
                    event_type="team.finished",
                    action=status,
                    result_status=status,
                    detail={
                        "members": [
                            {
                                "id": member.get("id"),
                                "status": member.get("status"),
                            }
                            for member in team_state.get("members", [])
                            if isinstance(member, dict)
                        ],
                        "tasks": [
                            {
                                "id": item.get("id"),
                                "status": item.get("status"),
                                "owner": item.get("owner"),
                            }
                            for item in team_state.get("tasks", [])
                            if isinstance(item, dict)
                        ],
                    },
                    dedupe_key=f"team-finish:{run_id}",
                )

    try:
        async with make_client(target, timeout=30.0) as client:
            async for seq, event_type, payload in iter_engine_events(
                client, run_id, after=after
            ):
                if lease_lost.is_set():
                    log.info(
                        "任务 watcher 租约已丢失，停止消费：task_id=%s", task_id
                    )
                    return
                data = event_data(payload)
                if event_type == "__ping__":
                    continue
                lifecycle_phase = {
                    "run.queued": "queued",
                    "run.preparing": "preparing",
                    "runtime.initializing": "runtime_initializing",
                    "runtime.ready": "runtime_ready",
                }.get(event_type)
                if lifecycle_phase:
                    persist_event(
                        "lifecycle", {"phase": lifecycle_phase}, seq
                    )
                if event_type == "run.started":
                    with SessionLocal() as db:
                        mark_running(
                            db,
                            task_id,
                            run_id=run_id,
                            session_id=str(data.get("session_id") or "") or None,
                        )
                    in_tool_batch = False
                    narration_before_next_tool = False
                    persist_event("lifecycle", {"phase": "run_started"}, seq)
                    persist_event(
                        "status",
                        {"phase": "running", "message": "智能体开始执行"},
                        seq,
                    )
                elif event_type in ("plan.updated", "plan.completed"):
                    steps = data.get("steps")
                    if isinstance(steps, list):
                        flush_delta(seq, force=True)
                        plan = steps
                        with SessionLocal() as db:
                            save_timeline(db, task_id, plan=plan)
                        persist_event("plan", {"steps": plan}, seq)
                elif event_type == "security.denied":
                    flush_delta(seq, force=True)
                    detail = {
                        "category": str(data.get("category") or ""),
                        "risk": str(data.get("risk") or ""),
                        "reason": str(data.get("reason") or ""),
                    }
                    persist_event("security.denied", {
                        "tool": str(data.get("tool") or ""),
                        **detail,
                    }, seq)
                    with SessionLocal() as audit_db:
                        agent_task_audit_service.record_audit(
                            audit_db,
                            tenant_id=tenant_id,
                            user_id=user_id,
                            task_id=task_id,
                            run_id=run_id,
                            event_type="security.denied",
                            tool_name=str(data.get("tool") or ""),
                            action="deny",
                            result_status="denied",
                            detail=detail,
                            dedupe_key=f"security-denied:{run_id}:{seq}",
                        )
                elif event_type == "tool.call":
                    call_id = str(data.get("call_id") or "")
                    name = str(data.get("name") or "")
                    if name.startswith("plan_"):
                        if call_id:
                            ignored_calls.add(call_id)
                        continue
                    flush_delta(seq, force=True)
                    # 上一条 assistant 消息后面又调工具，说明它是过程旁白。
                    flush_pending_narration(seq)
                    action = _tool_action(name, data.get("args") or {})
                    if not in_tool_batch:
                        model_narration = "".join(message_parts).strip()
                        if model_narration:
                            commit_narration(model_narration, seq)
                        elif not narration_before_next_tool:
                            fallback = _fallback_narration(action)
                            if fallback:
                                commit_narration(fallback, seq, source="system")
                        narration_before_next_tool = False
                        in_tool_batch = True
                    tool_id = tool_id_for(call_id, seq)
                    last_tool_id = tool_id
                    item = {
                        "id": tool_id,
                        "name": name,
                        "action": action,
                        "status": "running",
                        "args": data.get("args") or {},
                        "summary": "",
                        "duration_ms": 0,
                        "plan_step_id": data.get("plan_step_id"),
                    }
                    tools.append(item)
                    tool_by_id[tool_id] = item
                    with SessionLocal() as db:
                        save_timeline(db, task_id, tools=tools)
                    persist_event(
                        "tool.start",
                        {
                            "id": tool_id,
                            "name": name,
                            "action": item["action"],
                            "args": data.get("args") or {},
                            "plan_step_id": data.get("plan_step_id"),
                        },
                        seq,
                    )
                    with SessionLocal() as audit_db:
                        agent_task_audit_service.record_audit(
                            audit_db,
                            tenant_id=tenant_id,
                            user_id=user_id,
                            task_id=task_id,
                            run_id=run_id,
                            event_type="tool.call",
                            tool_name=name,
                            action="call",
                            args=data.get("args") or {},
                            dedupe_key=f"tool-call:{run_id}:{seq}",
                        )
                elif event_type == "tool.result":
                    call_id = str(data.get("call_id") or "")
                    if call_id and call_id in ignored_calls:
                        ignored_calls.discard(call_id)
                        continue
                    flush_delta(seq, force=True)
                    tool_id = tool_id_for(call_id, seq) if call_id else (last_tool_id or "")
                    item = tool_by_id.get(tool_id)
                    summary = _redact_internal_paths(
                        str(data.get("result_preview") or "")
                    )
                    failed = bool(data.get("is_error")) or (
                        '"ok": false' in summary or '"ok":false' in summary
                    )
                    if item is not None:
                        item["status"] = "error" if failed else "ok"
                        item["summary"] = summary[:300]
                        item["duration_ms"] = int(data.get("duration_ms") or 0)
                        with SessionLocal() as db:
                            save_timeline(db, task_id, tools=tools)
                        persist_event(
                            "tool.end",
                            {
                                "id": tool_id,
                                "status": item["status"],
                                "summary": item["summary"],
                                "duration_ms": item["duration_ms"],
                                "plan_step_id": data.get("plan_step_id"),
                            },
                            seq,
                        )
                    with SessionLocal() as audit_db:
                        agent_task_audit_service.record_audit(
                            audit_db,
                            tenant_id=tenant_id,
                            user_id=user_id,
                            task_id=task_id,
                            run_id=run_id,
                            event_type="tool.result",
                            tool_name=str((item or {}).get("name") or ""),
                            action="result",
                            result_status=(
                                str((item or {}).get("status") or "")
                                or ("error" if failed else "ok")
                            ),
                            detail={
                                "duration_ms": int(data.get("duration_ms") or 0),
                                "summary": str(data.get("result_preview") or "")[:300],
                            },
                            dedupe_key=f"tool-result:{run_id}:{seq}",
                        )
                elif event_type == "message.delta":
                    text = _redact_internal_paths(str(data.get("text") or ""))
                    if text:
                        text_parts.append(text)
                        message_parts.append(text)
                        delta_parts.append(text)
                        flush_delta(seq)
                elif event_type == "message.completed":
                    flush_delta(seq, force=True)
                    streamed_text = "".join(message_parts)
                    completed_text = _redact_internal_paths(
                        str(data.get("text") or "")
                    )
                    # completed 事件的 text 是本轮完整文本；流式增量可能被上游截断，
                    # 两者取更完整的一份，避免最终助理消息只剩前半段。
                    message_text = (
                        completed_text
                        if len(completed_text) >= len(streamed_text)
                        else streamed_text
                    ).strip()
                    message_parts.clear()
                    if message_text:
                        assistant_messages.append(message_text)
                        # 上一条消息已是过程；当前消息先待定，等 tool.call/下一条消息/
                        # run.completed 再决定旁白还是最终回答。
                        flush_pending_narration(seq)
                        pending_assistant_text = message_text
                        pending_assistant_seq = seq
                        in_tool_batch = False
                        narration_before_next_tool = True
                elif event_type == "usage.updated":
                    usage = data
                    with SessionLocal() as db:
                        save_timeline(db, task_id, usage=usage)
                    persist_event("usage", usage, seq)
                elif event_type == "memory.recalled":
                    persist_event(
                        "memory",
                        {
                            "count": int(data.get("count") or 0),
                            "memories": data.get("memories") or [],
                        },
                        seq,
                    )
                elif event_type == "team.mode":
                    enabled = bool(data.get("enabled"))
                    team_state["enabled"] = enabled
                    with SessionLocal() as db:
                        save_team_state(db, task_id, team_state)
                    persist_event("team.mode", {"enabled": enabled}, seq)
                elif event_type == "team.member":
                    upsert_team_member(data, str(data.get("status") or "active"), seq)
                elif event_type == "team.member.activity":
                    apply_member_activity(data, seq)
                elif event_type == "team.task":
                    upsert_team_task(data, seq)
                elif event_type in ("subagent.started", "subagent.finished"):
                    upsert_team_member(
                        data,
                        "active" if event_type == "subagent.started" else "inactive",
                        seq,
                        create_unknown=False,
                    )
                    if not team_state.get("enabled"):
                        persist_event(
                            event_type,
                            {
                                "name": str(
                                    data.get("name")
                                    or data.get("label")
                                    or data.get("description")
                                    or "子代理"
                                ),
                            },
                            seq,
                        )
                elif event_type == "input.requested":
                    flush_delta(seq, force=True)
                    with SessionLocal() as db:
                        set_pending_input(db, task_id, data)
                    persist_event("input.requested", data, seq)
                    with SessionLocal() as audit_db:
                        agent_task_audit_service.record_audit(
                            audit_db,
                            tenant_id=tenant_id,
                            user_id=user_id,
                            task_id=task_id,
                            run_id=run_id,
                            event_type="input.requested",
                            action=str(data.get("kind") or ""),
                            detail={
                                "kind": data.get("kind"),
                                "action": data.get("action"),
                                "question": data.get("question"),
                            },
                            dedupe_key=f"input-requested:{run_id}:{seq}",
                        )
                elif event_type == "input.answered":
                    flush_delta(seq, force=True)
                    if str(data.get("status") or "") == "timeout":
                        notice = _input_timeout_notice(data)
                        if str(data.get("kind") or "") == "ask":
                            assumptions.append(
                                notice.removeprefix("系统提示：")
                                or "用户未在时限内回答，智能体按默认策略继续"
                            )
                        else:
                            warnings.append(
                                notice.removeprefix("系统提示：")
                                or "用户未在时限内确认，相关操作按拒绝处理"
                            )
                    with SessionLocal() as db:
                        clear_pending_input(db, task_id)
                    persist_event("input.answered", data, seq)
                    with SessionLocal() as audit_db:
                        agent_task_audit_service.record_audit(
                            audit_db,
                            tenant_id=tenant_id,
                            user_id=user_id,
                            task_id=task_id,
                            run_id=run_id,
                            event_type="input.answered",
                            action=str(data.get("kind") or ""),
                            result_status="answered",
                            detail={"kind": data.get("kind")},
                            dedupe_key=f"input-answered:{run_id}:{seq}",
                        )
                elif event_type == "run.completed":
                    flush_delta(seq, force=True)
                    output = _redact_internal_paths(
                        str(data.get("output") or payload.get("output") or "")
                    )
                    if not output and assistant_messages:
                        output = assistant_messages[-1]
                    if not output:
                        output = _redact_internal_paths("".join(text_parts))
                    settle_pending_final(seq, output)
                    await close_with_event(
                        TASK_STATUS_COMPLETED, output=output, error=None
                    )
                    terminal = True
                    break
                elif event_type == "run.failed":
                    flush_delta(seq, force=True)
                    flush_pending_narration(seq)
                    code = data.get("reason") or payload.get("reason")
                    reason = _public_error(
                        "引擎重启，运行中断" if shared and code == "engine_restart"
                        else code or "智能体运行失败"
                    )
                    persist_event("error", {"message": reason}, seq)
                    await close_with_event(
                        TASK_STATUS_FAILED,
                        output="".join(text_parts) or None,
                        error=reason,
                    )
                    terminal = True
                    break
                elif event_type == "run.cancelled":
                    flush_delta(seq, force=True)
                    flush_pending_narration(seq)
                    await close_with_event(
                        TASK_STATUS_STOPPED,
                        output="".join(text_parts) or None,
                        error=None,
                    )
                    terminal = True
                    break
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001
        log.exception("任务事件消费失败：task_id=%s run_id=%s", task_id, run_id)
        if not shared and not terminal and not lease_lost.is_set():
            with SessionLocal() as db:
                task = db.get(AgentTask, task_id)
                if task is not None and task.status in (
                    TASK_STATUS_QUEUED,
                    TASK_STATUS_RUNNING,
                ):
                    await close_with_event(
                        TASK_STATUS_FAILED,
                        output="".join(text_parts) or None,
                        error=f"{type(exc).__name__}: {exc}",
                    )
    finally:
        if not terminal and not lease_lost.is_set() and not _shutting_down:
            # 事件流自然结束但没有终态事件：用 run 状态兜底，避免任务永久停在 running。
            try:
                async with make_client(target, timeout=10.0) as client:
                    response = await client.get(f"/v1/runs/{run_id}")
                    if shared and response.status_code == 404:
                        await close_with_event(TASK_STATUS_FAILED, output=None, error="引擎运行记录已不存在")
                    elif response.status_code == 200:
                        row = response.json()
                        status = str(row.get("status") or "")
                        if status in ("completed", "failed", "cancelled"):
                            mapping = {
                                "completed": TASK_STATUS_COMPLETED,
                                "failed": TASK_STATUS_FAILED,
                                "cancelled": TASK_STATUS_STOPPED,
                            }
                            output = str(row.get("output") or "") or (
                                "".join(text_parts) or None
                            )
                            if mapping[status] == TASK_STATUS_COMPLETED and output:
                                settle_pending_final(seq, output)
                            else:
                                flush_pending_narration(seq)
                            await close_with_event(
                                mapping[status],
                                output=output,
                                error=str(row.get("error") or "") or None,
                            )
            except Exception:  # noqa: BLE001
                log.warning(
                    "任务终态兜底查询失败：task_id=%s run_id=%s",
                    task_id,
                    run_id,
                    exc_info=True,
                )


def _watcher_target(db: Session, task_id: int, tenant_id: int) -> AgentEngineTarget | None:
    task = db.get(AgentTask, task_id)
    if task is not None and task.collab_thread_id is not None:
        from app.services.collab_service import resolve_run_target

        return resolve_run_target(db, task)
    return agent_engine_registry.resolve_task_target(db, tenant_id)


async def reconcile_running_tasks() -> None:
    """启动后对账：把引擎已经结束但 DB 还停在 running 的任务收尾。

    仍在运行的重新挂 watcher；引擎已不可用的保留原状态，等下一轮人工/重启处理。
    多进程部署时先抢该任务的消费租约：租约仍被存活进程持有时直接跳过，
    避免多个 worker 同时消费同一引擎事件流。
    """
    await asyncio.sleep(3)
    with SessionLocal() as db:
        tasks = list(
            db.scalars(
                select(AgentTask).where(
                    AgentTask.status.in_((TASK_STATUS_QUEUED, TASK_STATUS_RUNNING))
                )
            ).all()
        )
        items = [
            (task.id, task.tenant_id, task.engine_run_id, task.status)
            for task in tasks
            if task.engine_run_id
        ]
    for task_id, tenant_id, run_id, current_status in items:
        keep_lease = False
        try:
            with SessionLocal() as db:
                if not acquire_watcher_lease(db, task_id):
                    continue
            with SessionLocal() as db:
                target = _watcher_target(db, task_id, tenant_id)
                after = last_engine_seq(db, task_id, run_id)
            if target is None:
                continue
            async with make_client(target, timeout=10.0) as client:
                response = await client.get(f"/v1/runs/{run_id}")
            if response.status_code == 404:
                with SessionLocal() as db:
                    finalize(
                        db,
                        task_id,
                        status=TASK_STATUS_FAILED,
                        error="引擎运行已不存在，任务未能恢复",
                    )
                    task = db.get(AgentTask, task_id)
                    if task is not None:
                        append_event(
                            db,
                            task_id=task_id,
                            tenant_id=tenant_id,
                            run_id=run_id,
                            engine_seq=0,
                            event_type="done",
                            payload={
                                "status": TASK_STATUS_FAILED,
                                "error": "引擎运行已不存在，任务未能恢复",
                            },
                        )
                continue
            if response.status_code != 200:
                continue
            row = response.json()
            status = str(row.get("status") or "")
            if status in ("completed", "failed", "cancelled"):
                mapping = {
                    "completed": TASK_STATUS_COMPLETED,
                    "failed": TASK_STATUS_FAILED,
                    "cancelled": TASK_STATUS_STOPPED,
                }
                with SessionLocal() as db:
                    finalize(
                        db,
                        task_id,
                        status=mapping[status],
                        result=str(row.get("output") or "") or None,
                        error=str(row.get("error") or "") or None,
                        usage=row.get("usage") if isinstance(row.get("usage"), dict) else None,
                    )
                    append_event(
                        db,
                        task_id=task_id,
                        tenant_id=tenant_id,
                        run_id=run_id,
                        engine_seq=0,
                        event_type="done",
                        payload={
                            "status": mapping[status],
                            "output": str(row.get("output") or ""),
                            "error": str(row.get("error") or ""),
                        },
                    )
            elif current_status in (TASK_STATUS_QUEUED, TASK_STATUS_RUNNING):
                start_watcher(task_id, target, run_id, after=after)
                # watcher 会以同一 owner 续租，这里不能释放
                keep_lease = True
        except Exception:  # noqa: BLE001
            log.warning(
                "任务恢复对账失败：task_id=%s run_id=%s",
                task_id,
                run_id,
                exc_info=True,
            )
        finally:
            if not keep_lease:
                try:
                    with SessionLocal() as db:
                        release_watcher_lease(db, task_id)
                except Exception:  # noqa: BLE001
                    log.warning(
                        "任务对账释放租约失败：task_id=%s", task_id, exc_info=True
                    )


async def reclaim_stale_tasks(batch_size: Optional[int] = None) -> int:
    """接管租约已过期/缺失的活跃任务，返回本轮尝试接管的数量。

    只查“没人续租”的任务，不逐条访问引擎；真正的并发去重仍由 watcher 抢租约完成。
    多个 worker 同时执行也只有一个能抢到，其余 watcher 会直接退出。
    """
    limit = max(1, int(batch_size or settings.AGENT_TASK_WATCHDOG_BATCH_SIZE))
    now = _lease_now()
    with SessionLocal() as db:
        rows = list(
            db.execute(
                select(AgentTask.id, AgentTask.tenant_id, AgentTask.engine_run_id)
                .where(
                    AgentTask.status.in_((TASK_STATUS_QUEUED, TASK_STATUS_RUNNING)),
                    AgentTask.engine_run_id.is_not(None),
                    or_(
                        AgentTask.watcher_lease_until.is_(None),
                        AgentTask.watcher_lease_until < now,
                    ),
                )
                .order_by(AgentTask.updated_at.asc(), AgentTask.id.asc())
                .limit(limit)
            ).all()
        )

    claimed = 0
    for task_id, tenant_id, run_id in rows:
        try:
            with SessionLocal() as db:
                target = _watcher_target(db, task_id, tenant_id)
                after = last_engine_seq(db, task_id, run_id)
            if target is None:
                continue
            start_watcher(task_id, target, run_id, after=after)
            claimed += 1
            log.info("接管过期租约任务：task_id=%s run_id=%s", task_id, run_id)
        except Exception:  # noqa: BLE001 - 单条接管失败不能中断整轮回收
            log.warning(
                "接管过期租约任务失败：task_id=%s", task_id, exc_info=True
            )
    return claimed


async def reclaim_stale_tasks_loop(
    *,
    interval_seconds: Optional[float] = None,
    batch_size: Optional[int] = None,
) -> None:
    """周期性回收过期租约：进程崩溃后由其他 worker 接管在跑任务。"""
    interval = max(
        0.1,
        float(
            interval_seconds
            if interval_seconds is not None
            else settings.AGENT_TASK_WATCHDOG_INTERVAL_SECONDS
        ),
    )
    while True:
        # 随机错开各 worker 的扫描时刻，避免同一秒集中查库
        await asyncio.sleep(interval + random.uniform(0, interval * 0.2))
        try:
            await reclaim_stale_tasks(batch_size=batch_size)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - 回收循环不能因为一次异常退出
            log.warning("过期租约回收失败", exc_info=True)


async def shutdown_watchers() -> None:
    """进程退出前取消本进程的 watcher，并释放它们持有的租约。

    主动释放后，其他 worker 的下一轮回收可以立即接管，不必等租约自然过期。
    """
    global _shutting_down
    _shutting_down = True
    try:
        watchers = [task for task in _watchers.values() if not task.done()]
        for task in watchers:
            task.cancel()
        if watchers:
            await asyncio.gather(*watchers, return_exceptions=True)
        _watchers.clear()
        try:
            with SessionLocal() as db:
                db.execute(
                    update(AgentTask)
                    .where(AgentTask.watcher_owner == _WATCHER_ID)
                    .values(watcher_owner=None, watcher_lease_until=None)
                )
                db.commit()
        except Exception:  # noqa: BLE001 - 退出阶段失败只记日志，不阻塞关闭
            log.warning("退出时释放任务消费租约失败", exc_info=True)
    finally:
        _shutting_down = False
