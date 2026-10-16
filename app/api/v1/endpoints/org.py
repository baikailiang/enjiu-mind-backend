"""组织与租户管理接口：钥匙包查询、组织树、租户/组织/归属的管理。

- `GET /org/context`：当前用户的钥匙包（前端请求头 X-Tenant-Id 的数据源）；
- `GET /org/units`：本租户的组织列表（可见范围选择器的数据源）；
- 管理接口（建租户 / 建组织 / 分配归属 / 用户归属租户）只对超级管理员开放。
"""
from typing import Annotated, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.api.deps import (
    OrgAdminDep,
    PermissionDep,
    get_current_active_user,
    get_current_superuser,
    get_db,
)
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

#: 每个角色作用域允许承载的资源类型。用于建/改角色时校验权限不越域
#: （kb 域只能放 kb / document，org 域只能放 model）。
_SCOPE_RESOURCES: dict[str, tuple[str, ...]] = {
    permission_service.ROLE_SCOPE_KB: ("kb", "document"),
    permission_service.ROLE_SCOPE_ORG: ("model",),
}


def _scope_allowed_resources(scope: str) -> tuple[str, ...]:
    return _SCOPE_RESOURCES.get(scope, ())


class OrgContextResponse(BaseModel):
    """当前用户的钥匙包快照。"""

    # 字段名以 model_ 开头（model_permissions），与 pydantic 的保护命名空间撞车会刷
    # UserWarning；这里显式放开，字段名沿用业务叫法不改
    model_config = ConfigDict(protected_namespaces=())

    user_id: int
    tenant_id: int
    is_superuser: bool
    # 用户在本组织成员表里的角色（owner/admin/member；None=未加入成员表）。
    # 设置页据此决定渲染「组织管理」分区（超管或 owner/admin 可见）
    tenant_role: Optional[str] = None
    # 用户持有的组织钥匙（含祖先链），组织 id 集合
    org_scopes: list[int]
    # 用户对模型中心持有的权限码（model.read / create / update / delete）。
    # 模型是全局资源，判定轴是本组织角色，前端据此渲染侧边栏「模型中心」
    # 与页面内的新增 / 编辑 / 删除按钮
    model_permissions: list[str] = []
    visibility_choices: list[dict[str, str]]


class OrgUnitOut(BaseModel):
    id: int
    tenant_id: int
    unit_type: str
    name: str
    parent_id: Optional[int] = None
    #: **直接**归属的成员数（不含下级组织）。组织树上的徽标用它。
    #: 之所以在服务端算：前端逐节点拉成员是 N 次请求，而且树一展开就全要
    member_count: int = 0

    class Config:
        from_attributes = True


class OrgUnitCreate(BaseModel):
    unit_type: str = Field(..., description="college/department/class/team")
    name: str = Field(..., min_length=1, max_length=128)
    parent_id: Optional[int] = Field(default=None, ge=1)


class TenantCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=128)
    #: 备注：组织的用途 / 归属说明（如「继续教育学院 · 2026 级试点」）
    description: str = Field(default="", max_length=512)


class TenantOut(BaseModel):
    id: int
    name: str
    description: str = ""
    is_default: bool

    class Config:
        from_attributes = True


class MemberAssign(BaseModel):
    user_id: int = Field(..., ge=1)
    org_unit_id: int = Field(..., ge=1)


class UserTenantAssign(BaseModel):
    user_id: int = Field(..., ge=1)
    tenant_id: int = Field(..., ge=1)


class TenantMemberRoleUpdate(BaseModel):
    """设置成员在本组织的「模型角色」（org 域角色 code）。空 = 清除，回落默认映射。"""

    user_id: int = Field(..., ge=1)
    org_role_code: Optional[str] = Field(default=None, max_length=64)


@router.get("/context", response_model=OrgContextResponse, summary="当前用户的钥匙包")
def get_org_context(
    ctx: PermissionDep,
    db: Annotated[Session, Depends(get_db)],
) -> OrgContextResponse:
    """前端启动时拉一次：X-Tenant-Id 请求头的值与可见范围选择器的默认项都来自这里。"""
    return OrgContextResponse(
        user_id=ctx.user_id,
        tenant_id=ctx.tenant_id,
        is_superuser=ctx.is_superuser,
        tenant_role=ctx.tenant_role,
        org_scopes=sorted(ctx.org_scopes),
        model_permissions=sorted(permission_service.model_permissions_for(db, ctx)),
        visibility_choices=permission_service.visibility_choices(),
    )


