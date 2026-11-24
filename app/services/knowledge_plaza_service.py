"""知识广场服务：发布、搜索、关注、互动、治理与推荐。"""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from typing import Any, Optional

from sqlalchemy import and_, func, or_, select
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
    PLAZA_STATUS_PENDING,
    PLAZA_STATUS_PUBLISHED,
    KnowledgePlazaAudit,
    KnowledgePlazaComment,
    KnowledgePlazaDocStat,
    KnowledgePlazaEntry,
    KnowledgePlazaFollow,
    KnowledgePlazaReaction,
    KnowledgePlazaView,
)
from app.models.knowledge_topic import KnowledgeTopic, TOPIC_STATUS_ACTIVE
from app.models.tenant import VISIBILITY_PUBLIC_TENANT
from app.models.user import User
from app.services import knowledge_category_service, knowledge_service, permission_service
from app.services.storage import get_storage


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


def _is_org_admin(ctx: permission_service.PermissionContext) -> bool:
    return bool(ctx.is_superuser or ctx.tenant_role in ("owner", "admin"))


def can_moderate(ctx: permission_service.PermissionContext) -> bool:
    return _is_org_admin(ctx)


def _serialize(
    db: Session,
    kb: KnowledgeBase,
    entry: KnowledgePlazaEntry,
    *,
    ctx: permission_service.PermissionContext,
    doc_count: int,
    is_following: bool,
    liked: bool = False,
    favorited: bool = False,
) -> dict[str, Any]:
    return {
        "id": kb.id,
        "name": kb.name,
        "description": kb.description,
        "summary": entry.summary or kb.description,
        "category": kb.category,
        "category_id": kb.category_id,
        "icon": kb.icon,
        "doc_count": doc_count,
        "visibility": kb.visibility,
        "created_at": kb.created_at.isoformat() if kb.created_at else None,
        "updated_at": kb.updated_at.isoformat() if kb.updated_at else None,
        "published_at": entry.published_at.isoformat() if entry.published_at else None,
        "tags": _parse_tags(entry.tags_json),
        "cover_url": (
            f"/api/v1/knowledge/{kb.id}/plaza/cover"
            if entry.cover_storage_key
            else None
        ),
        "featured": int(entry.featured_weight or 0) > 0,
        "featured_weight": int(entry.featured_weight or 0),
        "view_count": int(entry.view_count or 0),
        "follow_count": int(entry.follow_count or 0),
        "like_count": int(entry.like_count or 0),
        "favorite_count": int(entry.favorite_count or 0),
        "comment_count": int(entry.comment_count or 0),
        "liked": liked,
        "favorited": favorited,
        "is_following": is_following,
        "can_manage": permission_service.can_manage_kb(db, kb, ctx),
        "can_moderate": _is_org_admin(ctx),
        "owner_id": kb.owner_id,
    }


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


def _reaction_maps(
    db: Session,
    *,
    ctx: permission_service.PermissionContext,
    kb_ids: list[int],
) -> tuple[set[int], set[int]]:
    if not kb_ids:
        return set(), set()
    rows = db.execute(
        select(KnowledgePlazaReaction.kb_id, KnowledgePlazaReaction.kind).where(
            KnowledgePlazaReaction.tenant_id == ctx.tenant_id,
            KnowledgePlazaReaction.user_id == ctx.user_id,
            KnowledgePlazaReaction.kb_id.in_(kb_ids),
        )
    ).all()
    liked = {int(kb_id) for kb_id, kind in rows if kind == PLAZA_REACTION_LIKE}
    favorited = {
        int(kb_id) for kb_id, kind in rows if kind == PLAZA_REACTION_FAVORITE
    }
    return liked, favorited


