"""知识广场服务：发布、下架、全文检索、浏览与收藏。

只服务桌面端（/api/v1/desktop-plaza）；web 端的广场接口已下线。
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Optional

from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session

from app.models.import_task import (
    IMPORT_STATUS_SUCCESS,
    TASK_TYPE_DOCUMENT,
    KnowledgeImportTask,
)
from app.models.knowledge import KnowledgeBase
from app.models.knowledge_chunk import KnowledgeChunk
from app.models.knowledge_plaza import (
    PLAZA_REACTION_FAVORITE,
    PLAZA_REACTION_LIKE,
    PLAZA_STATUS_HIDDEN,
    PLAZA_STATUS_PUBLISHED,
    KnowledgePlazaAudit,
    KnowledgePlazaEntry,
    KnowledgePlazaReaction,
    KnowledgePlazaView,
)
from app.models.tenant import VISIBILITY_PUBLIC_TENANT
from app.services import permission_service


class PlazaError(ValueError):
    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def get_entry(db: Session, kb_id: int) -> Optional[KnowledgePlazaEntry]:
    return db.scalar(
        select(KnowledgePlazaEntry).where(KnowledgePlazaEntry.kb_id == int(kb_id))
    )


def status_map(db: Session, kb_ids: list[int]) -> dict[int, str]:
    if not kb_ids:
        return {}
    rows = db.execute(
        select(KnowledgePlazaEntry.kb_id, KnowledgePlazaEntry.status).where(
            KnowledgePlazaEntry.kb_id.in_(kb_ids)
        )
    ).all()
    return {int(kb_id): str(status) for kb_id, status in rows}


def _is_public(kb: KnowledgeBase) -> bool:
    return (kb.visibility or VISIBILITY_PUBLIC_TENANT) == VISIBILITY_PUBLIC_TENANT


def _parse_tags(raw: Any) -> list[str]:
    if isinstance(raw, list):
        values = raw
    else:
        try:
            values = json.loads(str(raw or "[]"))
        except (TypeError, ValueError):
            values = []
    if not isinstance(values, list):
        return []
    result: list[str] = []
    for item in values:
        tag = str(item or "").strip()
        if tag and tag not in result:
            result.append(tag[:32])
        if len(result) >= 10:
            break
    return result


def _audit(
    db: Session,
    *,
    tenant_id: int,
    kb_id: int,
    action: str,
    actor_id: Optional[int],
    reason: str = "",
    before_status: Optional[str] = None,
    after_status: Optional[str] = None,
) -> None:
    db.add(
        KnowledgePlazaAudit(
            tenant_id=int(tenant_id),
            kb_id=int(kb_id),
            action=action,
            actor_id=actor_id,
            reason=(reason or "")[:500],
            before_status=before_status,
            after_status=after_status,
        )
    )


def _published_conditions(
    ctx: permission_service.PermissionContext,
) -> list[Any]:
    return [
        KnowledgeBase.is_deleted == False,  # noqa: E712
        KnowledgeBase.tenant_id == ctx.tenant_id,
        or_(
            KnowledgeBase.visibility.is_(None),
            KnowledgeBase.visibility == VISIBILITY_PUBLIC_TENANT,
        ),
        KnowledgePlazaEntry.status == PLAZA_STATUS_PUBLISHED,
        *ctx.kb_read_conditions(KnowledgeBase),
    ]


def _like_pattern(keyword: str) -> str:
    escaped = (
        keyword.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    )
    return f"%{escaped}%"


def _snippet(text: str, keyword: str, radius: int = 70) -> str:
    content = " ".join(str(text or "").split())
    if not content:
        return ""
    lowered = content.lower()
    index = lowered.find(keyword.lower())
    if index < 0:
        return content[: radius * 2]
    start = max(0, index - radius)
    end = min(len(content), index + len(keyword) + radius)
    prefix = "…" if start > 0 else ""
    suffix = "…" if end < len(content) else ""
    return f"{prefix}{content[start:end]}{suffix}"


def search_documents(
    db: Session,
    *,
    ctx: permission_service.PermissionContext,
    keyword: str,
    limit: int = 20,
) -> list[dict[str, Any]]:
    """广场内文档全文检索：文件名 / 摘要 / 分块正文，按文档聚合命中。"""
    keyword = (keyword or "").strip()
    if not keyword:
        return []
    pattern = _like_pattern(keyword)
    results: dict[str, dict[str, Any]] = {}

    title_rows = db.execute(
        select(KnowledgeImportTask, KnowledgeBase)
        .join(KnowledgeBase, KnowledgeBase.id == KnowledgeImportTask.kb_id)
        .join(KnowledgePlazaEntry, KnowledgePlazaEntry.kb_id == KnowledgeBase.id)
        .where(
            KnowledgeImportTask.status == IMPORT_STATUS_SUCCESS,
            KnowledgeImportTask.task_type == TASK_TYPE_DOCUMENT,
            or_(
                KnowledgeImportTask.filename.like(pattern, escape="\\"),
                KnowledgeImportTask.summary.like(pattern, escape="\\"),
            ),
            *_published_conditions(ctx),
        )
        .order_by(KnowledgeImportTask.created_at.desc())
        .limit(limit * 3)
    ).all()
    for task, kb in title_rows:
        results[task.task_id] = {
            "task_id": task.task_id,
            "filename": task.filename,
            "kb_id": int(kb.id),
            "kb_name": kb.name,
            "snippet": _snippet(task.summary or "", keyword),
            "match_count": 1,
            "updated_at": task.updated_at.isoformat() if task.updated_at else None,
        }

    chunk_rows = db.execute(
        select(KnowledgeChunk, KnowledgeImportTask, KnowledgeBase)
        .join(
            KnowledgeImportTask,
            and_(
                KnowledgeImportTask.task_id == KnowledgeChunk.task_id,
                KnowledgeImportTask.kb_id == KnowledgeChunk.kb_id,
            ),
        )
        .join(KnowledgeBase, KnowledgeBase.id == KnowledgeImportTask.kb_id)
        .join(KnowledgePlazaEntry, KnowledgePlazaEntry.kb_id == KnowledgeBase.id)
        .where(
            KnowledgeChunk.enabled == True,  # noqa: E712
            KnowledgeChunk.content.like(pattern, escape="\\"),
            KnowledgeImportTask.status == IMPORT_STATUS_SUCCESS,
            KnowledgeImportTask.task_type == TASK_TYPE_DOCUMENT,
            *_published_conditions(ctx),
        )
        .order_by(KnowledgeChunk.updated_at.desc())
        .limit(400)
    ).all()
    for chunk, task, kb in chunk_rows:
        item = results.get(task.task_id)
        if item is None:
            item = {
                "task_id": task.task_id,
                "filename": task.filename,
                "kb_id": int(kb.id),
                "kb_name": kb.name,
                "snippet": _snippet(chunk.content, keyword),
                "match_count": 0,
                "updated_at": task.updated_at.isoformat()
                if task.updated_at
                else None,
            }
            results[task.task_id] = item
        else:
            item["match_count"] += 1
            if not item["snippet"]:
                item["snippet"] = _snippet(chunk.content, keyword)
    for item in results.values():
        if not item["snippet"]:
            item["snippet"] = item["filename"]
    ordered = sorted(
        results.values(),
        key=lambda item: (item["match_count"], item["updated_at"] or ""),
        reverse=True,
    )
    return ordered[: max(1, min(limit, 50))]


def _require_entry(db: Session, kb: KnowledgeBase) -> KnowledgePlazaEntry:
    entry = get_entry(db, int(kb.id))
    if entry is None:
        entry = KnowledgePlazaEntry(
            tenant_id=int(kb.tenant_id or 0),
            kb_id=int(kb.id),
            status=PLAZA_STATUS_HIDDEN,
        )
        db.add(entry)
        db.flush()
    return entry


def publish(
    db: Session,
    *,
    kb: KnowledgeBase,
    ctx: permission_service.PermissionContext,
    user_id: int,
    summary: str = "",
    tags: Optional[list[str]] = None,
    featured_weight: int = 0,
    desktop_metadata: Optional[tuple[str, str, str]] = None,
) -> KnowledgePlazaEntry:
    if not permission_service.can_manage_kb(db, kb, ctx):
        raise PlazaError("没有该知识库的管理权限", 403)
    if not _is_public(kb):
        raise PlazaError("只有组织内公开的知识库可以发布到知识广场", 400)
    entry = _require_entry(db, kb)
    entry.tenant_id = int(kb.tenant_id or ctx.tenant_id)
    before_status = entry.status
    entry.status = PLAZA_STATUS_PUBLISHED
    if before_status != PLAZA_STATUS_PUBLISHED:
        entry.publication_revision += 1
    entry.summary = (summary or kb.description or "").strip()[:1000]
    if tags is not None:
        entry.tags_json = json.dumps(_parse_tags(tags), ensure_ascii=False)
    entry.featured_weight = max(0, int(featured_weight or 0))
    if desktop_metadata is not None:
        entry.desktop_kind, entry.desktop_course, entry.desktop_about = desktop_metadata
    entry.published_at = entry.published_at or datetime.now(timezone.utc).replace(tzinfo=None)
    entry.published_by = user_id
    _audit(
        db,
        tenant_id=entry.tenant_id,
        kb_id=kb.id,
        action="publish",
        actor_id=user_id,
        before_status=before_status,
        after_status=entry.status,
    )
    db.commit()
    db.refresh(entry)
    return entry


def unpublish(
    db: Session,
    *,
    kb: KnowledgeBase,
    ctx: permission_service.PermissionContext,
    actor_id: Optional[int] = None,
) -> KnowledgePlazaEntry:
    if not permission_service.can_manage_kb(db, kb, ctx):
        raise PlazaError("没有该知识库的管理权限", 403)
    entry = _require_entry(db, kb)
    before_status = entry.status
    entry.status = PLAZA_STATUS_HIDDEN
    _audit(
        db,
        tenant_id=entry.tenant_id,
        kb_id=kb.id,
        action="unpublish",
        actor_id=actor_id,
        before_status=before_status,
        after_status=entry.status,
    )
    db.commit()
    db.refresh(entry)
    return entry


def record_view(
    db: Session,
    *,
    kb: KnowledgeBase,
    ctx: permission_service.PermissionContext,
) -> KnowledgePlazaEntry:
    entry = get_entry(db, int(kb.id))
    if entry is None or entry.status != PLAZA_STATUS_PUBLISHED:
        raise PlazaError("该知识库未发布到知识广场", 404)
    entry.view_count = int(entry.view_count or 0) + 1
    view = db.scalar(
        select(KnowledgePlazaView).where(
            KnowledgePlazaView.user_id == ctx.user_id,
            KnowledgePlazaView.kb_id == int(kb.id),
        )
    )
    if view is None:
        view = KnowledgePlazaView(
            tenant_id=ctx.tenant_id,
            user_id=ctx.user_id,
            kb_id=int(kb.id),
            view_count=1,
            last_viewed_at=datetime.now(timezone.utc).replace(tzinfo=None),
        )
        db.add(view)
    else:
        view.view_count = int(view.view_count or 0) + 1
        view.last_viewed_at = datetime.now(timezone.utc).replace(tzinfo=None)
    db.commit()
    db.refresh(entry)
    return entry


def _published_entry_for(
    db: Session, kb: KnowledgeBase, ctx: permission_service.PermissionContext
) -> KnowledgePlazaEntry:
    entry = get_entry(db, int(kb.id))
    if entry is None or entry.status != PLAZA_STATUS_PUBLISHED:
        raise PlazaError("该知识库未发布到知识广场", 404)
    if not ctx.can_read_row(
        tenant_id=kb.tenant_id,
        visibility=kb.visibility,
        scope_id=kb.scope_id,
        owner_id=kb.owner_id,
    ):
        raise PlazaError("知识库不存在", 404)
    return entry


def toggle_reaction(
    db: Session,
    *,
    kb: KnowledgeBase,
    ctx: permission_service.PermissionContext,
    kind: str,
) -> dict[str, Any]:
    if kind not in (PLAZA_REACTION_LIKE, PLAZA_REACTION_FAVORITE):
        raise PlazaError("不支持的互动类型", 400)
    entry = _published_entry_for(db, kb, ctx)
    existing = db.scalar(
        select(KnowledgePlazaReaction).where(
            KnowledgePlazaReaction.user_id == ctx.user_id,
            KnowledgePlazaReaction.kb_id == int(kb.id),
            KnowledgePlazaReaction.kind == kind,
        )
    )
    field = "like_count" if kind == PLAZA_REACTION_LIKE else "favorite_count"
    if existing is None:
        db.add(
            KnowledgePlazaReaction(
                tenant_id=ctx.tenant_id,
                user_id=ctx.user_id,
                kb_id=int(kb.id),
                kind=kind,
            )
        )
        setattr(entry, field, int(getattr(entry, field) or 0) + 1)
        active = True
    else:
        db.delete(existing)
        setattr(entry, field, max(0, int(getattr(entry, field) or 0) - 1))
        active = False
    db.commit()
    db.refresh(entry)
    return {
        "kind": kind,
        "active": active,
        "like_count": int(entry.like_count or 0),
        "favorite_count": int(entry.favorite_count or 0),
    }