@router.get("/units", response_model=list[OrgUnitOut], summary="本组织的组织列表")
def list_org_units(
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
    ctx: PermissionDep,
    unit_type: Optional[str] = Query(default=None, description="按类型过滤"),
) -> list[OrgUnitOut]:
    """平铺返回（带 parent_id 供前端组树）；只给本租户的组织。

    顺带把每个组织的**直接成员数**一次查出来（一条 group by，不在循环里查）。
    组织树上的徽标要靠它，逐节点拉成员会变成 N 次请求。
    """
    stmt = select(OrgUnit).where(OrgUnit.tenant_id == ctx.tenant_id)
    if unit_type:
        stmt = stmt.where(OrgUnit.unit_type == unit_type)
    units = db.scalars(stmt.order_by(OrgUnit.id.asc())).all()

    counts: dict[int, int] = {}
    if units:
        counts = {
            int(uid): int(n)
            for uid, n in db.execute(
                select(UserOrgUnit.org_unit_id, func.count())
                .where(UserOrgUnit.org_unit_id.in_([int(u.id) for u in units]))
                .group_by(UserOrgUnit.org_unit_id)
            ).all()
        }

    return [
        OrgUnitOut(
            id=int(unit.id),
            tenant_id=int(unit.tenant_id),
            unit_type=str(unit.unit_type),
            name=str(unit.name),
            parent_id=int(unit.parent_id) if unit.parent_id is not None else None,
            member_count=counts.get(int(unit.id), 0),
        )
        for unit in units
    ]


# ── 管理接口（超级管理员） ──────────────────────────────────────────────────


@router.get("/tenants", response_model=list[TenantOut], summary="组织列表（管理员）")
def list_tenants(
    _: Annotated[User, Depends(get_current_superuser)],
    db: Annotated[Session, Depends(get_db)],
) -> list[TenantOut]:
    return [TenantOut.model_validate(t) for t in db.scalars(select(Tenant)).all()]


@router.post("/tenants", response_model=TenantOut, status_code=201, summary="创建组织（管理员）")
def create_tenant(
    body: TenantCreate,
    _: Annotated[User, Depends(get_current_superuser)],
    db: Annotated[Session, Depends(get_db)],
) -> TenantOut:
    tenant = Tenant(name=body.name, description=body.description)
    db.add(tenant)
    db.commit()
    db.refresh(tenant)
    return TenantOut.model_validate(tenant)


@router.delete(
    "/tenants/{tenant_id}",
    status_code=204,
    summary="删除组织（管理员）",
)
def delete_tenant(
    tenant_id: int,
    user: Annotated[User, Depends(get_current_superuser)],
    db: Annotated[Session, Depends(get_db)],
) -> None:
    """删除一个组织（租户）。**仅平台超管可用，且不可恢复。**

    防误删：组织是所有业务数据的顶层隔离边界，任何下游数据存在都拒绝删除。
    清理完以下所有依赖后才能删：
    - 不能是默认组织（`is_default=True`）；
    - 不能还有成员（`users.tenant_id = ?`）；
    - 不能还有知识库（`knowledge_bases.tenant_id = ?`）；
    - 不能还有部门（`org_units.tenant_id = ?`）；
    - 不能还有工作流（`wf_workflows.tenant_id = ?`）；
    - 不能还有导入任务（`import_tasks.tenant_id = ?`）。
    """
    from app.models.knowledge import KnowledgeBase
    from app.models.workflow import WfWorkflow
    from app.models.import_task import KnowledgeImportTask

    tenant = db.get(Tenant, tenant_id)
    if tenant is None:
        raise HTTPException(status_code=404, detail="组织不存在")
    if tenant.is_default:
        raise HTTPException(status_code=400, detail="默认组织不能删除")

    # 6 个下游表的清理检查：任一非空即 409，提示条数让前端好展示
    blockers: list[str] = []

    member_count = db.scalar(
        select(func.count()).select_from(User).where(User.tenant_id == tenant_id)
    ) or 0
    if member_count > 0:
        blockers.append(f"还有 {member_count} 个成员")

    kb_count = db.scalar(
        select(func.count()).select_from(KnowledgeBase).where(KnowledgeBase.tenant_id == tenant_id)
    ) or 0
    if kb_count > 0:
        blockers.append(f"还有 {kb_count} 个知识库")

    unit_count = db.scalar(
        select(func.count()).select_from(OrgUnit).where(OrgUnit.tenant_id == tenant_id)
    ) or 0
    if unit_count > 0:
        blockers.append(f"还有 {unit_count} 个部门")

    wf_count = db.scalar(
        select(func.count()).select_from(WfWorkflow).where(WfWorkflow.tenant_id == tenant_id)
    ) or 0
    if wf_count > 0:
        blockers.append(f"还有 {wf_count} 个工作流")

    task_count = db.scalar(
        select(func.count())
        .select_from(KnowledgeImportTask)
        .where(KnowledgeImportTask.tenant_id == tenant_id)
    ) or 0
    if task_count > 0:
        blockers.append(f"还有 {task_count} 个导入任务")

    if blockers:
        raise HTTPException(
            status_code=409,
            detail=f"该组织还存在依赖数据，无法删除：{', '.join(blockers)}。请先清理所有成员、知识库、部门、工作流和导入任务。",
        )

    db.delete(tenant)
    db.commit()

    # 审计归属用被删组织的 id（审计记录需要 tenant_id，超管自己的 tenant_id
    # 通常是默认组织，但这次操作属于被删组织的生命周期，归属给它更合理）
    permission_service.record_audit(
        db,
        tenant_id=tenant_id,
        actor_id=user.id,
        action="delete_tenant",
        target=f"tenant:{tenant_id}",
        detail={"name": tenant.name, "is_default": tenant.is_default},
    )