def list_plaza(
    db: Session,
    *,
    ctx: permission_service.PermissionContext,
    keyword: Optional[str] = None,
    category_id: Optional[int] = None,
    sort: str = "recommended",
    page: int = 1,
    page_size: int = 12,
    following_only: bool = False,
    featured_only: bool = False,
) -> tuple[list[dict[str, Any]], int]:
    conditions = [
        KnowledgeBase.is_deleted == False,  # noqa: E712
        or_(
            KnowledgeBase.visibility.is_(None),
            KnowledgeBase.visibility == VISIBILITY_PUBLIC_TENANT,
        ),
        KnowledgeBase.tenant_id == ctx.tenant_id,
        KnowledgePlazaEntry.status == PLAZA_STATUS_PUBLISHED,
        *ctx.kb_read_conditions(KnowledgeBase),
    ]
    if keyword:
        pattern = f"%{keyword.strip()}%"
        conditions.append(
            or_(
                KnowledgeBase.name.ilike(pattern),
                KnowledgeBase.description.ilike(pattern),
                KnowledgePlazaEntry.summary.ilike(pattern),
                KnowledgePlazaEntry.tags_json.ilike(pattern),
            )
        )
    if category_id is not None:
        try:
            ids = knowledge_category_service.descendant_ids(
                db, ctx.tenant_id, int(category_id)
            )
        except knowledge_category_service.CategoryError as exc:
            raise PlazaError(exc.message, exc.status) from exc
        conditions.append(KnowledgeBase.category_id.in_(ids))
    if featured_only:
        conditions.append(KnowledgePlazaEntry.featured_weight > 0)

    stmt = (
        select(KnowledgeBase, KnowledgePlazaEntry)
        .join(KnowledgePlazaEntry, KnowledgePlazaEntry.kb_id == KnowledgeBase.id)
        .where(*conditions)
    )
    if following_only:
        stmt = stmt.join(
            KnowledgePlazaFollow,
            KnowledgePlazaFollow.kb_id == KnowledgeBase.id,
        ).where(
            KnowledgePlazaFollow.user_id == ctx.user_id,
            KnowledgePlazaFollow.tenant_id == ctx.tenant_id,
        )

    if sort == "latest":
        stmt = stmt.order_by(
            KnowledgePlazaEntry.published_at.desc(),
            KnowledgeBase.updated_at.desc(),
            KnowledgeBase.id.desc(),
        )
    elif sort == "popular":
        stmt = stmt.order_by(
            KnowledgePlazaEntry.view_count.desc(),
            KnowledgePlazaEntry.follow_count.desc(),
            KnowledgePlazaEntry.featured_weight.desc(),
            KnowledgeBase.updated_at.desc(),
        )
    else:
        stmt = stmt.order_by(
            KnowledgePlazaEntry.featured_weight.desc(),
            KnowledgePlazaEntry.published_at.desc(),
            KnowledgeBase.updated_at.desc(),
        )

    total = int(db.scalar(select(func.count()).select_from(stmt.subquery())) or 0)
    rows = db.execute(
        stmt.offset((page - 1) * page_size).limit(page_size)
    ).all()
    kb_ids = [int(kb.id) for kb, _ in rows]
    doc_counts = knowledge_service.count_docs_by_kb(db, kb_ids)
    followed: set[int] = set()
    if kb_ids:
        followed = {
            int(value)
            for value in db.scalars(
                select(KnowledgePlazaFollow.kb_id).where(
                    KnowledgePlazaFollow.tenant_id == ctx.tenant_id,
                    KnowledgePlazaFollow.user_id == ctx.user_id,
                    KnowledgePlazaFollow.kb_id.in_(kb_ids),
                )
            ).all()
        }
    liked, favorited = _reaction_maps(db, ctx=ctx, kb_ids=kb_ids)
    items = [
        _serialize(
            db,
            kb,
            entry,
            ctx=ctx,
            doc_count=doc_counts.get(int(kb.id), 0),
            is_following=int(kb.id) in followed,
            liked=int(kb.id) in liked,
            favorited=int(kb.id) in favorited,
        )
        for kb, entry in rows
    ]
    return items, total


def featured(
    db: Session, *, ctx: permission_service.PermissionContext
) -> list[dict[str, Any]]:
    items, _ = list_plaza(
        db,
        ctx=ctx,
        sort="recommended",
        page=1,
        page_size=6,
        featured_only=True,
    )
    return items


