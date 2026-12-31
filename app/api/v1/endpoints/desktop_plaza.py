"""Desktop knowledge plaza. Shares and documents use the existing knowledge base ACL."""
import hashlib
import json
from pathlib import Path
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.api.deps import PermissionDep, get_current_active_user
from app.api.v1.endpoints.knowledge import _task_or_404, delete_knowledge_import_task
from app.core.secret_box import decrypt_secret, encrypt_secret
from app.db.session import get_db
from app.models.import_task import IMPORT_STATUS_SUCCESS, KnowledgeImportTask, TASK_TYPE_DOCUMENT
from app.models.knowledge import KnowledgeBase
from app.models.knowledge_chunk import KnowledgeChunk
from app.models.knowledge_folder import KnowledgeFolder
from app.models.knowledge_plaza import (
    PLAZA_REACTION_FAVORITE, PLAZA_STATUS_PUBLISHED, KnowledgePlazaAuthorFollow,
    KnowledgePlazaEntry, KnowledgePlazaReaction,
)
from app.models.tenant import Tenant, VISIBILITY_PUBLIC_TENANT, VISIBILITY_SCOPE
from app.models.user import User
from app.services import import_task_service, knowledge_plaza_service as plaza, permission_service

router = APIRouter(prefix="/desktop-plaza", tags=["桌面知识广场"])
Db = Annotated[Session, Depends(get_db)]
Mode = Literal["all", "course", "experience", "following", "favorites", "mine"]
FILE_LIMIT = 32 * 1024 * 1024
TEXT_LIMIT = 36_000
MEDIA = {".mp4": "video/mp4", ".webm": "video/webm", ".png": "image/png",
         ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp"}
PLAZA_CATEGORIES = ("人才培养", "教学设计", "教研协作", "质量管理")


def base_query(ctx):
    return (select(KnowledgeBase, KnowledgePlazaEntry)
            .join(KnowledgePlazaEntry, KnowledgePlazaEntry.kb_id == KnowledgeBase.id)
            .where(*plaza._published_conditions(ctx), KnowledgePlazaEntry.tenant_id == ctx.tenant_id))


def published(db: Session, ctx, kb_id: int):
    row = db.execute(base_query(ctx).where(KnowledgeBase.id == kb_id)).first()
    if not row:
        raise HTTPException(404, "该知识已取消分享或当前账号无权查看")
    return row[0], row[1]


def owned(db: Session, ctx, kb_id: int):
    row = db.get(KnowledgeBase, kb_id)
    if not row or row.is_deleted or row.tenant_id != ctx.tenant_id or row.owner_id != ctx.user_id:
        raise HTTPException(404, "该知识库不存在或不归当前账号所有")
    if not permission_service.can_manage_kb(db, row, ctx):
        raise HTTPException(403, "没有该知识库的管理权限")
    return row


def condition_for_kind(kind: str):
    label = "课程知识" if kind == "course" else "工作经验"
    return or_(KnowledgePlazaEntry.desktop_kind == kind,
               KnowledgePlazaEntry.desktop_kind.is_(None) &
               or_(KnowledgeBase.category == label, KnowledgePlazaEntry.tags_json.contains(json.dumps(label, ensure_ascii=False), autoescape=True)))


def doc_query(ctx, kb_id: int):
    return select(KnowledgeImportTask).where(
        KnowledgeImportTask.kb_id == kb_id,
        KnowledgeImportTask.task_type == TASK_TYPE_DOCUMENT,
        KnowledgeImportTask.parent_task_id.is_(None),
        *ctx.kb_read_conditions(KnowledgeImportTask),
    )


def counts(db: Session, ctx, rows):
    owner_ids = {kb.owner_id for kb, _ in rows if kb.owner_id}
    knowledge_ids = {kb.id for kb, _ in rows}
    if not knowledge_ids:
        return []
    tenant_ids = {int(kb.tenant_id or ctx.tenant_id) for kb, _ in rows}
    org_names = dict(db.execute(select(Tenant.id, Tenant.name).where(Tenant.id.in_(tenant_ids))).all())
    author_counts = dict(db.execute(select(KnowledgePlazaAuthorFollow.author_id, func.count())
        .where(KnowledgePlazaAuthorFollow.tenant_id == ctx.tenant_id,
               KnowledgePlazaAuthorFollow.author_id.in_(owner_ids))
        .group_by(KnowledgePlazaAuthorFollow.author_id)).all())
    following = set(db.scalars(select(KnowledgePlazaAuthorFollow.author_id).where(
        KnowledgePlazaAuthorFollow.tenant_id == ctx.tenant_id, KnowledgePlazaAuthorFollow.user_id == ctx.user_id,
        KnowledgePlazaAuthorFollow.author_id.in_(owner_ids))))
    profiles = dict(db.execute(select(User.id, User.username).where(User.id.in_(owner_ids),
        User.tenant_id == ctx.tenant_id)).all())
    favorite = set(db.scalars(select(KnowledgePlazaReaction.kb_id).where(
        KnowledgePlazaReaction.tenant_id == ctx.tenant_id, KnowledgePlazaReaction.user_id == ctx.user_id,
        KnowledgePlazaReaction.kind == PLAZA_REACTION_FAVORITE, KnowledgePlazaReaction.kb_id.in_(knowledge_ids))))
    doc_counts = dict(db.execute(select(KnowledgeImportTask.kb_id, func.count()).where(
        KnowledgeImportTask.kb_id.in_(knowledge_ids), KnowledgeImportTask.task_type == TASK_TYPE_DOCUMENT,
        KnowledgeImportTask.parent_task_id.is_(None), KnowledgeImportTask.status == IMPORT_STATUS_SUCCESS,
        *ctx.kb_read_conditions(KnowledgeImportTask)).group_by(KnowledgeImportTask.kb_id)).all())
    result = []
    for kb, entry in rows:
        tags = plaza._parse_tags(entry.tags_json)
        kind = entry.desktop_kind
        if not kind:
            kind = "experience" if "工作经验" in [kb.category, *tags] else (
                "course" if "课程知识" in [kb.category, *tags] else "general")
        category = next((name for name in PLAZA_CATEGORIES if entry.desktop_course == name
                         or kb.category == name or name in tags), "")
        description = entry.summary or kb.description or ""
        result.append({
            "id": kb.id, "title": kb.name, "description": description,
            "type": kind, "course": entry.desktop_course or "", "about": entry.desktop_about or "",
            "category": category, "version": f"V{max(1, int(entry.publication_revision or 0))}.0",
            "organization": org_names.get(int(kb.tenant_id or ctx.tenant_id), ""),
            "referenceable": bool(description.strip()),
            "tags": tags, "authorId": kb.owner_id if kb.owner_id in profiles else None,
            "author": profiles.get(kb.owner_id, "校内分享"), "mine": kb.owner_id == ctx.user_id,
            "following": kb.owner_id in following, "favorited": kb.id in favorite,
            "followers": author_counts.get(kb.owner_id, 0), "favorites": entry.favorite_count or 0,
            "views": entry.view_count or 0, "quotes": entry.desktop_quote_count or 0,
            "documents": doc_counts.get(kb.id, 0),
            "featured": entry.featured_weight > 0,
            "updatedAt": kb.updated_at.isoformat() if kb.updated_at else None,
        })
    return result


@router.get("")
def list_entries(ctx: PermissionDep, db: Db, mode: Mode = "all", q: str = Query(default="", max_length=100),
                 author_id: int | None = Query(default=None, ge=1), page: int = Query(default=1, ge=1, le=1000),
                 category: str = Query(default="", max_length=32),
                 sort: Literal["latest", "quotes", "views"] = "latest"):
    query = base_query(ctx)
    if q.strip():
        q = q.strip()
        authors = select(User.id).where(User.tenant_id == ctx.tenant_id, User.username.icontains(q, autoescape=True))
        query = query.where(or_(KnowledgeBase.name.icontains(q, autoescape=True),
            KnowledgePlazaEntry.summary.icontains(q, autoescape=True), KnowledgeBase.description.icontains(q, autoescape=True),
            KnowledgePlazaEntry.desktop_course.icontains(q, autoescape=True),
            KnowledgePlazaEntry.tags_json.icontains(q, autoescape=True), KnowledgeBase.owner_id.in_(authors)))
    if author_id is not None:
        query = query.where(KnowledgeBase.owner_id == author_id)
    if category:
        if category not in PLAZA_CATEGORIES:
            raise HTTPException(422, "无效的知识分类")
        query = query.where(or_(
            KnowledgeBase.category == category,
            KnowledgePlazaEntry.desktop_course == category,
            KnowledgePlazaEntry.tags_json.icontains(json.dumps(category, ensure_ascii=False), autoescape=True),
        ))
    if mode in ("course", "experience"):
        query = query.where(condition_for_kind(mode))
    if mode == "mine":
        query = query.where(KnowledgeBase.owner_id == ctx.user_id)
    if mode == "following":
        query = query.where(KnowledgeBase.owner_id.in_(select(KnowledgePlazaAuthorFollow.author_id).where(
            KnowledgePlazaAuthorFollow.tenant_id == ctx.tenant_id, KnowledgePlazaAuthorFollow.user_id == ctx.user_id)))
    if mode == "favorites":
        query = query.where(KnowledgeBase.id.in_(select(KnowledgePlazaReaction.kb_id).where(
            KnowledgePlazaReaction.tenant_id == ctx.tenant_id, KnowledgePlazaReaction.user_id == ctx.user_id,
            KnowledgePlazaReaction.kind == PLAZA_REACTION_FAVORITE)))
    total = db.scalar(select(func.count()).select_from(query.subquery())) or 0
    if sort == "quotes":
        order = (KnowledgePlazaEntry.desktop_quote_count.desc(),
                 KnowledgePlazaEntry.published_at.desc(), KnowledgeBase.id.desc())
    elif sort == "views":
        order = (KnowledgePlazaEntry.view_count.desc(),
                 KnowledgePlazaEntry.published_at.desc(), KnowledgeBase.id.desc())
    else:
        order = (KnowledgePlazaEntry.published_at.desc(), KnowledgeBase.id.desc())
    rows = db.execute(query.order_by(*order).offset((page - 1) * 12).limit(12)).all()
    featured = []
    if mode == "all" and not q and author_id is None and page == 1:
        candidates = db.execute(base_query(ctx).where(KnowledgeBase.owner_id != ctx.user_id)
            .order_by(KnowledgePlazaEntry.featured_weight.desc(), KnowledgePlazaEntry.desktop_quote_count.desc(),
                      KnowledgeBase.id.desc()).limit(30)).all()
        authors = set()
        for item in counts(db, ctx, candidates):
            if item["authorId"] and item["authorId"] not in authors:
                featured.append(item)
                authors.add(item["authorId"])
            if len(featured) == 2:
                break
    return {"items": counts(db, ctx, rows), "total": total, "featured": featured}


@router.get("/publishable")
def publishable(ctx: PermissionDep, db: Db, q: str = Query(default="", max_length=100),
                page: int = Query(default=1, ge=1, le=1000)):
    query = (select(KnowledgeBase).outerjoin(KnowledgePlazaEntry, KnowledgePlazaEntry.kb_id == KnowledgeBase.id)
        .where(KnowledgeBase.owner_id == ctx.user_id, KnowledgeBase.tenant_id == ctx.tenant_id,
               KnowledgeBase.is_deleted.is_(False),
               or_(KnowledgePlazaEntry.id.is_(None), KnowledgePlazaEntry.status != PLAZA_STATUS_PUBLISHED)))
    if q.strip():
        query = query.where(KnowledgeBase.name.icontains(q.strip(), autoescape=True))
    items = db.scalars(query.order_by(KnowledgeBase.updated_at.desc(), KnowledgeBase.id.desc())
                       .offset((page - 1) * 20).limit(21)).all()
    return {"items": [{"id": kb.id, "title": kb.name, "description": kb.description,
                       "eligible": plaza._is_public(kb)} for kb in items[:20]], "more": len(items) > 20}


@router.get("/documents/search")
def search_documents(ctx: PermissionDep, db: Db, keyword: str = Query(min_length=1, max_length=100),
                     limit: int = Query(default=20, ge=1, le=50)):
    """广场内文档全文检索：桌面端企业知识库连接器使用，必须声明在 /{kb_id} 之前。"""
    return {"items": plaza.search_documents(db, ctx=ctx, keyword=keyword, limit=limit)}


@router.get("/{kb_id}")
def detail(kb_id: int, ctx: PermissionDep, db: Db):
    kb, entry = published(db, ctx, kb_id)
    try:
        plaza.record_view(db, kb=kb, ctx=ctx)
    except plaza.PlazaError:
        raise HTTPException(404, "该知识已取消分享")
    return counts(db, ctx, [(kb, entry)])[0]


@router.get("/{kb_id}/files")
def files(kb_id: int, ctx: PermissionDep, db: Db, page: int = Query(default=1, ge=1, le=1000)):
    kb, _ = published(db, ctx, kb_id)
    query = doc_query(ctx, kb_id)
    if kb.owner_id != ctx.user_id:
        query = query.where(KnowledgeImportTask.status == IMPORT_STATUS_SUCCESS)
    docs = db.scalars(query.order_by(KnowledgeImportTask.folder_id, KnowledgeImportTask.sort_order, KnowledgeImportTask.id)
                      .offset((page - 1) * 80).limit(81)).all()
    all_folders = {row.id: row for row in db.scalars(select(KnowledgeFolder).where(KnowledgeFolder.kb_id == kb_id))}
    folders = {}
    for row in docs[:80]:
        key = row.folder_id
        while key in all_folders and key not in folders:
            folder = all_folders[key]
            folders[key] = {"id": key, "parentId": folder.parent_id, "name": folder.name}
            key = folder.parent_id
    return {"files": [{"id": row.task_id, "name": row.filename, "folderId": row.folder_id,
                       "status": row.status, "size": row.file_size} for row in docs[:80]],
            "folders": list(folders.values()), "more": len(docs) > 80}


@router.put("/authors/{author_id}/follow")
def follow(author_id: int, ctx: PermissionDep, db: Db):
    exists = db.scalar(base_query(ctx).with_only_columns(KnowledgeBase.id)
        .join(User, User.id == KnowledgeBase.owner_id)
        .where(KnowledgeBase.owner_id == author_id, User.tenant_id == ctx.tenant_id).limit(1))
    if not exists or author_id == ctx.user_id:
        raise HTTPException(404, "该分享人不可关注")
    key = (ctx.tenant_id, ctx.user_id, author_id)
    if db.get(KnowledgePlazaAuthorFollow, key) is None:
        db.add(KnowledgePlazaAuthorFollow(tenant_id=key[0], user_id=key[1], author_id=key[2]))
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            if db.get(KnowledgePlazaAuthorFollow, key) is None:
                raise
    return {"following": True}


@router.delete("/authors/{author_id}/follow")
def unfollow(author_id: int, ctx: PermissionDep, db: Db):
    db.execute(delete(KnowledgePlazaAuthorFollow).where(
        KnowledgePlazaAuthorFollow.tenant_id == ctx.tenant_id, KnowledgePlazaAuthorFollow.user_id == ctx.user_id,
        KnowledgePlazaAuthorFollow.author_id == author_id))
    db.commit()
    return {"following": False}


@router.post("/{kb_id}/favorite")
def favorite(kb_id: int, ctx: PermissionDep, db: Db):
    kb, _ = published(db, ctx, kb_id)
    try:
        return plaza.toggle_reaction(db, kb=kb, ctx=ctx, kind=PLAZA_REACTION_FAVORITE)
    except plaza.PlazaError as exc:
        raise HTTPException(exc.status_code, exc.message) from exc


class Publication(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["course", "experience"]
    course: str = Field(default="", max_length=128)
    summary: str = Field(default="", max_length=1000)
    about: str = Field(default="", max_length=600)
    tags: list[Annotated[str, Field(max_length=32)]] = Field(default_factory=list, max_length=10)


@router.put("/{kb_id}/publication")
def publish(kb_id: int, body: Publication, ctx: PermissionDep, db: Db):
    kb = owned(db, ctx, kb_id)
    current = plaza.get_entry(db, kb_id)
    if current and current.status == "pending":
        raise HTTPException(409, "该知识库正在审核，请先处理审核流程")
    try:
        plaza.publish(db, kb=kb, ctx=ctx, user_id=ctx.user_id, summary=body.summary, tags=body.tags,
                      featured_weight=current.featured_weight if current else 0,
                      desktop_metadata=(body.type, body.course.strip(), body.about.strip()))
    except plaza.PlazaError as exc:
        raise HTTPException(exc.status_code, exc.message) from exc
    return {"id": kb_id}


@router.delete("/{kb_id}/publication")
def unpublish(kb_id: int, ctx: PermissionDep, db: Db):
    kb = owned(db, ctx, kb_id)
    _, entry = published(db, ctx, kb_id)
    if entry.status == PLAZA_STATUS_PUBLISHED:
        try:
            plaza.unpublish(db, kb=kb, ctx=ctx, actor_id=ctx.user_id)
        except plaza.PlazaError as exc:
            raise HTTPException(exc.status_code, exc.message) from exc
    return {"id": kb_id}


def document(db, ctx, kb_id: int, task_id: str):
    task = _task_or_404(db, kb_id, task_id, ctx)
    if task.task_type != TASK_TYPE_DOCUMENT or task.parent_task_id or task.status != IMPORT_STATUS_SUCCESS:
        raise HTTPException(409, "该文件尚未完成处理，暂时无法读取")
    return task


def document_text(db, task):
    rows = db.scalars(select(KnowledgeChunk.content).where(KnowledgeChunk.kb_id == task.kb_id,
        KnowledgeChunk.task_id == task.task_id, KnowledgeChunk.enabled.is_(True))
        .order_by(KnowledgeChunk.chunk_index, KnowledgeChunk.id).limit(65)).all()
    text = "\n\n".join(rows[:64])
    if not text:
        path = import_task_service.task_markdown_file(task)
        if path:
            with path.open("r", encoding="utf-8", errors="replace") as stream:
                text = stream.read(TEXT_LIMIT + 1)
    return text[:TEXT_LIMIT], len(text) > TEXT_LIMIT or len(rows) > 64


def source_file(task):
    path = import_task_service.task_source_file(task)
    if not path or not path.is_file():
        raise HTTPException(404, "原始文件不可用")
    if path.stat().st_size > FILE_LIMIT:
        raise HTTPException(413, "文件超过桌面预览与下载上限（32 MB）")
    return path


@router.get("/{kb_id}/files/{task_id}/preview")
def preview(kb_id: int, task_id: str, ctx: PermissionDep, db: Db):
    published(db, ctx, kb_id)
    task = document(db, ctx, kb_id, task_id)
    text, truncated = document_text(db, task)
    return {"text": text, "truncated": truncated, "media": MEDIA.get(Path(task.filename).suffix.lower())
            if 0 < task.file_size <= FILE_LIMIT else None}


@router.get("/{kb_id}/files/{task_id}/source")
def download(kb_id: int, task_id: str, ctx: PermissionDep, db: Db,
             preview_media: bool = False):
    published(db, ctx, kb_id)
    task = document(db, ctx, kb_id, task_id)
    mime = MEDIA.get(Path(task.filename).suffix.lower()) if preview_media else "application/octet-stream"
    if not mime:
        raise HTTPException(415, "不支持在桌面内播放此格式")
    return FileResponse(source_file(task), media_type=mime, filename=task.filename,
                        headers={"X-Content-Type-Options": "nosniff", "Cache-Control": "private, no-store"})


class ReferenceBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    task_id: str | None = Field(default=None, max_length=32)


def reference_content(db, ctx, kb_id, task_id):
    kb, entry = published(db, ctx, kb_id)
    if task_id is None:
        name, text, partial = kb.name, entry.summary or kb.description or "", False
    else:
        task = document(db, ctx, kb_id, task_id)
        name = task.filename
        text, partial = document_text(db, task)
    if not text.strip():
        raise HTTPException(422, "当前资料没有可引用的文字内容，请选择其他文件")
    version = hashlib.sha256(json.dumps([entry.publication_revision, name, text], ensure_ascii=False).encode()).hexdigest()
    return {"title": kb.name, "name": name, "version": version}, text, partial


@router.post("/{kb_id}/references")
def reference(kb_id: int, body: ReferenceBody, ctx: PermissionDep, db: Db):
    metadata, _, _ = reference_content(db, ctx, kb_id, body.task_id)
    token = encrypt_secret(json.dumps({
        "type": "plaza-reference", "tenant": ctx.tenant_id, "user": ctx.user_id,
        "kb": kb_id, "task": body.task_id, "version": metadata["version"],
    }))
    db.execute(update(KnowledgePlazaEntry).where(KnowledgePlazaEntry.kb_id == kb_id)
               .values(desktop_quote_count=KnowledgePlazaEntry.desktop_quote_count + 1))
    db.commit()
    return {**metadata, "ref": token, "kbId": kb_id}


class ReadReference(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ref: str = Field(min_length=20, max_length=1600)


def validate_reference(db, ctx, ref: str):
    try:
        token = json.loads(decrypt_secret(ref))
        if (token["type"], token["tenant"], token["user"]) != ("plaza-reference", ctx.tenant_id, ctx.user_id):
            raise ValueError()
    except (KeyError, TypeError, ValueError):
        raise HTTPException(403, "当前账号无权使用此知识广场引用") from None
    meta, text, truncated = reference_content(db, ctx, token["kb"], token["task"])
    if meta["version"] != token["version"]:
        raise HTTPException(409, "该资料已更新，请回到知识广场重新引用")
    return {**meta, "kbId": token["kb"]}, text, truncated


class ValidateReferences(BaseModel):
    model_config = ConfigDict(extra="forbid")
    refs: list[Annotated[str, Field(min_length=20, max_length=1600)]] = Field(min_length=1, max_length=8)


@router.post("/references/validate")
def validate_references(body: ValidateReferences, ctx: PermissionDep, db: Db):
    return [validate_reference(db, ctx, ref)[0] for ref in body.refs]


@router.post("/references/read")
def read_reference(body: ReadReference, ctx: PermissionDep, db: Db):
    meta, text, truncated = validate_reference(db, ctx, body.ref)
    return {**meta, "text": text, "truncated": truncated}


class ReplaceFile(BaseModel):
    model_config = ConfigDict(extra="forbid")
    replacement_id: str = Field(min_length=1, max_length=32)


def document_audience(task):
    visibility = task.visibility or VISIBILITY_PUBLIC_TENANT
    if visibility == VISIBILITY_PUBLIC_TENANT:
        return (visibility,)
    if visibility == VISIBILITY_SCOPE:
        return (visibility, task.scope_id, task.owner_id)
    return (visibility, task.owner_id)


@router.post("/{kb_id}/files/{task_id}/replace")
def replace(kb_id: int, task_id: str, body: ReplaceFile, ctx: PermissionDep, db: Db,
            user: Annotated[User, Depends(get_current_active_user)]):
    owned(db, ctx, kb_id)
    published(db, ctx, kb_id)
    if body.replacement_id == task_id:
        raise HTTPException(422, "请选择不同的新版文件")
    ids = db.scalars(select(KnowledgeImportTask.task_id).where(
        KnowledgeImportTask.kb_id == kb_id,
        KnowledgeImportTask.task_id.in_([task_id, body.replacement_id]),
    ).order_by(KnowledgeImportTask.id).with_for_update()).all()
    if len(ids) != 2:
        raise HTTPException(404, "原文件或新文件不存在")
    prior = document(db, ctx, kb_id, task_id)
    fresh = document(db, ctx, kb_id, body.replacement_id)
    if document_audience(prior) != document_audience(fresh):
        raise HTTPException(422, "请选择可见范围与原文件一致的新版文件")
    fresh.folder_id, fresh.sort_order = prior.folder_id, prior.sort_order
    delete_knowledge_import_task(kb_id, task_id, db, user, ctx)
    return {"id": fresh.task_id}
