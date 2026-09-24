"""组织与租户管理接口：钥匙包查询、组织树、租户/组织/归属的管理。

- `GET /org/context`：当前用户的钥匙包（前端请求头 X-Tenant-Id 的数据源）；
- `GET /org/units`：本租户的组织列表（可见范围选择器的数据源）；
- 管理接口（建租户 / 建组织 / 分配归属 / 用户归属租户）只对超级管理员开放。
"""
from typing import Annotated, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.deps import PermissionDep, get_current_active_user, get_current_superuser, get_db
from app.models.tenant import (
    DEFAULT_TENANT_ID,
    SCOPE_TYPE_VALUES,
    Tenant,
    UserOrgUnit,
    OrgUnit,
)
from app.models.user import User
from app.services import permission_service

router = APIRouter(prefix="/org", tags=["组织与租户"])


class OrgContextResponse(BaseModel):
    """当前用户的钥匙包快照。"""

    user_id: int
    tenant_id: int
    is_superuser: bool
    # 用户持有的组织钥匙（含祖先链），组织 id 集合
    org_scopes: list[int]
    visibility_choices: list[dict[str, str]]


class OrgUnitOut(BaseModel):
    id: int
    tenant_id: int
    unit_type: str
    name: str
    parent_id: Optional[int] = None

    class Config:
        from_attributes = True


class OrgUnitCreate(BaseModel):
    unit_type: str = Field(..., description="college/department/class/team")
    name: str = Field(..., min_length=1, max_length=128)
    parent_id: Optional[int] = Field(default=None, ge=1)


class TenantCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=128)


class TenantOut(BaseModel):
    id: int
    name: str
    is_default: bool

    class Config:
        from_attributes = True


class MemberAssign(BaseModel):
    user_id: int = Field(..., ge=1)
    org_unit_id: int = Field(..., ge=1)


class UserTenantAssign(BaseModel):
    user_id: int = Field(..., ge=1)
    tenant_id: int = Field(..., ge=1)


@router.get("/context", response_model=OrgContextResponse, summary="当前用户的钥匙包")
def get_org_context(ctx: PermissionDep) -> OrgContextResponse:
    """前端启动时拉一次：X-Tenant-Id 请求头的值与可见范围选择器的默认项都来自这里。"""
    return OrgContextResponse(
        user_id=ctx.user_id,
        tenant_id=ctx.tenant_id,
        is_superuser=ctx.is_superuser,
        org_scopes=sorted(ctx.org_scopes),
        visibility_choices=permission_service.visibility_choices(),
    )


@router.get("/units", response_model=list[OrgUnitOut], summary="本租户的组织列表")
def list_org_units(
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
    ctx: PermissionDep,
    unit_type: Optional[str] = Query(default=None, description="按类型过滤"),
) -> list[OrgUnitOut]:
    """平铺返回（带 parent_id 供前端组树）；只给本租户的组织。"""
    stmt = select(OrgUnit).where(OrgUnit.tenant_id == ctx.tenant_id)
    if unit_type:
        stmt = stmt.where(OrgUnit.unit_type == unit_type)
    units = db.scalars(stmt.order_by(OrgUnit.id.asc())).all()
    return [OrgUnitOut.model_validate(unit) for unit in units]


# ── 管理接口（超级管理员） ──────────────────────────────────────────────────


@router.get("/tenants", response_model=list[TenantOut], summary="租户列表（管理员）")
def list_tenants(
    _: Annotated[User, Depends(get_current_superuser)],
    db: Annotated[Session, Depends(get_db)],
) -> list[TenantOut]:
    return [TenantOut.model_validate(t) for t in db.scalars(select(Tenant)).all()]


@router.post("/tenants", response_model=TenantOut, status_code=201, summary="创建租户（管理员）")
def create_tenant(
    body: TenantCreate,
    _: Annotated[User, Depends(get_current_superuser)],
    db: Annotated[Session, Depends(get_db)],
) -> TenantOut:
    tenant = Tenant(name=body.name)
    db.add(tenant)
    db.commit()
    db.refresh(tenant)
    return TenantOut.model_validate(tenant)


@router.post("/units", response_model=OrgUnitOut, status_code=201, summary="创建组织（管理员）")
def create_org_unit(
    body: OrgUnitCreate,
    _: Annotated[User, Depends(get_current_superuser)],
    db: Annotated[Session, Depends(get_db)],
    ctx: PermissionDep,
) -> OrgUnitOut:
    if body.unit_type not in SCOPE_TYPE_VALUES or body.unit_type == "tenant":
        raise HTTPException(
            status_code=400,
            detail=f"组织类型必须是 college/department/class/team",
        )
    if body.parent_id:
        parent = db.get(OrgUnit, body.parent_id)
        if parent is None or parent.tenant_id != ctx.tenant_id:
            raise HTTPException(status_code=400, detail="上级组织不存在或不属于本租户")
    unit = OrgUnit(tenant_id=ctx.tenant_id, unit_type=body.unit_type,
                   name=body.name, parent_id=body.parent_id)
    db.add(unit)
    db.commit()
    db.refresh(unit)
    return OrgUnitOut.model_validate(unit)


@router.post("/members", status_code=201, summary="把用户加入组织（管理员）")
def assign_member(
    body: MemberAssign,
    _: Annotated[User, Depends(get_current_superuser)],
    db: Annotated[Session, Depends(get_db)],
    ctx: PermissionDep,
) -> dict:
    unit = db.get(OrgUnit, body.org_unit_id)
    if unit is None or unit.tenant_id != ctx.tenant_id:
        raise HTTPException(status_code=404, detail="组织不存在")
    existing = db.scalar(
        select(UserOrgUnit).where(
            UserOrgUnit.user_id == body.user_id,
            UserOrgUnit.org_unit_id == body.org_unit_id,
        )
    )
    if existing is None:
        db.add(UserOrgUnit(user_id=body.user_id, org_unit_id=body.org_unit_id))
        db.commit()
    return {"ok": True}


@router.delete("/members", status_code=204, summary="把用户移出组织（管理员）")
def remove_member(
    user_id: int = Query(..., ge=1),
    org_unit_id: int = Query(..., ge=1),
    _: Annotated[User, Depends(get_current_superuser)] = None,
    db: Annotated[Session, Depends(get_db)] = None,
) -> None:
    row = db.scalar(
        select(UserOrgUnit).where(
            UserOrgUnit.user_id == user_id,
            UserOrgUnit.org_unit_id == org_unit_id,
        )
    )
    if row is not None:
        db.delete(row)
        db.commit()


@router.post("/users/tenant", summary="分配用户所属租户（管理员）")
def assign_user_tenant(
    body: UserTenantAssign,
    _: Annotated[User, Depends(get_current_superuser)],
    db: Annotated[Session, Depends(get_db)],
) -> dict:
    user = db.get(User, body.user_id)
    if user is None:
        raise HTTPException(status_code=404, detail="用户不存在")
    if not db.get(Tenant, body.tenant_id):
        raise HTTPException(status_code=404, detail="租户不存在")
    user.tenant_id = body.tenant_id
    db.commit()
    return {"ok": True, "user_id": user.id, "tenant_id": user.tenant_id}
