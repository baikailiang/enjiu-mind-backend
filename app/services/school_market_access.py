from sqlalchemy import and_, exists, func, or_, select, true
from sqlalchemy.orm import Session
from fastapi import HTTPException

from app.core.config import settings
from app.models.school_market import SchoolMarketDraft, SchoolMarketRole
from app.models.tenant import Grant, Role
from app.services.permission_service import PermissionContext

PREFIX = "school-"
MEMBERSHIP = "school_market"


def role_directory(tenant_id: int):
    return select(Role).where(
        Role.scope == "org",
        or_(Role.tenant_id == tenant_id, Role.tenant_id.is_(None)),
    )


def role_ids(ctx: PermissionContext):
    built_in = {
        "owner": ("org_admin", "org_member"),
        "admin": ("org_admin", "org_member"),
        "member": ("org_member",),
    }.get(ctx.tenant_role, ())
    assigned = exists().where(
        Grant.tenant_id == ctx.tenant_id,
        Grant.subject_type == "user",
        Grant.subject_id == ctx.user_id,
        Grant.resource_type == MEMBERSHIP,
        Grant.resource_id == ctx.tenant_id,
        Grant.role_id == Role.id,
        or_(Grant.expires_at.is_(None), Grant.expires_at > func.now()),
    )
    return role_directory(ctx.tenant_id).with_only_columns(Role.id).where(
        or_(assigned, and_(Role.tenant_id.is_(None), Role.code.in_(built_in)))
    )


def audience(ctx: PermissionContext):
    return exists().where(
        SchoolMarketRole.slug == SchoolMarketDraft.slug,
        SchoolMarketRole.role_id.in_(role_ids(ctx)),
    )


def visible(ctx: PermissionContext, kind: str, slug):
    return or_(
        ~slug.like(PREFIX + "%"),
        exists().where(
            SchoolMarketDraft.tenant_id == ctx.tenant_id,
            SchoolMarketDraft.kind == kind,
            SchoolMarketDraft.slug == slug,
            SchoolMarketDraft.enabled.is_(True),
            audience(ctx),
        ),
    )


def pool_dedupe(model):
    """本组织上传到公共池的条目在本组织市场由原条目展示，不重复展示公共池副本。"""
    own_code = str(settings.ENTERPRISE_TENANT_CODE or "").strip()
    if not own_code:
        return true()
    return or_(model.origin_kind != "pool", model.source_school_code != own_code)


def require_access(db: Session, ctx: PermissionContext, kind: str, slug: str):
    draft = db.get(SchoolMarketDraft, slug)
    if draft is None or draft.tenant_id != ctx.tenant_id or draft.kind != kind:
        raise HTTPException(404, "学校能力不存在")
    if not draft.enabled:
        raise HTTPException(403, "学校已停用此能力")
    if db.scalar(select(SchoolMarketRole.id).where(
        SchoolMarketRole.slug == slug, SchoolMarketRole.role_id.in_(role_ids(ctx)),
    ).limit(1)) is None:
        raise HTTPException(403, "学校未授予此能力的使用权限")
    return draft


def require_if_managed(db: Session, ctx: PermissionContext, kind: str, slug: str):
    if slug.startswith(PREFIX):
        return require_access(db, ctx, kind, slug)
    return None


def require_direct_publish(slug: str, managed: bool) -> None:
    if slug.startswith(PREFIX) and not managed:
        raise HTTPException(409, "请在学校管理端发布此能力")
