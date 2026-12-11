"""学校专家接口（独立功能切片）。

列表 / 新增 / 详情 / 保存配置 / 启停 / 引用资源候选 / 角色开放。
仅学校管理员可用，按 tenant_id 隔离。
"""
from typing import Annotated, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.api.deps import PermissionDep, get_db
from app.models.school_expert import SchoolExpert
from app.services import expert_service, permission_service

router = APIRouter(prefix="/experts", tags=["学校专家"])


def _require_admin(ctx) -> None:
    if not permission_service.is_school_admin(ctx):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="仅学校管理员可管理专家"
        )


class ExpertCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=128)


class ExpertUpdate(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=128)
    description: Optional[str] = None
    instructions: Optional[str] = None
    #: 引用资源：只有 update_refs=true 时才整体覆盖（允许传 null 清空）
    skill_pack_id: Optional[int] = None
    knowledge_base_id: Optional[int] = None
    update_refs: bool = False


class ExpertStatusIn(BaseModel):
    enabled: bool


class RoleGrantIn(BaseModel):
    role_ref: str = Field(..., min_length=1, max_length=128)


class ExpertRefSkill(BaseModel):
    id: int
    name: str
    enabled: bool
    missing: bool = False


class ExpertRefKb(BaseModel):
    id: int
    name: str
    visibility: str = ""
    visibility_label: str = ""
    missing: bool = False


class ExpertOut(BaseModel):
    id: int
    name: str
    source: str
    description: str
    instructions: str
    enabled: bool
    reference_count: int
    skill: Optional[ExpertRefSkill] = None
    knowledge_base: Optional[ExpertRefKb] = None
    roles: list[str] = Field(default_factory=list)


class ReferenceOption(BaseModel):
    id: int
    name: str
    enabled: Optional[bool] = None
    visibility_label: Optional[str] = None
    version: Optional[str] = None
    import_label: Optional[str] = None
    status_label: Optional[str] = None
    org_label: Optional[str] = None
    doc_count: Optional[int] = None
    referenced: bool = False


class RoleGrantOut(BaseModel):
    ref: str
    name: str
    granted: bool
    missing: bool = False


def _get_or_404(db: Session, ctx, expert_id: int) -> SchoolExpert:
    record = expert_service.get_expert(db, ctx.tenant_id, expert_id)
    if record is None:
        raise HTTPException(status_code=404, detail="专家不存在")
    return record


def _serialize(db: Session, record: SchoolExpert) -> ExpertOut:
    roles = expert_service.granted_role_names_map(
        db, int(record.tenant_id), [int(record.id)]
    ).get(int(record.id), [])
    return ExpertOut(**expert_service.serialize(db, record, roles))


@router.get("", response_model=list[ExpertOut], summary="专家列表")
def list_experts(
    db: Annotated[Session, Depends(get_db)],
    ctx: PermissionDep,
    q: Optional[str] = Query(default=None, description="按专家名称搜索"),
) -> list[ExpertOut]:
    _require_admin(ctx)
    rows = expert_service.list_experts(db, ctx.tenant_id, q=q)
    roles_map = expert_service.granted_role_names_map(
        db, ctx.tenant_id, [int(row.id) for row in rows]
    )
    return [
        ExpertOut(
            **expert_service.serialize(
                db, row, roles_map.get(int(row.id), [])
            )
        )
        for row in rows
    ]


@router.post("", response_model=ExpertOut, status_code=201, summary="新增专家（仅名称）")
def create_expert(
    payload: ExpertCreate,
    db: Annotated[Session, Depends(get_db)],
    ctx: PermissionDep,
) -> ExpertOut:
    _require_admin(ctx)
    try:
        record = expert_service.create_expert(
            db, ctx.tenant_id, name=payload.name, created_by=ctx.user_id
        )
    except expert_service.ExpertValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return _serialize(db, record)


@router.get(
    "/references/skills",
    response_model=list[ReferenceOption],
    summary="可引用技能候选",
)
def list_skill_options(
    db: Annotated[Session, Depends(get_db)],
    ctx: PermissionDep,
    q: Optional[str] = Query(default=None),
    expert_id: Optional[int] = Query(default=None, description="用于标记已引用"),
) -> list[ReferenceOption]:
    _require_admin(ctx)
    record = _get_or_404(db, ctx, expert_id) if expert_id else None
    return [
        ReferenceOption(**item)
        for item in expert_service.list_skill_options(
            db,
            ctx.tenant_id,
            q=q,
            referenced_skill_id=record.skill_pack_id if record else None,
        )
    ]