def list_topics(
    db: Session,
    *,
    ctx: permission_service.PermissionContext,
    limit: int = 8,
) -> list[dict[str, Any]]:
    """广场已发布知识库中的热门专题（库内专题，不跨库合并）。"""
    rows = db.execute(
        select(KnowledgeTopic, KnowledgeBase)
        .join(KnowledgeBase, KnowledgeBase.id == KnowledgeTopic.kb_id)
        .join(KnowledgePlazaEntry, KnowledgePlazaEntry.kb_id == KnowledgeBase.id)
        .where(
            KnowledgeBase.is_deleted == False,  # noqa: E712
            KnowledgeBase.tenant_id == ctx.tenant_id,
            or_(
                KnowledgeBase.visibility.is_(None),
                KnowledgeBase.visibility == VISIBILITY_PUBLIC_TENANT,
            ),
            KnowledgePlazaEntry.status == PLAZA_STATUS_PUBLISHED,
            KnowledgeTopic.status == TOPIC_STATUS_ACTIVE,
            KnowledgeTopic.doc_count > 0,
            *ctx.kb_read_conditions(KnowledgeBase),
        )
        .order_by(
            KnowledgeTopic.doc_count.desc(),
            KnowledgeTopic.updated_at.desc(),
        )
        .limit(max(1, min(limit, 20)))
    ).all()
    return [
        {
            "id": int(topic.id),
            "name": topic.name,
            "description": topic.description,
            "doc_count": int(topic.doc_count or 0),
            "kb_id": int(kb.id),
            "kb_name": kb.name,
        }
        for topic, kb in rows
    ]


def aggregate_topics(
    db: Session,
    *,
    ctx: permission_service.PermissionContext,
    limit: int = 12,
) -> list[dict[str, Any]]:
    """跨知识库聚合同名专题；只统计已发布到广场的公开库。"""
    rows = db.execute(
        select(KnowledgeTopic, KnowledgeBase)
        .join(KnowledgeBase, KnowledgeBase.id == KnowledgeTopic.kb_id)
        .join(KnowledgePlazaEntry, KnowledgePlazaEntry.kb_id == KnowledgeBase.id)
        .where(
            KnowledgeBase.is_deleted == False,  # noqa: E712
            KnowledgePlazaEntry.status == PLAZA_STATUS_PUBLISHED,
            KnowledgeTopic.status == TOPIC_STATUS_ACTIVE,
            KnowledgeTopic.doc_count > 0,
            *ctx.kb_read_conditions(KnowledgeBase),
        )
        .order_by(KnowledgeTopic.doc_count.desc())
        .limit(800)
    ).all()
    groups: dict[str, dict[str, Any]] = {}
    for topic, kb in rows:
        key = " ".join(str(topic.name or "").split()).lower()
        if not key:
            continue
        group = groups.get(key)
        if group is None:
            group = {
                "name": str(topic.name).strip(),
                "description": topic.description,
                "doc_count": 0,
                "kb_count": 0,
                "kbs": [],
            }
            groups[key] = group
        group["doc_count"] += int(topic.doc_count or 0)
        if all(item["id"] != int(kb.id) for item in group["kbs"]):
            group["kbs"].append({"id": int(kb.id), "name": kb.name})
    result = sorted(
        groups.values(),
        key=lambda item: (item["doc_count"], len(item["kbs"])),
        reverse=True,
    )
    for item in result:
        item["kb_count"] = len(item["kbs"])
        item["kbs"] = item["kbs"][:6]
    return result[: max(1, min(limit, 30))]


def list_hot_documents(
    db: Session,
    *,
    ctx: permission_service.PermissionContext,
    limit: int = 8,
) -> list[dict[str, Any]]:
    """广场热门文档：已发布知识库中成功入库的文档，按查看数 + 新鲜度排序。"""
    stat = KnowledgePlazaDocStat
    rows = db.execute(
        select(KnowledgeImportTask, KnowledgeBase, stat)
        .join(KnowledgeBase, KnowledgeBase.id == KnowledgeImportTask.kb_id)
        .join(KnowledgePlazaEntry, KnowledgePlazaEntry.kb_id == KnowledgeBase.id)
        .outerjoin(
            stat,
            and_(
                stat.kb_id == KnowledgeImportTask.kb_id,
                stat.task_id == KnowledgeImportTask.task_id,
            ),
        )
        .where(
            KnowledgeImportTask.status == IMPORT_STATUS_SUCCESS,
            KnowledgeImportTask.task_type == TASK_TYPE_DOCUMENT,
            *_published_conditions(ctx),
        )
        .order_by(
            func.coalesce(stat.view_count, 0).desc(),
            KnowledgeImportTask.created_at.desc(),
        )
        .limit(max(1, min(limit, 20)))
    ).all()
    return [
        {
            "task_id": task.task_id,
            "filename": task.filename,
            "kb_id": int(kb.id),
            "kb_name": kb.name,
            "file_size": int(task.file_size or 0),
            "summary": task.summary or "",
            "view_count": int(doc_stat.view_count or 0) if doc_stat else 0,
            "created_at": task.created_at.isoformat() if task.created_at else None,
        }
        for task, kb, doc_stat in rows
    ]


