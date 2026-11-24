"""通用任务审计：任务动作、工具调用、审批和产物下载。

审计写入是旁路能力：失败只记日志，不影响任务主流程；参数统一脱敏、截断，
不落文件正文和密钥。
"""
from __future__ import annotations

import json
import logging
import re
from datetime import datetime
from typing import Any, Optional

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.agent_task_governance import AgentTaskAuditLog

log = logging.getLogger(__name__)

_SENSITIVE_KEY_RE = re.compile(
    r"(token|secret|password|passwd|api[_-]?key|authorization|cookie|credential|private[_-]?key)",
    re.IGNORECASE,
)
_MAX_STRING = 800
_MAX_ITEMS = 50
_MAX_JSON = 4000


def _sanitize(value: Any, depth: int = 0) -> Any:
    if depth >= 4:
        return "…"
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for index, (key, item) in enumerate(value.items()):
            if index >= _MAX_ITEMS:
                out["…"] = "truncated"
                break
            text_key = str(key)
            out[text_key] = (
                "***" if _SENSITIVE_KEY_RE.search(text_key) else _sanitize(item, depth + 1)
            )
        return out
    if isinstance(value, (list, tuple)):
        return [_sanitize(item, depth + 1) for item in list(value)[:_MAX_ITEMS]]
    if isinstance(value, str):
        return value if len(value) <= _MAX_STRING else value[:_MAX_STRING] + "…"
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return str(value)[:_MAX_STRING]


def _dump(value: Any) -> str:
    try:
        text = json.dumps(_sanitize(value), ensure_ascii=False, default=str)
    except Exception:  # noqa: BLE001 - 审计参数不可序列化时降级
        text = json.dumps({"_error": "unserializable"}, ensure_ascii=False)
    return text[:_MAX_JSON]


def record_audit(
    db: Session,
    *,
    tenant_id: int,
    user_id: int = 0,
    event_type: str,
    task_id: Optional[int] = None,
    run_id: Optional[str] = None,
    tool_name: str = "",
    action: str = "",
    args: Optional[dict[str, Any]] = None,
    result_status: str = "",
    detail: Optional[dict[str, Any]] = None,
    client_ip: str = "",
    dedupe_key: Optional[str] = None,
) -> bool:
    """写一条审计；dedupe_key 重复时幂等跳过，写失败只记日志。"""
    if not settings.AGENT_TASK_AUDIT_ENABLED:
        return False
    row = AgentTaskAuditLog(
        tenant_id=tenant_id,
        user_id=user_id or 0,
        task_id=task_id,
        run_id=run_id,
        event_type=event_type,
        tool_name=(tool_name or "")[:128],
        action=(action or "")[:64],
        args_json=_dump(args or {}),
        result_status=(result_status or "")[:16],
        detail_json=_dump(detail or {}),
        client_ip=(client_ip or "")[:64],
        dedupe_key=(dedupe_key or None) and str(dedupe_key)[:191],
    )
    db.add(row)
    try:
        db.commit()
        return True
    except IntegrityError:
        # 同一引擎事件被重复消费/重放：审计幂等跳过
        db.rollback()
        return False
    except Exception:  # noqa: BLE001 - 审计失败不能影响任务主流程
        db.rollback()
        log.warning("任务审计写入失败：event=%s task=%s", event_type, task_id, exc_info=True)
        return False


def list_audit_logs(
    db: Session,
    *,
    tenant_id: int,
    task_id: Optional[int] = None,
    user_id: Optional[int] = None,
    event_type: Optional[str] = None,
    tool_name: Optional[str] = None,
    start: Optional[datetime] = None,
    end: Optional[datetime] = None,
    limit: int = 50,
    offset: int = 0,
) -> tuple[list[AgentTaskAuditLog], int]:
    conditions = [AgentTaskAuditLog.tenant_id == tenant_id]
    if task_id is not None:
        conditions.append(AgentTaskAuditLog.task_id == task_id)
    if user_id is not None:
        conditions.append(AgentTaskAuditLog.user_id == user_id)
    if event_type:
        conditions.append(AgentTaskAuditLog.event_type == event_type)
    if tool_name:
        conditions.append(AgentTaskAuditLog.tool_name == tool_name)
    if start is not None:
        conditions.append(AgentTaskAuditLog.created_at >= start)
    if end is not None:
        conditions.append(AgentTaskAuditLog.created_at <= end)
    total = int(
        db.scalar(
            select(func.count()).select_from(AgentTaskAuditLog).where(*conditions)
        )
        or 0
    )
    rows = list(
        db.scalars(
            select(AgentTaskAuditLog)
            .where(*conditions)
            .order_by(
                AgentTaskAuditLog.created_at.desc(), AgentTaskAuditLog.id.desc()
            )
            .limit(max(1, min(200, int(limit))))
            .offset(max(0, int(offset)))
        ).all()
    )
    return rows, total


def _parse_json(raw: Optional[str]) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def serialize_audit(row: AgentTaskAuditLog) -> dict[str, Any]:
    return {
        "id": row.id,
        "tenant_id": row.tenant_id,
        "user_id": row.user_id,
        "task_id": row.task_id,
        "run_id": row.run_id,
        "event_type": row.event_type,
        "tool_name": row.tool_name,
        "action": row.action,
        "args": _parse_json(row.args_json),
        "result_status": row.result_status,
        "detail": _parse_json(row.detail_json),
        "client_ip": row.client_ip,
        "created_at": row.created_at.isoformat() if row.created_at else None,
    }