@router.post("/units", response_model=OrgUnitOut, status_code=201, summary="创建组织（管理员）")
def create_org_unit(
    body: OrgUnitCreate,
    ctx: OrgAdminDep,
    db: Annotated[Session, Depends(get_db)],
) -> OrgUnitOut:
    if body.unit_type not in SCOPE_TYPE_VALUES or body.unit_type == "tenant":
        raise HTTPException(
            status_code=400,
            detail=f"组织类型必须是 college/department/class/team",
        )
    if body.parent_id:
        parent = db.get(OrgUnit, body.parent_id)
        if parent is None or parent.tenant_id != ctx.tenant_id:
            raise HTTPException(status_code=400, detail="上级组织不存在或不属于本组织")
    unit = OrgUnit(tenant_id=ctx.tenant_id, unit_type=body.unit_type,
                   name=body.name, parent_id=body.parent_id)
    db.add(unit)
    db.commit()
    db.refresh(unit)
    return OrgUnitOut.model_validate(unit)


@router.delete("/units/{unit_id}", status_code=204, summary="删除部门（管理员）")
def delete_org_unit(
    unit_id: int,
    ctx: OrgAdminDep,
    db: Annotated[Session, Depends(get_db)],
) -> None:
    """删除一个部门。

    为避免误删，有两种情况会**拒绝删除**（409）：
    - 还有**下级部门**（子部门必须先删，或者先把它们迁走）；
    - 还有**直接成员**（先把人移出这个部门，再删）。

    权限只给本租户的组织管理员 —— 别家组织的 unit_id 一律 404。
    """
    unit = db.get(OrgUnit, unit_id)
    if unit is None or unit.tenant_id != ctx.tenant_id:
        raise HTTPException(status_code=404, detail="部门不存在")

    # 1. 有没有下级部门？
    has_children = db.scalar(
        select(OrgUnit.id).where(OrgUnit.parent_id == unit_id).limit(1)
    )
    if has_children is not None:
        raise HTTPException(status_code=409, detail="该部门还有下级部门，请先删除或迁移")

    # 2. 有没有直接归属的成员？
    has_members = db.scalar(
        select(UserOrgUnit.id).where(UserOrgUnit.org_unit_id == unit_id).limit(1)
    )
    if has_members is not None:
        raise HTTPException(status_code=409, detail="该部门还有成员，请先移出后再删除")

    # 3. 真删：先清 user_org_units，再删 org_units（虽然后面已经判空了，但双保险）
    for row in db.scalars(
        select(UserOrgUnit).where(UserOrgUnit.org_unit_id == unit_id)
    ).all():
        db.delete(row)
    db.delete(unit)
    db.commit()

    permission_service.record_audit(
        db, tenant_id=ctx.tenant_id, actor_id=ctx.user_id,
        action="delete_org_unit", target=f"org_unit:{unit_id}",
        detail={"name": str(unit.name), "unit_type": str(unit.unit_type)},
    )