def record_doc_view(
    db: Session,
    *,
    kb: KnowledgeBase,
    ctx: permission_service.PermissionContext,
    task_id: str,
) -> int:
    entry = get_entry(db, int(kb.id))
    if entry is None or entry.status != PLAZA_STATUS_PUBLISHED:
        raise PlazaError("该知识库未发布到知识广场", 404)
    task = db.scalar(
        select(KnowledgeImportTask).where(
            KnowledgeImportTask.kb_id == int(kb.id),
            KnowledgeImportTask.task_id == str(task_id),
            KnowledgeImportTask.status == IMPORT_STATUS_SUCCESS,
        )
    )
    if task is None:
        raise PlazaError("文档不存在", 404)
    row = db.scalar(
        select(KnowledgePlazaDocStat).where(
            KnowledgePlazaDocStat.kb_id == int(kb.id),
            KnowledgePlazaDocStat.task_id == str(task_id),
        )
    )
    if row is None:
        row = KnowledgePlazaDocStat(
            tenant_id=ctx.tenant_id,
            kb_id=int(kb.id),
            task_id=str(task_id),
            view_count=0,
        )
        db.add(row)
        db.flush()
    row.view_count = int(row.view_count or 0) + 1
    db.commit()
    return int(row.view_count)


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


def recommendations(
    db: Session,
    *,
    ctx: permission_service.PermissionContext,
    limit: int = 6,
) -> list[dict[str, Any]]:
    """基于关注、点赞、收藏、浏览的类目/标签偏好做轻量推荐。"""
    signal_ids: set[int] = set(
        int(value)
        for value in db.scalars(
            select(KnowledgePlazaFollow.kb_id).where(
                KnowledgePlazaFollow.tenant_id == ctx.tenant_id,
                KnowledgePlazaFollow.user_id == ctx.user_id,
            )
        ).all()
    )
    signal_ids.update(
        int(value)
        for value in db.scalars(
            select(KnowledgePlazaReaction.kb_id).where(
                KnowledgePlazaReaction.tenant_id == ctx.tenant_id,
                KnowledgePlazaReaction.user_id == ctx.user_id,
            )
        ).all()
    )
    signal_ids.update(
        int(value)
        for value in db.scalars(
            select(KnowledgePlazaView.kb_id).where(
                KnowledgePlazaView.tenant_id == ctx.tenant_id,
                KnowledgePlazaView.user_id == ctx.user_id,
            )
        ).all()
    )

    target_categories: set[int] = set()
    target_tags: set[str] = set()
    if signal_ids:
        profile_rows = db.execute(
            select(KnowledgeBase.category_id, KnowledgePlazaEntry.tags_json)
            .join(
                KnowledgePlazaEntry,
                KnowledgePlazaEntry.kb_id == KnowledgeBase.id,
            )
            .where(KnowledgeBase.id.in_(signal_ids))
        ).all()
        for category_id, tags_json in profile_rows:
            if category_id is not None:
                target_categories.add(int(category_id))
            target_tags.update(tag.lower() for tag in _parse_tags(tags_json))

    rows = db.execute(
        select(KnowledgeBase, KnowledgePlazaEntry)
        .join(KnowledgePlazaEntry, KnowledgePlazaEntry.kb_id == KnowledgeBase.id)
        .where(*_published_conditions(ctx))
        .limit(300)
    ).all()
    if not rows:
        return []
    followed = {
        int(value)
        for value in db.scalars(
            select(KnowledgePlazaFollow.kb_id).where(
                KnowledgePlazaFollow.tenant_id == ctx.tenant_id,
                KnowledgePlazaFollow.user_id == ctx.user_id,
            )
        ).all()
    }
    reaction_rows = db.execute(
        select(KnowledgePlazaReaction.kb_id, KnowledgePlazaReaction.kind).where(
            KnowledgePlazaReaction.tenant_id == ctx.tenant_id,
            KnowledgePlazaReaction.user_id == ctx.user_id,
        )
    ).all()
    liked = {
        int(kb_id) for kb_id, kind in reaction_rows if kind == PLAZA_REACTION_LIKE
    }
    favorited = {
        int(kb_id)
        for kb_id, kind in reaction_rows
        if kind == PLAZA_REACTION_FAVORITE
    }
    reacted = liked | favorited
    viewed = {
        int(value)
        for value in db.scalars(
            select(KnowledgePlazaView.kb_id).where(
                KnowledgePlazaView.tenant_id == ctx.tenant_id,
                KnowledgePlazaView.user_id == ctx.user_id,
            )
        ).all()
    }

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    scored: list[tuple[float, KnowledgeBase, KnowledgePlazaEntry]] = []
    for kb, entry in rows:
        kb_id = int(kb.id)
        if kb_id in followed or kb_id in reacted:
            continue
        score = float(entry.featured_weight or 0) * 0.5
        if target_categories and kb.category_id in target_categories:
            score += 8
        tags = {tag.lower() for tag in _parse_tags(entry.tags_json)}
        score += 3 * len(tags & target_tags)
        score += min(int(entry.view_count or 0), 200) / 50
        if entry.updated_at:
            days = max(0, (now - entry.updated_at).days)
            score += max(0.0, (30 - days) / 10)
        if kb_id in viewed:
            score -= 1.5
        scored.append((score, kb, entry))
    scored.sort(key=lambda item: item[0], reverse=True)
    picked = scored[: max(1, min(limit, 20))]
    kb_ids = [int(kb.id) for _, kb, _ in picked]
    doc_counts = knowledge_service.count_docs_by_kb(db, kb_ids)
    return [
        _serialize(
            db,
            kb,
            entry,
            ctx=ctx,
            doc_count=doc_counts.get(int(kb.id), 0),
            is_following=False,
            liked=int(kb.id) in liked,
            favorited=int(kb.id) in favorited,
        )
        for _, kb, entry in picked
    ]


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
) -> KnowledgePlazaEntry:
    if not permission_service.can_manage_kb(db, kb, ctx):
        raise PlazaError("没有该知识库的管理权限", 403)
    if not _is_public(kb):
        raise PlazaError("只有组织内公开的知识库可以发布到知识广场", 400)
    entry = _require_entry(db, kb)
    entry.tenant_id = int(kb.tenant_id or ctx.tenant_id)
    before_status = entry.status
    entry.status = PLAZA_STATUS_PUBLISHED
    entry.summary = (summary or kb.description or "").strip()[:1000]
    if tags is not None:
        entry.tags_json = json.dumps(_parse_tags(tags), ensure_ascii=False)
    entry.featured_weight = max(0, int(featured_weight or 0))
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


