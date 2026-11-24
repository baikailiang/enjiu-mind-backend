"""智能专题 API：列表、文档、改名、合并、移动、重建。"""
from __future__ import annotations

from datetime import datetime
from typing import Annotated, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session

from app.api.deps import PermissionDep, get_db
from app.core.config import settings
from app.models.import_task import (
    IMPORT_STATUS_SUCCESS,
    KnowledgeImportTask,
)
from app.models.knowledge import KnowledgeBase
from app.models.knowledge_topic import (
    TOPIC_JOB_MODE_REBUILD,
    TOPIC_JOB_STATUS_FAILED,
    TOPIC_JOB_STATUS_QUEUED,
    TOPIC_STATUS_ACTIVE,
    KnowledgeTopic,
    KnowledgeTopicDocument,
    KnowledgeTopicJob,
)
from app.schemas.import_task import ImportTask, ImportTaskListResponse
from app.services import import_task_service, knowledge_service, permission_service
from app.services import knowledge_topic_service
from app.services.permission_service import (
    VISIBILITY_PUBLIC_TENANT,
    VISIBILITY_SCOPE,
)

router = APIRouter(prefix="/knowledge", tags=["知识库专题"])


class TopicUpdate(BaseModel):
    name: Optional[str] = Field(default=None, max_length=64)
    description: Optional[str] = Field(default=None, max_length=2000)


class TopicMergeIn(BaseModel):
    topic_ids: list[int] = Field(min_length=2, max_length=50)
    name: Optional[str] = Field(default=None, max_length=64)


class TopicAssignIn(BaseModel):
    task_id: str = Field(min_length=1, max_length=32)
    topic_id: Optional[int] = None


def _kb_or_404(db: Session, kb_id: int, ctx) -> KnowledgeBase:
    kb = knowledge_service.get_by_id(db, kb_id)
    if kb is None or not ctx.can_read_row(
        tenant_id=kb.tenant_id,
        visibility=kb.visibility,
        scope_id=kb.scope_id,
        owner_id=kb.owner_id,
    ):
        raise HTTPException(status_code=404, detail="知识库不存在")
    return kb


def _require_write(db: Session, kb: KnowledgeBase, ctx) -> None:
    if not permission_service.can_write_kb(db, kb, ctx):
        raise HTTPException(status_code=403, detail="没有编辑该知识库的权限")


def _task_visibility_conditions(kb: KnowledgeBase, ctx) -> list:
    """与导入任务列表同一口径：库可见时仍要叠加任务级可见性。"""
    kb_visible = ctx.can_read_row(
        tenant_id=kb.tenant_id,
        visibility=kb.visibility,
        scope_id=kb.scope_id,
        owner_id=kb.owner_id,
    )
    if not kb_visible:
        return [KnowledgeImportTask.owner_id == ctx.user_id]
    if ctx.is_superuser:
        return []
    visible = or_(
        KnowledgeImportTask.visibility.is_(None),
        KnowledgeImportTask.visibility == VISIBILITY_PUBLIC_TENANT,
    )
    if ctx.org_scopes:
        visible = or_(
            visible,
            and_(
                KnowledgeImportTask.visibility == VISIBILITY_SCOPE,
                KnowledgeImportTask.scope_id.in_(ctx.org_scopes),
            ),
        )
    visible = or_(visible, KnowledgeImportTask.owner_id == ctx.user_id)
    return [visible]


def _latest_job(db: Session, kb_id: int) -> Optional[KnowledgeTopicJob]:
    return db.scalar(
        select(KnowledgeTopicJob)
        .where(KnowledgeTopicJob.kb_id == kb_id)
        .order_by(KnowledgeTopicJob.id.desc())
        .limit(1)
    )