@router.post("/members", status_code=201, summary="把用户加入组织（管理员）")
def assign_member(
    body: MemberAssign,
    ctx: OrgAdminDep,
    db: Annotated[Session, Depends(get_db)],
) -> dict:
    unit = db.get(OrgUnit, body.org_unit_id)
    if unit is None or unit.tenant_id != ctx.tenant_id:
        raise HTTPException(status_code=404, detail="组织不存在")
    # 目标用户也必须属于本组织：原实现只校验了「组织归本租户」，没管「人是谁」，
    # 于是管理员能把别家组织的用户塞进自己的组织树 —— 该用户从此出现在本组织
    # 的组织架构/选人候选里（钥匙包也会多出这个部门的 scope 钥匙）。跨组织一律拒绝。
    member_user = db.get(User, body.user_id)
    if member_user is None:
        raise HTTPException(status_code=404, detail="用户不存在")
    if int(member_user.tenant_id or DEFAULT_TENANT_ID) != int(ctx.tenant_id):
        raise HTTPException(status_code=400, detail="不能把其他组织的用户加入本组织")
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
    ctx: OrgAdminDep = None,
    db: Annotated[Session, Depends(get_db)] = None,
) -> None:
    # 组织范围校验:组织管理员只能动本组织的成员归属。
    # 原实现只按 (user_id, org_unit_id) 删行不带租户检查 —— 权限收窄后必须补上,
    # 否则组织管理员可以拿别家组织的 unit_id 删别人的归属
    unit = db.get(OrgUnit, org_unit_id)
    if unit is None or unit.tenant_id != ctx.tenant_id:
        raise HTTPException(status_code=404, detail="组织不存在")
    row = db.scalar(
        select(UserOrgUnit).where(
            UserOrgUnit.user_id == user_id,
            UserOrgUnit.org_unit_id == org_unit_id,
        )
    )
    if row is not None:
        db.delete(row)
        db.commit()


@router.post("/users/tenant", summary="分配用户所属组织（管理员）")
def assign_user_tenant(
    body: UserTenantAssign,
    _: Annotated[User, Depends(get_current_superuser)],
    db: Annotated[Session, Depends(get_db)],
) -> dict:
    user = db.get(User, body.user_id)
    if user is None:
        raise HTTPException(status_code=404, detail="用户不存在")
    if not db.get(Tenant, body.tenant_id):
        raise HTTPException(status_code=404, detail="组织不存在")
    user.tenant_id = body.tenant_id
    db.commit()
    return {"ok": True, "user_id": user.id, "tenant_id": user.tenant_id}

# ── 角色与权限目录 ──────────────────────────────────────────────────────────
#
# 内置角色（tenant_id 为 NULL）只读，租户可以建自己的角色。
# 权限码用「资源.动作」的通用形式，不带任何行业词汇。


class RoleOut(BaseModel):
    id: int
    code: str
    name: str
    description: str
    is_builtin: bool
    #: 作用域：kb=知识库角色（只承载 kb.*），org=模型角色（只承载 model.*）
    scope: str = "kb"
    permissions: list[str] = Field(default_factory=list)
    #: 有多少条授权在用这个角色。界面靠它回答「这个角色能不能删」
    #: （delete_role 在还有授权时会拒），也顺带说明「改了权限会影响多少人」
    usage_count: int = 0


class RoleCreate(BaseModel):
    code: str = Field(..., min_length=2, max_length=64,
                      description="角色标识，同一租户内唯一")
    name: str = Field(..., min_length=1, max_length=64)
    description: str = Field(default="", max_length=255)
    #: 角色作用域，决定能承载哪类权限、在哪个入口被分配。默认 kb（知识库角色）
    scope: Literal["kb", "org"] = "kb"
    permissions: list[str] = Field(default_factory=list,
                                   description="权限码列表，取自 GET /org/permissions")


class RoleUpdate(BaseModel):
    """编辑自定义角色。字段全可选 —— 只改传了的那些。

    没有 `code`：角色标识是授权记录里的外键语义（`role_permissions` 按 id 关联，
    但人的认知按 code），改了会让「谁在用这个角色」变得难以解释，所以不允许改。
    """
    name: Optional[str] = Field(default=None, min_length=1, max_length=64)
    description: Optional[str] = Field(default=None, max_length=255)
    permissions: Optional[list[str]] = Field(
        default=None, description="整份覆盖，不是增量；空数组表示清空权限"
    )