def admin_unpublish(
    db: Session,
    *,
    kb: KnowledgeBase,
    ctx: permission_service.PermissionContext,
    actor_id: int,
    reason: str,
) -> KnowledgePlazaEntry:
    if not _is_org_admin(ctx):
        raise PlazaError("需要组织管理员权限", 403)
    if int(kb.tenant_id or 0) not in (0, int(ctx.tenant_id)):
        raise PlazaError("不能操作其他租户的知识库", 403)
    entry = _require_entry(db, kb)
    before_status = entry.status
    entry.status = PLAZA_STATUS_HIDDEN
    _audit(
        db,
        tenant_id=entry.tenant_id or ctx.tenant_id,
        kb_id=kb.id,
        action="admin_unpublish",
        actor_id=actor_id,
        reason=reason,
        before_status=before_status,
        after_status=entry.status,
    )
    db.commit()
    db.refresh(entry)
    return entry


def list_audit(
    db: Session,
    *,
    ctx: permission_service.PermissionContext,
    limit: int = 100,
) -> list[dict[str, Any]]:
    if not _is_org_admin(ctx):
        raise PlazaError("需要组织管理员权限", 403)
    rows = db.scalars(
        select(KnowledgePlazaAudit)
        .where(KnowledgePlazaAudit.tenant_id == ctx.tenant_id)
        .order_by(KnowledgePlazaAudit.created_at.desc(), KnowledgePlazaAudit.id.desc())
        .limit(max(1, min(limit, 200)))
    ).all()
    return [
        {
            "id": int(row.id),
            "kb_id": int(row.kb_id),
            "action": row.action,
            "actor_id": row.actor_id,
            "reason": row.reason,
            "before_status": row.before_status,
            "after_status": row.after_status,
            "created_at": row.created_at.isoformat() if row.created_at else None,
        }
        for row in rows
    ]