@router.get("/{kb_id}/topics", summary="智能专题列表")
def list_topics(
    kb_id: int,
    db: Annotated[Session, Depends(get_db)],
    ctx: PermissionDep,
) -> dict:
    kb = _kb_or_404(db, kb_id, ctx)
    topics = list(
        db.scalars(
            select(KnowledgeTopic)
            .where(
                KnowledgeTopic.kb_id == kb_id,
                KnowledgeTopic.status == TOPIC_STATUS_ACTIVE,
            )
            .order_by(KnowledgeTopic.doc_count.desc(), KnowledgeTopic.id.asc())
        ).all()
    )
    success_total = (
        db.scalar(
            select(func.count())
            .select_from(KnowledgeImportTask)
            .where(
                KnowledgeImportTask.kb_id == kb_id,
                KnowledgeImportTask.status == IMPORT_STATUS_SUCCESS,
                KnowledgeImportTask.task_type.notin_(("reindex", "url_source")),
            )
        )
        or 0
    )
    assigned_total = (
        db.scalar(
            select(func.count())
            .select_from(KnowledgeTopicDocument)
            .join(
                KnowledgeImportTask,
                KnowledgeImportTask.task_id == KnowledgeTopicDocument.task_id,
            )
            .where(
                KnowledgeTopicDocument.kb_id == kb_id,
                KnowledgeImportTask.status == IMPORT_STATUS_SUCCESS,
            )
        )
        or 0
    )
    job = _latest_job(db, kb_id)
    return {
        "kb_id": kb.id,
        "items": [knowledge_topic_service.topic_payload(topic) for topic in topics],
        "total": len(topics),
        "document_total": int(success_total),
        "uncategorized": max(0, int(success_total) - int(assigned_total)),
        "job": knowledge_topic_service.job_payload(job) if job else None,
        "can_write": permission_service.can_write_kb(db, kb, ctx),
    }


@router.get("/{kb_id}/topics/job", summary="最近一次专题整理进度")
def latest_topic_job(
    kb_id: int,
    db: Annotated[Session, Depends(get_db)],
    ctx: PermissionDep,
) -> dict:
    _kb_or_404(db, kb_id, ctx)
    job = _latest_job(db, kb_id)
    return {"job": knowledge_topic_service.job_payload(job) if job else None}


@router.post("/{kb_id}/topics/rebuild", summary="重新整理专题")
def rebuild_topics(
    kb_id: int,
    db: Annotated[Session, Depends(get_db)],
    ctx: PermissionDep,
) -> dict:
    kb = _kb_or_404(db, kb_id, ctx)
    _require_write(db, kb, ctx)
    if not settings.TOPIC_ENABLED:
        raise HTTPException(status_code=400, detail="服务端未开启智能专题")
    job = KnowledgeTopicJob(
        tenant_id=kb.tenant_id,
        kb_id=kb.id,
        batch_id=None,
        mode=TOPIC_JOB_MODE_REBUILD,
        status=TOPIC_JOB_STATUS_QUEUED,
        progress=0,
        total=0,
        processed=0,
    )
    db.add(job)
    db.commit()
    db.refresh(job)
    try:
        from app.tasks.topic_tasks import organize_topics_task

        organize_topics_task.apply_async(
            args=[kb.id, None, TOPIC_JOB_MODE_REBUILD, job.id]
        )
    except Exception as exc:  # noqa: BLE001
        job.status = TOPIC_JOB_STATUS_FAILED
        job.error_message = f"投递失败：{exc}"[:500]
        job.finished_at = datetime.now()
        db.commit()
        raise HTTPException(status_code=503, detail="专题整理任务暂时不可用") from exc
    return {"job": knowledge_topic_service.job_payload(job)}