class PermissionOut(BaseModel):
    code: str
    resource: str
    action: str
    description: str


@router.get("/permissions", response_model=list[PermissionOut], summary="权限目录")
def list_permissions(
    _: Annotated[User, Depends(get_current_active_user)],
    db: Annotated[Session, Depends(get_db)],
    scope: Optional[str] = Query(
        default=None, description="按作用域过滤：kb（含 document）/ org（model）"
    ),
) -> list[PermissionOut]:
    """系统里一共有哪些权限。前端做「角色 → 权限」勾选矩阵的数据源。

    `scope=kb` → 只回 kb / document 资源；`scope=org` → 只回 model 资源；
    不传 → 全部。
    """
    from app.models.tenant import Permission

    stmt = select(Permission)
    if scope == permission_service.ROLE_SCOPE_KB:
        stmt = stmt.where(Permission.resource.in_(("kb", "document")))
    elif scope == permission_service.ROLE_SCOPE_ORG:
        stmt = stmt.where(Permission.resource == "model")

    return [
        PermissionOut(code=p.code, resource=p.resource, action=p.action,
                      description=p.description)
        for p in db.scalars(stmt.order_by(Permission.resource, Permission.action)).all()
    ]


@router.get("/roles", response_model=list[RoleOut], summary="角色列表（内置 + 本组织）")
def list_roles(
    ctx: PermissionDep,
    _: Annotated[User, Depends(get_current_active_user)],
    db: Annotated[Session, Depends(get_db)],
    scope: Optional[str] = Query(
        default=None, description="按作用域过滤：kb / org；不传返回全部"
    ),
) -> list[RoleOut]:
    """内置角色（所有租户共用）+ 本租户自定义的角色。可按作用域过滤。"""
    from app.models.tenant import Grant, Role, RolePermission

    conds = [or_(Role.tenant_id.is_(None), Role.tenant_id == ctx.tenant_id)]
    if scope:
        conds.append(Role.scope == scope)
    rows = db.scalars(
        select(Role).where(*conds).order_by(Role.tenant_id.isnot(None), Role.id)
    ).all()
    perms_by_role: dict[int, list[str]] = {}
    for rp in db.scalars(select(RolePermission)).all():
        perms_by_role.setdefault(int(rp.role_id), []).append(str(rp.permission_code))

    # 使用人数：一条 group by 拿全，别在循环里查（角色少但授权可能很多）
    usage_by_role: dict[int, int] = {
        int(rid): int(n)
        for rid, n in db.execute(
            select(Grant.role_id, func.count()).group_by(Grant.role_id)
        ).all()
    }

    return [
        RoleOut(
            id=int(r.id), code=str(r.code), name=str(r.name),
            description=str(r.description or ""), is_builtin=bool(r.is_builtin),
            scope=str(getattr(r, "scope", "kb") or "kb"),
            permissions=sorted(perms_by_role.get(int(r.id), [])),
            usage_count=usage_by_role.get(int(r.id), 0),
        )
        for r in rows
    ]


@router.post("/roles", response_model=RoleOut, status_code=201,
             summary="创建自定义角色（管理员）")
def create_role(
    body: RoleCreate,
    ctx: OrgAdminDep,
    db: Annotated[Session, Depends(get_db)],
) -> RoleOut:
    """建一个本租户专属的角色。

    角色码不能和**内置角色**重名 —— 否则授权时无法区分用的是哪一个。
    """
    from app.models.tenant import Permission, Role, RolePermission

    taken = db.scalar(select(Role).where(Role.code == body.code))
    if taken is not None:
        raise HTTPException(status_code=409, detail=f"角色标识「{body.code}」已被占用")
    perms_by_code = {p.code: str(p.resource) for p in db.scalars(select(Permission)).all()}
    unknown = [c for c in body.permissions if c not in perms_by_code]
    if unknown:
        raise HTTPException(status_code=400,
                            detail=f"未知的权限码：{'、'.join(unknown)}")
    allowed = _scope_allowed_resources(body.scope)
    out_of_scope = [c for c in body.permissions if perms_by_code.get(c) not in allowed]
    if out_of_scope:
        raise HTTPException(
            status_code=400,
            detail=f"以下权限不属于该角色作用域（{body.scope}）：{'、'.join(out_of_scope)}",
        )

    role = Role(tenant_id=ctx.tenant_id, code=body.code, name=body.name,
                description=body.description, is_builtin=False, scope=body.scope)
    db.add(role)
    db.commit()
    db.refresh(role)
    for code in set(body.permissions):
        db.add(RolePermission(role_id=int(role.id), permission_code=code))
    db.commit()

    permission_service.record_audit(
        db, tenant_id=ctx.tenant_id, actor_id=ctx.user_id, action="create_role",
        target=f"role:{role.id}", detail={"code": body.code, "scope": body.scope,
                                          "permissions": sorted(set(body.permissions))},
    )
    return RoleOut(id=int(role.id), code=str(role.code), name=str(role.name),
                   description=str(role.description or ""), is_builtin=False,
                   scope=str(role.scope), permissions=sorted(set(body.permissions)))