def store_cover(
    db: Session,
    *,
    kb: KnowledgeBase,
    ctx: permission_service.PermissionContext,
    data: bytes,
    mime: str,
    extension: str,
    actor_id: Optional[int] = None,
) -> KnowledgePlazaEntry:
    if not permission_service.can_manage_kb(db, kb, ctx):
        raise PlazaError("没有该知识库的管理权限", 403)
    if not data:
        raise PlazaError("封面内容为空", 400)
    if len(data) > 5 * 1024 * 1024:
        raise PlazaError("封面不能超过 5MB", 413)
    entry = _require_entry(db, kb)
    storage = get_storage()
    key = (
        f"tenants/{int(kb.tenant_id or ctx.tenant_id)}/knowledge_plaza/covers/"
        f"{int(kb.id)}/{uuid.uuid4().hex[:12]}.{extension}"
    )
    stored = storage.save_bytes(key, data, mime)
    old_key = entry.cover_storage_key
    entry.cover_storage_key = stored.key
    entry.cover_mime = mime[:128]
    entry.cover_updated_at = datetime.now(timezone.utc).replace(tzinfo=None)
    _audit(
        db,
        tenant_id=entry.tenant_id or ctx.tenant_id,
        kb_id=kb.id,
        action="cover_update",
        actor_id=actor_id,
        before_status=entry.status,
        after_status=entry.status,
    )
    db.commit()
    db.refresh(entry)
    if old_key:
        try:
            storage.delete(old_key)
        except Exception:  # noqa: BLE001
            pass
    return entry


def delete_cover(
    db: Session,
    *,
    kb: KnowledgeBase,
    ctx: permission_service.PermissionContext,
    actor_id: Optional[int] = None,
) -> KnowledgePlazaEntry:
    if not permission_service.can_manage_kb(db, kb, ctx):
        raise PlazaError("没有该知识库的管理权限", 403)
    entry = _require_entry(db, kb)
    old_key = entry.cover_storage_key
    entry.cover_storage_key = None
    entry.cover_mime = None
    entry.cover_updated_at = None
    _audit(
        db,
        tenant_id=entry.tenant_id or ctx.tenant_id,
        kb_id=kb.id,
        action="cover_delete",
        actor_id=actor_id,
        before_status=entry.status,
        after_status=entry.status,
    )
    db.commit()
    db.refresh(entry)
    if old_key:
        try:
            get_storage().delete(old_key)
        except Exception:  # noqa: BLE001
            pass
    return entry


def cover_key_for(
    db: Session, *, kb: KnowledgeBase, ctx: permission_service.PermissionContext
) -> Optional[str]:
    entry = get_entry(db, kb.id)
    if entry is None or not entry.cover_storage_key:
        return None
    if entry.status != PLAZA_STATUS_PUBLISHED and not permission_service.can_manage_kb(
        db, kb, ctx
    ):
        return None
    return entry.cover_storage_key