@router.get(
    "/references/knowledge",
    response_model=list[ReferenceOption],
    summary="可引用知识库候选",
)
def list_kb_options(
    db: Annotated[Session, Depends(get_db)],
    ctx: PermissionDep,
    q: Optional[str] = Query(default=None),
    expert_id: Optional[int] = Query(default=None, description="用于标记已引用"),
) -> list[ReferenceOption]:
    _require_admin(ctx)
    record = _get_or_404(db, ctx, expert_id) if expert_id else None
    return [
        ReferenceOption(**item)
        for item in expert_service.list_kb_options(
            db,
            ctx,
            q=q,
            referenced_kb_id=record.knowledge_base_id if record else None,
        )
    ]


@router.get("/{expert_id}", response_model=ExpertOut, summary="专家详情")
def get_expert(
    expert_id: int,
    db: Annotated[Session, Depends(get_db)],
    ctx: PermissionDep,
) -> ExpertOut:
    _require_admin(ctx)
    return _serialize(db, _get_or_404(db, ctx, expert_id))


@router.put("/{expert_id}", response_model=ExpertOut, summary="保存专家配置")
def update_expert(
    expert_id: int,
    payload: ExpertUpdate,
    db: Annotated[Session, Depends(get_db)],
    ctx: PermissionDep,
) -> ExpertOut:
    _require_admin(ctx)
    record = _get_or_404(db, ctx, expert_id)
    try:
        record = expert_service.update_expert(
            db,
            ctx,
            record,
            name=payload.name,
            description=payload.description,
            instructions=payload.instructions,
            skill_pack_id=payload.skill_pack_id,
            knowledge_base_id=payload.knowledge_base_id,
            refs_provided=bool(payload.update_refs),
        )
    except expert_service.ExpertValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return _serialize(db, record)


@router.put("/{expert_id}/status", response_model=ExpertOut, summary="启停专家")
def set_expert_status(
    expert_id: int,
    payload: ExpertStatusIn,
    db: Annotated[Session, Depends(get_db)],
    ctx: PermissionDep,
) -> ExpertOut:
    _require_admin(ctx)
    record = _get_or_404(db, ctx, expert_id)
    record = expert_service.set_enabled(db, record, payload.enabled)
    return _serialize(db, record)


@router.get(
    "/{expert_id}/role-grants",
    response_model=list[RoleGrantOut],
    summary="专家角色开放矩阵",
)
def list_role_grants(
    expert_id: int,
    db: Annotated[Session, Depends(get_db)],
    ctx: PermissionDep,
) -> list[RoleGrantOut]:
    _require_admin(ctx)
    record = _get_or_404(db, ctx, expert_id)
    return [
        RoleGrantOut(**item)
        for item in expert_service.list_role_grants(
            db, ctx.tenant_id, int(record.id)
        )
    ]


@router.post(
    "/{expert_id}/role-grants",
    response_model=RoleGrantOut,
    summary="开放专家给角色（幂等）",
)
def grant_role(
    expert_id: int,
    payload: RoleGrantIn,
    db: Annotated[Session, Depends(get_db)],
    ctx: PermissionDep,
) -> RoleGrantOut:
    _require_admin(ctx)
    record = _get_or_404(db, ctx, expert_id)
    try:
        item = expert_service.grant_role(
            db, ctx.tenant_id, int(record.id), payload.role_ref, actor_id=ctx.user_id
        )
    except expert_service.ExpertRoleNotInDirectoryError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return RoleGrantOut(**item)


@router.delete(
    "/{expert_id}/role-grants",
    status_code=204,
    summary="撤回专家角色授权（幂等）",
)
def revoke_role(
    expert_id: int,
    db: Annotated[Session, Depends(get_db)],
    ctx: PermissionDep,
    role_ref: str = Query(..., min_length=1, max_length=128),
) -> None:
    _require_admin(ctx)
    record = _get_or_404(db, ctx, expert_id)
    expert_service.revoke_role(db, ctx.tenant_id, int(record.id), role_ref)