@router.patch("/roles/{role_id}", response_model=RoleOut, summary="编辑自定义角色（管理员）")
def update_role(
    role_id: int,
    body: RoleUpdate,
    ctx: OrgAdminDep,
    db: Annotated[Session, Depends(get_db)],
) -> RoleOut:
    """改名称/说明/权限。**只能改本租户自定义的角色** —— 内置角色是权限判定的兜底
    （`_BUILTIN_ROLE_PERMISSIONS`），改坏了 owner 会一起失去权限。

    权限是**整份覆盖**而不是增量：界面上的勾选矩阵提交的就是完整集合，
    增量语义反而容易和「取消勾选」混淆。
    """
    from app.models.tenant import Permission, Role, RolePermission

    role = db.get(Role, role_id)
    if role is None:
        raise HTTPException(status_code=404, detail="角色不存在")
    # 顺序有讲究：内置角色的 tenant_id 是 NULL，如果先判租户就会撞成 404，
    # 「内置不可改」这条判断永远走不到，报错信息也会误导
    if role.is_builtin:
        raise HTTPException(status_code=400, detail="内置角色不可修改")
    if role.tenant_id != ctx.tenant_id:
        raise HTTPException(status_code=404, detail="角色不存在或不可修改")

    if body.name is not None:
        role.name = body.name
    if body.description is not None:
        role.description = body.description
    db.add(role)
    db.commit()

    if body.permissions is not None:
        role_scope = str(getattr(role, "scope", "kb") or "kb")
        perms_by_code = {p.code: str(p.resource)
                         for p in db.scalars(select(Permission)).all()}
        unknown = [c for c in body.permissions if c not in perms_by_code]
        if unknown:
            raise HTTPException(status_code=400, detail=f"未知的权限码：{'、'.join(unknown)}")
        allowed = _scope_allowed_resources(role_scope)
        out_of_scope = [c for c in body.permissions
                        if perms_by_code.get(c) not in allowed]
        if out_of_scope:
            raise HTTPException(
                status_code=400,
                detail=f"以下权限不属于该角色作用域（{role_scope}）：{'、'.join(out_of_scope)}",
            )
        # 先清后插：整份覆盖
        for rp in db.scalars(
            select(RolePermission).where(RolePermission.role_id == role_id)
        ).all():
            db.delete(rp)
        db.commit()
        for code in set(body.permissions):
            db.add(RolePermission(role_id=role_id, permission_code=code))
        db.commit()

    permission_service.record_audit(
        db, tenant_id=ctx.tenant_id, actor_id=ctx.user_id, action="update_role",
        target=f"role:{role_id}",
        detail={
            "code": str(role.code),
            "permissions": sorted(set(body.permissions)) if body.permissions is not None else None,
        },
    )

    codes = sorted(
        str(rp.permission_code)
        for rp in db.scalars(
            select(RolePermission).where(RolePermission.role_id == role_id)
        ).all()
    )
    return RoleOut(
        id=int(role.id), code=str(role.code), name=str(role.name),
        description=str(role.description or ""), is_builtin=False,
        scope=str(getattr(role, "scope", "kb") or "kb"),
        permissions=codes,
    )