def follow(
    db: Session,
    *,
    kb: KnowledgeBase,
    ctx: permission_service.PermissionContext,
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
    existing = db.scalar(
        select(KnowledgePlazaFollow).where(
            KnowledgePlazaFollow.user_id == ctx.user_id,
            KnowledgePlazaFollow.kb_id == int(kb.id),
        )
    )
    if existing is None:
        db.add(
            KnowledgePlazaFollow(
                tenant_id=ctx.tenant_id,
                user_id=ctx.user_id,
                kb_id=int(kb.id),
            )
        )
        entry.follow_count = int(entry.follow_count or 0) + 1
        db.commit()
        db.refresh(entry)
    return entry


def unfollow(
    db: Session,
    *,
    kb: KnowledgeBase,
    ctx: permission_service.PermissionContext,
) -> KnowledgePlazaEntry:
    entry = get_entry(db, int(kb.id))
    if entry is None:
        raise PlazaError("该知识库未发布到知识广场", 404)
    existing = db.scalar(
        select(KnowledgePlazaFollow).where(
            KnowledgePlazaFollow.user_id == ctx.user_id,
            KnowledgePlazaFollow.kb_id == int(kb.id),
        )
    )
    if existing is not None:
        db.delete(existing)
        entry.follow_count = max(0, int(entry.follow_count or 0) - 1)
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


def submit_review(
    db: Session,
    *,
    kb: KnowledgeBase,
    ctx: permission_service.PermissionContext,
    user_id: int,
    summary: str = "",
    tags: Optional[list[str]] = None,
    featured_weight: int = 0,
    note: str = "",
) -> KnowledgePlazaEntry:
    if not permission_service.can_manage_kb(db, kb, ctx):
        raise PlazaError("没有该知识库的管理权限", 403)
    if not _is_public(kb):
        raise PlazaError("只有组织内公开的知识库可以发布到知识广场", 400)
    entry = _require_entry(db, kb)
    before_status = entry.status
    entry.summary = (summary or kb.description or "").strip()[:1000]
    if tags is not None:
        entry.tags_json = json.dumps(_parse_tags(tags), ensure_ascii=False)
    entry.featured_weight = max(0, int(featured_weight or 0))
    entry.status = PLAZA_STATUS_PENDING
    entry.published_by = user_id
    _audit(
        db,
        tenant_id=entry.tenant_id or ctx.tenant_id,
        kb_id=kb.id,
        action="submit_review",
        actor_id=user_id,
        reason=note,
        before_status=before_status,
        after_status=entry.status,
    )
    db.commit()
    db.refresh(entry)
    return entry


def review_queue(
    db: Session,
    *,
    ctx: permission_service.PermissionContext,
    limit: int = 50,
) -> list[dict[str, Any]]:
    if not _is_org_admin(ctx):
        raise PlazaError("需要组织管理员权限", 403)
    rows = db.execute(
        select(KnowledgePlazaEntry, KnowledgeBase)
        .join(KnowledgeBase, KnowledgeBase.id == KnowledgePlazaEntry.kb_id)
        .where(
            KnowledgePlazaEntry.tenant_id == ctx.tenant_id,
            KnowledgePlazaEntry.status == PLAZA_STATUS_PENDING,
            KnowledgeBase.is_deleted == False,  # noqa: E712
        )
        .order_by(KnowledgePlazaEntry.updated_at.desc())
        .limit(max(1, min(limit, 100)))
    ).all()
    user_ids = {int(entry.published_by) for entry, _ in rows if entry.published_by}
    names: dict[int, str] = {}
    if user_ids:
        names = {
            int(user_id): username
            for user_id, username in db.execute(
                select(User.id, User.username).where(User.id.in_(user_ids))
            ).all()
        }
    return [
        {
            "kb_id": int(kb.id),
            "name": kb.name,
            "summary": entry.summary or kb.description,
            "tags": _parse_tags(entry.tags_json),
            "featured_weight": int(entry.featured_weight or 0),
            "submitted_by": entry.published_by,
            "submitted_by_name": names.get(int(entry.published_by or 0))
            or (f"用户 {entry.published_by}" if entry.published_by else None),
            "submitted_at": entry.updated_at.isoformat()
            if entry.updated_at
            else None,
        }
        for entry, kb in rows
    ]


def review_approve(
    db: Session,
    *,
    kb: KnowledgeBase,
    ctx: permission_service.PermissionContext,
    actor_id: int,
    note: str = "",
) -> KnowledgePlazaEntry:
    if not _is_org_admin(ctx):
        raise PlazaError("需要组织管理员权限", 403)
    entry = _require_entry(db, kb)
    if entry.status != PLAZA_STATUS_PENDING:
        raise PlazaError("该知识库不在待审核状态", 400)
    before_status = entry.status
    entry.status = PLAZA_STATUS_PUBLISHED
    entry.published_at = entry.published_at or datetime.now(timezone.utc).replace(
        tzinfo=None
    )
    entry.published_by = actor_id
    _audit(
        db,
        tenant_id=entry.tenant_id or ctx.tenant_id,
        kb_id=kb.id,
        action="review_approve",
        actor_id=actor_id,
        reason=note,
        before_status=before_status,
        after_status=entry.status,
    )
    db.commit()
    db.refresh(entry)
    return entry


def review_reject(
    db: Session,
    *,
    kb: KnowledgeBase,
    ctx: permission_service.PermissionContext,
    actor_id: int,
    reason: str,
) -> KnowledgePlazaEntry:
    if not _is_org_admin(ctx):
        raise PlazaError("需要组织管理员权限", 403)
    entry = _require_entry(db, kb)
    if entry.status != PLAZA_STATUS_PENDING:
        raise PlazaError("该知识库不在待审核状态", 400)
    before_status = entry.status
    entry.status = PLAZA_STATUS_HIDDEN
    _audit(
        db,
        tenant_id=entry.tenant_id or ctx.tenant_id,
        kb_id=kb.id,
        action="review_reject",
        actor_id=actor_id,
        reason=reason,
        before_status=before_status,
        after_status=entry.status,
    )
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


def _serialize_comment(
    comment: KnowledgePlazaComment, username: Optional[str]
) -> dict[str, Any]:
    return {
        "id": int(comment.id),
        "kb_id": int(comment.kb_id),
        "user_id": int(comment.user_id),
        "username": username or f"用户 {comment.user_id}",
        "content": comment.content,
        "created_at": comment.created_at.isoformat()
        if comment.created_at
        else None,
    }


def list_comments(
    db: Session,
    *,
    kb: KnowledgeBase,
    ctx: permission_service.PermissionContext,
    page: int = 1,
    page_size: int = 20,
) -> tuple[list[dict[str, Any]], int]:
    _published_entry_for(db, kb, ctx)
    base = select(KnowledgePlazaComment).where(
        KnowledgePlazaComment.kb_id == int(kb.id)
    )
    total = int(
        db.scalar(select(func.count()).select_from(base.subquery())) or 0
    )
    rows = db.scalars(
        base.order_by(KnowledgePlazaComment.created_at.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    ).all()
    user_ids = {int(row.user_id) for row in rows}
    names: dict[int, str] = {}
    if user_ids:
        names = {
            int(user_id): username
            for user_id, username in db.execute(
                select(User.id, User.username).where(User.id.in_(user_ids))
            ).all()
        }
    return [
        _serialize_comment(row, names.get(int(row.user_id))) for row in rows
    ], total


def add_comment(
    db: Session,
    *,
    kb: KnowledgeBase,
    ctx: permission_service.PermissionContext,
    content: str,
) -> dict[str, Any]:
    entry = _published_entry_for(db, kb, ctx)
    text = " ".join((content or "").split())
    if not text:
        raise PlazaError("评论内容不能为空", 400)
    if len(text) > 2000:
        raise PlazaError("评论不能超过 2000 字", 400)
    comment = KnowledgePlazaComment(
        tenant_id=ctx.tenant_id,
        kb_id=int(kb.id),
        user_id=ctx.user_id,
        content=text,
    )
    db.add(comment)
    entry.comment_count = int(entry.comment_count or 0) + 1
    db.commit()
    db.refresh(comment)
    username = db.scalar(select(User.username).where(User.id == ctx.user_id))
    return _serialize_comment(comment, username)


def delete_comment(
    db: Session,
    *,
    kb: KnowledgeBase,
    ctx: permission_service.PermissionContext,
    comment_id: int,
) -> None:
    _published_entry_for(db, kb, ctx)
    comment = db.scalar(
        select(KnowledgePlazaComment).where(
            KnowledgePlazaComment.id == int(comment_id),
            KnowledgePlazaComment.kb_id == int(kb.id),
        )
    )
    if comment is None:
        raise PlazaError("评论不存在", 404)
    can_delete = (
        int(comment.user_id) == int(ctx.user_id)
        or _is_org_admin(ctx)
        or permission_service.can_manage_kb(db, kb, ctx)
    )
    if not can_delete:
        raise PlazaError("没有删除该评论的权限", 403)
    db.delete(comment)
    entry = get_entry(db, int(kb.id))
    if entry is not None:
        entry.comment_count = max(0, int(entry.comment_count or 0) - 1)
    db.commit()
