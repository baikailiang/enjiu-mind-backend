"""学校技能管理接口：列表 / 导入 / 版本 / 详情 / 启停 / 角色开放。

技能包本体复用 /skill-packs 的解析与存储；本组接口只做学校管理视角。
"""
from typing import Annotated, Optional

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile, status
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.api.deps import PermissionDep, get_db
from app.services import permission_service, skill_admin_service

router = APIRouter(prefix="/skills-admin", tags=["学校技能管理"])


def _require_admin(ctx) -> None:
    if not permission_service.is_school_admin(ctx):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="仅学校管理员可管理技能"
        )


class SkillOut(BaseModel):
    id: int
    name: str
    version: str
    import_label: str
    status: str
    enabled: bool
    file_count: int = 0
    roles: list[str] = Field(default_factory=list)


class VersionOut(BaseModel):
    id: int
    version: str
    imported_at: Optional[str] = None
    file_count: int
    is_active: bool


class SkillStatusIn(BaseModel):
    enabled: bool


class RoleGrantIn(BaseModel):
    role_ref: str = Field(..., min_length=1, max_length=128)


class RoleGrantOut(BaseModel):
    ref: str
    name: str
    granted: bool
    missing: bool = False


@router.get("", response_model=list[SkillOut], summary="技能列表")
def list_skills(
    db: Annotated[Session, Depends(get_db)],
    ctx: PermissionDep,
    q: Optional[str] = Query(default=None, description="按技能名称搜索"),
    status_filter: Optional[str] = Query(
        default=None, alias="status", description="enabled / disabled"
    ),
) -> list[SkillOut]:
    _require_admin(ctx)
    return [
        SkillOut(**item)
        for item in skill_admin_service.list_skills(
            db, ctx.tenant_id, q=q, status=status_filter
        )
    ]


@router.post(
    "/import",
    response_model=SkillOut,
    status_code=status.HTTP_201_CREATED,
    summary="导入技能包 zip",
)
def import_skill(
    db: Annotated[Session, Depends(get_db)],
    ctx: PermissionDep,
    file: UploadFile = File(..., description="技能包 zip"),
) -> SkillOut:
    _require_admin(ctx)
    data = file.file.read()
    try:
        pack = skill_admin_service.import_skill(
            db, ctx, filename=file.filename or "skill.zip", data=data
        )
    except skill_admin_service.SkillAdminError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    item = skill_admin_service.detail(db, ctx.tenant_id, int(pack.id))
    return SkillOut(**item)


@router.get("/{pack_id}", response_model=SkillOut, summary="技能详情")
def get_skill(
    pack_id: int,
    db: Annotated[Session, Depends(get_db)],
    ctx: PermissionDep,
) -> SkillOut:
    _require_admin(ctx)
    try:
        item = skill_admin_service.detail(db, ctx.tenant_id, pack_id)
    except skill_admin_service.SkillAdminNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return SkillOut(**item)


@router.get(
    "/{pack_id}/versions",
    response_model=list[VersionOut],
    summary="版本记录",
)
def list_versions(
    pack_id: int,
    db: Annotated[Session, Depends(get_db)],
    ctx: PermissionDep,
    q: Optional[str] = Query(default=None, description="按版本号搜索"),
) -> list[VersionOut]:
    _require_admin(ctx)
    try:
        rows = skill_admin_service.list_versions(db, ctx.tenant_id, pack_id, q=q)
    except skill_admin_service.SkillAdminNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return [VersionOut(**row) for row in rows]


@router.post(
    "/{pack_id}/versions/{version_id}/activate",
    response_model=SkillOut,
    summary="设为当前版本",
)
def activate_version(
    pack_id: int,
    version_id: int,
    db: Annotated[Session, Depends(get_db)],
    ctx: PermissionDep,
) -> SkillOut:
    _require_admin(ctx)
    try:
        item = skill_admin_service.activate_version(
            db, ctx.tenant_id, pack_id, version_id
        )
    except skill_admin_service.SkillAdminNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return SkillOut(**item)


@router.put("/{pack_id}/status", response_model=SkillOut, summary="启停技能")
def set_skill_status(
    pack_id: int,
    payload: SkillStatusIn,
    db: Annotated[Session, Depends(get_db)],
    ctx: PermissionDep,
) -> SkillOut:
    _require_admin(ctx)
    try:
        item = skill_admin_service.set_enabled(
            db, ctx.tenant_id, pack_id, payload.enabled
        )
    except skill_admin_service.SkillAdminNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return SkillOut(**item)


@router.get(
    "/{pack_id}/role-grants",
    response_model=list[RoleGrantOut],
    summary="技能角色开放矩阵",
)
def list_role_grants(
    pack_id: int,
    db: Annotated[Session, Depends(get_db)],
    ctx: PermissionDep,
) -> list[RoleGrantOut]:
    _require_admin(ctx)
    try:
        skill_admin_service.get_pack_or_404(db, ctx.tenant_id, pack_id)
        rows = skill_admin_service.list_role_grants(db, ctx.tenant_id, pack_id)
    except skill_admin_service.SkillAdminNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return [RoleGrantOut(**row) for row in rows]


@router.post(
    "/{pack_id}/role-grants",
    response_model=RoleGrantOut,
    summary="开放技能给角色（幂等）",
)
def grant_role(
    pack_id: int,
    payload: RoleGrantIn,
    db: Annotated[Session, Depends(get_db)],
    ctx: PermissionDep,
) -> RoleGrantOut:
    _require_admin(ctx)
    try:
        skill_admin_service.get_pack_or_404(db, ctx.tenant_id, pack_id)
        item = skill_admin_service.grant_role(
            db, ctx.tenant_id, pack_id, payload.role_ref, actor_id=ctx.user_id
        )
    except skill_admin_service.SkillAdminNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except skill_admin_service.SkillRoleNotInDirectoryError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return RoleGrantOut(**item)


@router.delete(
    "/{pack_id}/role-grants",
    status_code=204,
    summary="撤回技能角色授权（幂等）",
)
def revoke_role(
    pack_id: int,
    db: Annotated[Session, Depends(get_db)],
    ctx: PermissionDep,
    role_ref: str = Query(..., min_length=1, max_length=128),
) -> None:
    _require_admin(ctx)
    try:
        skill_admin_service.get_pack_or_404(db, ctx.tenant_id, pack_id)
    except skill_admin_service.SkillAdminNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    skill_admin_service.revoke_role(db, ctx.tenant_id, pack_id, role_ref)
