"""管理审计写入与查询服务。"""
from __future__ import annotations

import json
import logging
from datetime import datetime, time, timedelta
from typing import Any

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models.school_audit import SchoolAuditLog
from app.models.user import User

logger = logging.getLogger(__name__)

CATEGORY_ROLE_PERMISSION = "role_permission"
CATEGORY_RESOURCE_CONFIG = "resource_config"
CATEGORY_OPEN_SCOPE = "open_scope"

CATEGORY_LABELS: dict[str, str] = {
    CATEGORY_ROLE_PERMISSION: "角色权限",
    CATEGORY_RESOURCE_CONFIG: "资源配置",
    CATEGORY_OPEN_SCOPE: "开放范围",
}
CATEGORY_VALUES = tuple(CATEGORY_LABELS)

_SENSITIVE_MARKERS = ("password", "token", "secret", "api_key", "apikey", "credential", "authorization")


def _sanitize(value: Any, depth: int = 0) -> Any:
    if depth > 4:
        return ""
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for key, item in value.items():
            key_text = str(key)
            lowered = key_text.lower()
            if any(marker in lowered for marker in _SENSITIVE_MARKERS):
                result[key_text] = "已隐藏"
            else:
                result[key_text] = _sanitize(item, depth + 1)
        return result
    if isinstance(value, (list, tuple, set)):
        return [_sanitize(item, depth + 1) for item in list(value)[:50]]
    if isinstance(value, (str, int, float, bool)) or value is None:
        if isinstance(value, str) and len(value) > 500:
            return value[:500]
        return value
    return str(value)[:200]


def _clean(value: Any, limit: int) -> str:
    return str(value or "").strip()[:limit]


def record(
    db: Session,
    *,
    tenant_id: int,
    actor_id: int,
    category: str,
    action: str,
    actor_name: str = "",
    target_type: str = "",
    target_id: Any = "",
    target_name: str = "",
    related_name: str = "",
    result: str = "成功",
    detail: dict[str, Any] | None = None,
) -> None:
    """写入一条管理审计。失败只记日志，不影响主操作。"""
    if category not in CATEGORY_LABELS:
        return
    try:
        name = _clean(actor_name, 64)
        if not name:
            actor = db.get(User, actor_id)
            name = _clean(getattr(actor, "username", "") if actor else "", 64)
        safe_detail = _sanitize(detail or {})
        payload = json.dumps(safe_detail, ensure_ascii=False, default=str)
        if len(payload) > 4000:
            payload = payload[:4000]
        db.add(
            SchoolAuditLog(
                tenant_id=int(tenant_id),
                actor_id=int(actor_id),
                actor_name=name,
                category=category,
                action=_clean(action, 64),
                target_type=_clean(target_type, 32),
                target_id=_clean(target_id, 64),
                target_name=_clean(target_name, 255),
                related_name=_clean(related_name, 255),
                result=_clean(result, 16) or "成功",
                detail_json=payload,
            )
        )
        db.commit()
    except Exception:  # noqa: BLE001
        try:
            db.rollback()
        except Exception:  # noqa: BLE001
            pass
        logger.exception("SCHOOL_AUDIT_WRITE_FAILED tenant=%s actor=%s action=%s", tenant_id, actor_id, action)


def _out(row: SchoolAuditLog) -> dict[str, Any]:
    return {
        "id": int(row.id),
        "category": row.category,
        "category_label": CATEGORY_LABELS.get(row.category, row.category),
        "action": row.action or "",
        "target_type": row.target_type or "",
        "target_name": row.target_name or "",
        "related_name": row.related_name or "",
        "result": row.result or "成功",
        "actor_id": int(row.actor_id),
        "actor_name": row.actor_name or "",
        "created_at": row.created_at.isoformat() if row.created_at else "",
    }


def _parse_date(value: str | None, label: str) -> datetime | None:
    text = (value or "").strip()
    if not text:
        return None
    try:
        return datetime.strptime(text, "%Y-%m-%d")
    except ValueError as exc:
        raise HTTPException(400, f"{label}格式无效，应为 YYYY-MM-DD") from exc


def list_logs(
    db: Session,
    *,
    tenant_id: int,
    category: str | None = None,
    actor_id: int | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    page: int = 1,
    page_size: int = 30,
) -> dict[str, Any]:
    if category and category not in CATEGORY_LABELS:
        raise HTTPException(400, "审计类别无效")
    start = _parse_date(start_date, "开始日期")
    end = _parse_date(end_date, "结束日期")
    if start and end and start > end:
        raise HTTPException(400, "开始日期不能晚于结束日期")

    conditions = [SchoolAuditLog.tenant_id == int(tenant_id)]
    if category:
        conditions.append(SchoolAuditLog.category == category)
    if actor_id:
        conditions.append(SchoolAuditLog.actor_id == int(actor_id))
    if start:
        conditions.append(SchoolAuditLog.created_at >= start)
    if end:
        conditions.append(SchoolAuditLog.created_at <= datetime.combine(end.date(), time.max))

    total = int(db.scalar(select(func.count(SchoolAuditLog.id)).where(*conditions)) or 0)
    offset = (page - 1) * page_size
    rows = list(
        db.scalars(
            select(SchoolAuditLog)
            .where(*conditions)
            .order_by(SchoolAuditLog.created_at.desc(), SchoolAuditLog.id.desc())
            .offset(offset)
            .limit(page_size)
        ).all()
    )
    actor_rows = db.execute(
        select(SchoolAuditLog.actor_id, func.max(SchoolAuditLog.actor_name))
        .where(SchoolAuditLog.tenant_id == int(tenant_id))
        .group_by(SchoolAuditLog.actor_id)
        .order_by(func.max(SchoolAuditLog.actor_name))
    ).all()
    actors = [
        {"id": int(aid), "name": str(name or f"用户 {aid}")}
        for aid, name in actor_rows
    ]
    return {
        "items": [_out(row) for row in rows],
        "total": total,
        "page": page,
        "page_size": page_size,
        "actors": actors,
    }