@router.delete("/roles/{role_id}", status_code=204, summary="删除自定义角色（管理员）")
def delete_role(
    role_id: int,
    ctx: OrgAdminDep,
    db: Annotated[Session, Depends(get_db)],
) -> None:
    """只能删本租户自定义的角色；内置角色删不了。"""
    from app.models.tenant import Grant, KbMember, Role, RolePermission

    role = db.get(Role, role_id)
    if role is None or role.tenant_id != ctx.tenant_id:
        raise HTTPException(status_code=404, detail="角色不存在或不可删除")
    # 还有授权在用这个角色：先拒绝，避免出现「指向不存在角色」的授权行。
    # 两张表都要查 —— grants 按 role_id 关联，而 kb_members 是**按角色 code**
    # 存的字符串（没有外键），只查 grants 会漏掉知识库成员那头，删完之后
    # 那些成员的角色 code 就成了孤儿，权限静默变空。
    in_use = db.scalar(select(Grant).where(Grant.role_id == role_id))
    if in_use is None:
        in_use = db.scalar(select(KbMember).where(KbMember.role == str(role.code)))
    if in_use is not None:
        raise HTTPException(status_code=409, detail="还有授权在用这个角色，先解除再删")

    for rp in db.scalars(select(RolePermission).where(
            RolePermission.role_id == role_id)).all():
        db.delete(rp)
    db.delete(role)
    db.commit()
    permission_service.record_audit(
        db, tenant_id=ctx.tenant_id, actor_id=ctx.user_id, action="delete_role",
        target=f"role:{role_id}", detail={"code": str(role.code)},
    )

@router.get("/units/{unit_id}/members", summary="某组织的成员列表")
def list_unit_members(
    unit_id: int,
    ctx: OrgAdminDep,
    db: Annotated[Session, Depends(get_db)],
) -> list[dict]:
    """这个组织下**直接归属**的成员（不含下级组织的）。

    原来的接口只能「加/删成员」，但**没有查询** —— 界面上就看不到
    「谁在这个部门里」，只能盲加。这个端点补上那一半。
    """
    unit = db.get(OrgUnit, unit_id)
    if unit is None or unit.tenant_id != ctx.tenant_id:
        raise HTTPException(status_code=404, detail="组织不存在")
    rows = db.execute(
        select(UserOrgUnit.user_id, User.username)
        .join(User, User.id == UserOrgUnit.user_id)
        .where(UserOrgUnit.org_unit_id == unit_id)
        .order_by(UserOrgUnit.user_id)
    ).all()
    return [{"user_id": int(uid), "username": str(name)} for uid, name in rows]


@router.get("/tenant-members", summary="本组织的成员名单（选人候选）")
def list_org_tenant_members(
    _: Annotated[User, Depends(get_current_active_user)],
    db: Annotated[Session, Depends(get_db)],
    ctx: PermissionDep,
) -> list[dict]:
    """组织架构 / 知识库成员的**选人候选**数据源：本组织成员名单。

    数据源是 `tenant_members`（Tenant.id 体系，成员管理建人时写入的权威表），
    **不是**工作流模块的 `wf_tenant_members`（那是 WfTenant.id 体系下的
    工作空间表）—— 两张表拆分后，选人候选若还读旧表，
    新建的成员永远不出现在下拉里（「没有可添加的成员」就是这么来的）。
    只返回本组织的 username / user_id，不跨组织泄露。
    """
    from app.models.tenant import TenantMember

    rows = db.execute(
        select(TenantMember, User)
        .join(User, User.id == TenantMember.user_id)
        .where(TenantMember.tenant_id == ctx.tenant_id)
        .order_by(TenantMember.id)
    ).all()
    return [
        {
            "id": int(m.id),
            "user_id": int(u.id),
            "username": str(u.username),
            "role": str(m.role),
            "org_role_code": m.org_role_code,
            "created_at": m.created_at.isoformat() if m.created_at else None,
        }
        for m, u in rows
    ]