@router.post("/{kb_id}/topics/merge", summary="合并专题")
def merge_topics(
    kb_id: int,
    body: TopicMergeIn,
    db: Annotated[Session, Depends(get_db)],
    ctx: PermissionDep,
) -> dict:
    kb = _kb_or_404(db, kb_id, ctx)
    _require_write(db, kb, ctx)
    try:
        topic = knowledge_topic_service.merge_topics(
            db, kb_id=kb.id, topic_ids=body.topic_ids, name=body.name
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    db.commit()
    db.refresh(topic)
    return {"topic": knowledge_topic_service.topic_payload(topic)}


@router.post("/{kb_id}/topics/assign", summary="移动文档到专题")
def assign_document(
    kb_id: int,
    body: TopicAssignIn,
    db: Annotated[Session, Depends(get_db)],
    ctx: PermissionDep,
) -> dict:
    kb = _kb_or_404(db, kb_id, ctx)
    _require_write(db, kb, ctx)
    try:
        knowledge_topic_service.assign_document(
            db, kb_id=kb.id, task_id=body.task_id, topic_id=body.topic_id
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    db.commit()
    return {"ok": True}


@router.patch("/{kb_id}/topics/{topic_id}", summary="专题改名/描述")
def update_topic(
    kb_id: int,
    topic_id: int,
    body: TopicUpdate,
    db: Annotated[Session, Depends(get_db)],
    ctx: PermissionDep,
) -> dict:
    kb = _kb_or_404(db, kb_id, ctx)
    _require_write(db, kb, ctx)
    topic = db.get(KnowledgeTopic, topic_id)
    if topic is None or topic.kb_id != kb.id:
        raise HTTPException(status_code=404, detail="专题不存在")
    if body.name is not None:
        name = body.name.strip()
        if not name:
            raise HTTPException(status_code=400, detail="专题名不能为空")
        duplicate = db.scalar(
            select(KnowledgeTopic).where(
                KnowledgeTopic.kb_id == kb.id,
                KnowledgeTopic.name == name,
                KnowledgeTopic.id != topic.id,
                KnowledgeTopic.status == TOPIC_STATUS_ACTIVE,
            )
        )
        if duplicate is not None:
            raise HTTPException(status_code=409, detail="已存在同名专题")
        topic.name = name[:64]
        topic.name_locked = True
    if body.description is not None:
        topic.description = body.description.strip()[:2000]
    db.commit()
    db.refresh(topic)
    return {"topic": knowledge_topic_service.topic_payload(topic)}


@router.get(
    "/{kb_id}/topics/uncategorized/documents",
    response_model=ImportTaskListResponse,
    summary="未归类文档",
)
def list_uncategorized_documents(
    kb_id: int,
    db: Annotated[Session, Depends(get_db)],
    ctx: PermissionDep,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
) -> ImportTaskListResponse:
    kb = _kb_or_404(db, kb_id, ctx)
    mapped = select(KnowledgeTopicDocument.task_id).where(
        KnowledgeTopicDocument.kb_id == kb.id
    )
    conditions = _task_visibility_conditions(kb, ctx)
    conditions.extend(
        [
            KnowledgeImportTask.status == IMPORT_STATUS_SUCCESS,
            KnowledgeImportTask.task_type.notin_(("reindex", "url_source")),
            KnowledgeImportTask.task_id.notin_(mapped),
        ]
    )
    items, total = import_task_service.list_by_kb(
        db,
        kb_id,
        page=page,
        page_size=page_size,
        include_parent=False,
        extra_conditions=conditions,
    )
    return ImportTaskListResponse(
        items=[ImportTask.model_validate(item) for item in items],
        total=total,
        page=page,
        page_size=page_size,
    )


@router.get(
    "/{kb_id}/topics/{topic_id}/documents",
    response_model=ImportTaskListResponse,
    summary="专题下的文档",
)
def list_topic_documents(
    kb_id: int,
    topic_id: int,
    db: Annotated[Session, Depends(get_db)],
    ctx: PermissionDep,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
) -> ImportTaskListResponse:
    kb = _kb_or_404(db, kb_id, ctx)
    topic = db.get(KnowledgeTopic, topic_id)
    if topic is None or topic.kb_id != kb.id:
        raise HTTPException(status_code=404, detail="专题不存在")
    mapped = select(KnowledgeTopicDocument.task_id).where(
        KnowledgeTopicDocument.topic_id == topic.id
    )
    conditions = _task_visibility_conditions(kb, ctx)
    conditions.extend(
        [
            KnowledgeImportTask.status == IMPORT_STATUS_SUCCESS,
            KnowledgeImportTask.task_type.notin_(("reindex", "url_source")),
            KnowledgeImportTask.task_id.in_(mapped),
        ]
    )
    items, total = import_task_service.list_by_kb(
        db,
        kb_id,
        page=page,
        page_size=page_size,
        include_parent=False,
        extra_conditions=conditions,
    )
    return ImportTaskListResponse(
        items=[ImportTask.model_validate(item) for item in items],
        total=total,
        page=page,
        page_size=page_size,
    )