@router.patch("/tenant-members", summary="设置成员的模型（组织域）角色（管理员）")
def set_tenant_member_org_role(
    body: TenantMemberRoleUpdate,
    ctx: OrgAdminDep,
    db: Annotated[Session, Depends(get_db)],
) -> dict:
    """给本组织成员指定「模型角色」（org 域角色的 code）。

    - `org_role_code` 为空 → 清除，模型权限回落 `tenant_role` 硬编码映射；
    - 非空 → 必须是存在且 `scope='org'` 的角色（内置或本租户自定义），否则 400；
    - 目标用户不在本组织成员表 → 404（跨组织一律看不到）。
    """
    from app.models.tenant import Role, TenantMember

    code = (body.org_role_code or "").strip()
    if code:
        role = db.scalar(
            select(Role).where(
                Role.code == code,
                Role.scope == permission_service.ROLE_SCOPE_ORG,
                or_(Role.tenant_id.is_(None), Role.tenant_id == ctx.tenant_id),
            )
        )
        if role is None:
            raise HTTPException(status_code=400, detail="模型角色不存在或不属于本组织")

    member = db.scalar(
        select(TenantMember).where(
            TenantMember.user_id == body.user_id,
            TenantMember.tenant_id == ctx.tenant_id,
        )
    )
    if member is None:
        raise HTTPException(status_code=404, detail="该用户不在本组织成员名单中")

    member.org_role_code = code or None
    db.commit()
    permission_service.record_audit(
        db, tenant_id=ctx.tenant_id, actor_id=ctx.user_id,
        action="set_org_role", target=f"tenant_member:{body.user_id}",
        detail={"org_role_code": member.org_role_code},
    )
    return {"ok": True, "user_id": int(body.user_id),
            "org_role_code": member.org_role_code}

@router.get("/permission-audit", summary="权限变更审计（管理员）")
def list_permission_audit(
    ctx: OrgAdminDep,
    db: Annotated[Session, Depends(get_db)],
    action: Annotated[Optional[str], Query(description="按动作过滤：grant/revoke/…")] = None,
    actor_id: Annotated[Optional[int], Query(ge=1, description="按操作者过滤")] = None,
    target: Annotated[Optional[str], Query(description="按对象模糊过滤，如 user:3")] = None,
    since: Annotated[
        Optional[str], Query(description="起始时间，ISO8601 或 YYYY-MM-DD，含当天")
    ] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> dict:
    """权限变更留痕：谁、什么时候、给谁、做了什么。

    **只写不读等于没有审计** —— 之前 record_audit 已经在写，
    但没有接口看，出事时翻不到。这个端点补上读取侧。

    按 `created_at` 倒序（最新的在前），支持按动作/操作者/对象/时间过滤。
    """
    import json as _json
    from datetime import datetime, time

    from app.models.tenant import PermissionAudit

    conditions = [PermissionAudit.tenant_id == ctx.tenant_id]
    if action:
        conditions.append(PermissionAudit.action == action)
    if actor_id is not None:
        conditions.append(PermissionAudit.actor_id == actor_id)
    # 模糊匹配：界面上的搜索框允许只输「user:3」或「role:5」这类片段
    if target and target.strip():
        conditions.append(PermissionAudit.target.like(f"%{target.strip()}%"))
    if since and since.strip():
        raw = since.strip()
        try:
            # 只给日期时按当天 00:00 起算 —— 用户选「近 7 天」时直觉是含今天的
            start = datetime.fromisoformat(raw) if "T" in raw else datetime.combine(
                datetime.fromisoformat(raw).date(), time.min
            )
        except ValueError:
            raise HTTPException(status_code=400, detail=f"since 不是合法时间：{raw}")
        conditions.append(PermissionAudit.created_at >= start)

    total = db.scalar(
        select(func.count()).select_from(PermissionAudit).where(*conditions)
    ) or 0
    rows = db.scalars(
        select(PermissionAudit)
        .where(*conditions)
        .order_by(PermissionAudit.created_at.desc(), PermissionAudit.id.desc())
        .limit(limit)
        .offset(offset)
    ).all()

    # 操作者用户名：列表页只显示 id 没法看，这里一次性查出来（不在循环里查，避免 N+1）
    actor_ids = {int(r.actor_id) for r in rows}
    name_by_id: dict[int, str] = {}
    if actor_ids:
        for uid, uname in db.execute(
            select(User.id, User.username).where(User.id.in_(actor_ids))
        ).all():
            name_by_id[int(uid)] = str(uname)

    items = []
    for r in rows:
        try:
            detail = _json.loads(str(r.detail or "{}"))
        except (TypeError, ValueError):
            # 明细解析失败不该让整页打不开 —— 原样带回去，前端自己决定怎么显示
            detail = {"_raw": str(r.detail or "")}
        actor = int(r.actor_id)
        items.append({
            "id": int(r.id),
            "actor_id": actor,
            # 用户被删了就退回 id，不让列表出现空名字
            "actor_name": name_by_id.get(actor, f"用户 {actor}"),
            "action": str(r.action),
            "target": str(r.target or ""),
            "detail": detail,
            "created_at": r.created_at.isoformat() if r.created_at else None,
        })
    return {"items": items, "total": int(total)}
