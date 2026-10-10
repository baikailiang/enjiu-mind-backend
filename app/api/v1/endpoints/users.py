"""
用户管理接口。

**这是「成员从哪来」这条链路的起点。** 项目里没有任何自注册入口 ——
`users` 表最初只有初始化脚本（`python -m app.db.init_db`）建的 `admin` 一个人。
没有这一组接口，组织管理 / 知识库成员管理里的选人下拉永远是空的。

两条设计约定：

1. **「归属组织」一次写两处。** 本项目里「一个人属于哪个组织」有两套记录：
   `users.tenant_id`（后端权限判定读它）和 `tenant_members`（组织内成员自治权，设置页
   选人下拉、权限判定都读它）。只写一边就会出现「界面选不到人」或「选到了却被后端拒绝」。
   所以建人 / 改组织两个都写 —— 具体逻辑收在 `user_service` 里，不散落在接口层。

2. **软删除（从系统移除）。** 物理删用户前必须先把他从所有引用里清理掉：
   `user_org_units` / `kb_members` / `tenant_members` 删掉、`grants`（subject_type='user'）
   删掉、`knowledge.owner_id` **转交**给本组织所有者（`grants.granted_by` 用哨兵值 0
   兜底，它定义为 NOT NULL）。`owner_id` 不能置空 —— 置空会把该库对所有人锁死，
   连加成员自救都做不到（见 `_kb_owner_successor`）。
   审计记录 `permission_audit` 保留不动（历史真实性优先）。

写接口全部限超级管理员，关键变更写 `permission_audit`。
"""
from typing import Annotated, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.api.deps import (
    OrgAdminDep,
    PermissionDep,
    get_current_active_user,
    get_current_superuser,
    get_db,
)
from app.models.tenant import Tenant, TenantMember
from app.models.user import User
from app.schemas.user import User as UserSchema
from app.schemas.user import UserAdminOut, UserCreate, UserUpdate
from app.services import permission_service, user_service

router = APIRouter(prefix="/users", tags=["用户管理"])

#: 存量用户与未分配用户的租户兜底值。必须与 `permission_service` 读取侧的兜底一致，
#: 否则界面上显示的租户会和后端实际判定的租户对不上
DEFAULT_TENANT_ID = 1


def _effective_tenant_of(user: User) -> int:
    """与权限判定同一口径：NULL 归默认租户。组织管理员的范围过滤用它。"""
    return int(user.tenant_id) if user.tenant_id is not None else DEFAULT_TENANT_ID


def _assert_target_in_scope(ctx, user: User) -> None:
    """组织管理员只能操作**本组织且非超管**的目标；超管不受限。

    统一在读取 / 修改 / 详情三处调用，边界只有这一个出处。
    """
    if ctx.is_superuser:
        return
    if user.is_superuser:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="无权操作超级管理员账号"
        )
    if _effective_tenant_of(user) != ctx.tenant_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="该成员不在你的组织内"
        )


def _kb_owner_successor(
    db: Session, *, tenant_id: int, actor_id: int, exclude_user_id: int
) -> int:
    """删除成员时，他名下知识库的接手人。**永远返回一个真实用户 id，不返回空。**

    顺序：本组织所有者（`tenant_members.role='owner'`，取 id 最小的那个）→
    执行删除的管理员。

    为什么优先给组织所有者：知识库的所有权语义是「谁建的库谁说了算」，
    建库人离开后把它交给组织的负责人，比交给「恰好点了删除的那个管理员」
    更稳定、也更好追责。两者都会写进 `permission_audit`。

    为什么兜底给执行人：这个端点由组织管理员守卫（`OrgAdminDep`），执行人一定
    是组织所有者 / 管理员或平台超管，所以兜底值必然存在 —— 这一步保证
    `knowledge_bases.owner_id` 不会被写成 NULL（写 NULL 就等于把库锁死）。
    """
    owner_id = db.scalar(
        select(TenantMember.user_id)
        .where(
            TenantMember.tenant_id == tenant_id,
            TenantMember.role == "owner",
            # 被删的人可能正是组织所有者：第一步已经清掉他的成员行，这里再显式排除
            TenantMember.user_id != exclude_user_id,
        )
        .order_by(TenantMember.user_id)
        .limit(1)
    )
    return int(owner_id) if owner_id is not None else int(actor_id)


def _admin_query():
    """用户 + 租户名 + 租户内角色 的一条查询。

    join 条件用 `coalesce(users.tenant_id, 1)` 而不是直接 `users.tenant_id`：
    存量用户的 tenant_id 是 NULL，而读取侧（`resolve_permission_context`）
    会把它兜底成默认租户。这里用同一套算法，界面才能如实反映后端的判定结果。

    成员表的 join 也带上租户条件，避免一个用户在多租户有记录时被 join 成多行。
    """
    effective_tenant = func.coalesce(User.tenant_id, DEFAULT_TENANT_ID)
    return (
        select(User, Tenant.name, TenantMember.role, TenantMember.org_role_code)
        .outerjoin(Tenant, Tenant.id == effective_tenant)
        .outerjoin(
            TenantMember,
            (TenantMember.user_id == User.id)
            & (TenantMember.tenant_id == effective_tenant),
        )
    )


def _rows_to_out(rows) -> List[UserAdminOut]:
    items: List[UserAdminOut] = []
    for user, tenant_name, tenant_role, org_role_code in rows:
        item = UserAdminOut.model_validate(user)
        # tenant_name / tenant_role / org_role_code 不是 users 表的列，是 join 查出来的，手动填
        item.tenant_name = tenant_name
        item.tenant_role = tenant_role
        item.org_role_code = org_role_code
        items.append(item)
    return items


def _load_one(db: Session, user_id: int) -> UserAdminOut:
    rows = db.execute(_admin_query().where(User.id == user_id)).all()
    if not rows:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="用户不存在")
    return _rows_to_out(rows)[0]


@router.get("", response_model=List[UserAdminOut], summary="成员列表（管理员）")
def list_users(
    db: Annotated[Session, Depends(get_db)],
    ctx: OrgAdminDep,
    skip: int = Query(default=0, ge=0),
    limit: int = Query(default=50, ge=1, le=200),
    q: Optional[str] = Query(default=None, description="按用户名模糊搜索"),
) -> List[UserAdminOut]:
    """成员列表，带组织名与组织内角色。

    平台超管看全部（跨组织分配归属要用）；**组织管理员只看本组织成员** ——
    这是 P1 权限下放后最关键的一处收口，漏了就是横向越权。
    """
    stmt = _admin_query().order_by(User.id.asc())
    if not ctx.is_superuser:
        effective_tenant = func.coalesce(User.tenant_id, DEFAULT_TENANT_ID)
        stmt = stmt.where(effective_tenant == ctx.tenant_id)
    if q and q.strip():
        stmt = stmt.where(User.username.like(f"%{q.strip()}%"))
    return _rows_to_out(db.execute(stmt.offset(skip).limit(limit)).all())


@router.post(
    "",
    response_model=UserAdminOut,
    status_code=status.HTTP_201_CREATED,
    summary="新建成员（管理员）",
)
def create_user(
    body: UserCreate,
    ctx: OrgAdminDep,
    db: Annotated[Session, Depends(get_db)],
) -> UserAdminOut:
    """新建成员。

    平台超管：可选归属组织。
    组织管理员：**强制建进自己所在的组织**、角色只能选成员或管理员（owner 只能
    由平台侧授予）。超级管理员由初始化脚本指定，界面与接口都不再授予。
    """
    if body.is_superuser:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="超级管理员由平台初始化指定，不能通过界面创建",
        )
    if not ctx.is_superuser:
        # 组织管理员建人只能给「成员」角色 —— 授予「管理员/所有者」是平台动作，
        # 否则邀请者可以造出和自己同级的账号，把组织管出去
        if body.tenant_role in ("owner", "admin"):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="组织管理员新建的成员只能是「成员」角色",
            )
        body.tenant_id = ctx.tenant_id
        body.tenant_role = "member"

    if user_service.get_by_username(db, body.username):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"用户名「{body.username}」已存在",
        )
    if body.tenant_id is not None and db.get(Tenant, body.tenant_id) is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="组织不存在")

    user = user_service.create(db, user_in=body)

    # 查一下组织名，审计里显示名称比 #id 好读
    tenant_name = None
    if user.tenant_id is not None:
        t = db.get(Tenant, user.tenant_id)
        tenant_name = t.name if t else None

    permission_service.record_audit(
        db,
        tenant_id=ctx.tenant_id,
        actor_id=ctx.user_id,
        action="create_user",
        target=f"user:{user.id}",
        detail={
            "username": user.username,
            "tenant_id": user.tenant_id,
            "tenant_name": tenant_name,
            "is_superuser": user.is_superuser,
        },
    )
    return _load_one(db, user.id)


# ⚠️ `/me` 必须声明在 `/{user_id}` 之前。两者都是 PATCH，反过来的话
# 「me」会被当成 user_id 去解析，直接 422。
@router.patch("/me", response_model=UserSchema, summary="修改自己的基础信息")
def update_me(
    user_in: UserUpdate,
    db: Annotated[Session, Depends(get_db)],
    current_user: Annotated[User, Depends(get_current_active_user)],
) -> UserSchema:
    """改自己的密码。

    用 `model_fields_set` 而不是 `xxx is not None` 来判断「有没有碰这些字段」：
    显式传 `null` 时前者能识别出来、后者会漏过去（然后写库报非空约束）。
    """
    forbidden = user_in.model_fields_set & {"is_active", "is_superuser", "tenant_id"}
    if forbidden:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"无权修改自身字段：{', '.join(sorted(forbidden))}",
        )
    user = user_service.update(db, db_user=current_user, user_in=user_in)
    return UserSchema.model_validate(user)


@router.get(
    "/{user_id}/access",
    summary="某成员的组织归属与知识库授权（管理员）",
)
def get_user_access(
    user_id: int,
    ctx: OrgAdminDep,
    db: Annotated[Session, Depends(get_db)],
) -> dict:
    """给「成员详情抽屉」用：一次把这个人**散落在三个页面的信息**收齐。

    为什么要合成一个端点：这三块数据分别属于组织管理、知识库成员、审计三个页面，
    抽屉里要同时展示。分成三个请求不但多两次往返，还会出现「一部分加载好了、
    另一部分还在转」的半截状态。组织管理员只能看本组织成员的详情。
    """
    import json as _json

    from app.models.knowledge import KnowledgeBase
    from app.models.tenant import KbMember, OrgUnit, PermissionAudit, UserOrgUnit

    user = user_service.get_by_id(db, user_id)
    if user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="用户不存在")
    _assert_target_in_scope(ctx, user)

    # 所属组织：沿 parent 链向上追溯是后端的判定逻辑，这里只如实列出「登记在哪几个组织」
    org_rows = db.execute(
        select(OrgUnit.id, OrgUnit.name, OrgUnit.unit_type)
        .join(UserOrgUnit, UserOrgUnit.org_unit_id == OrgUnit.id)
        .where(UserOrgUnit.user_id == user_id)
        .order_by(OrgUnit.id)
    ).all()
    orgs = [
        {"id": int(oid), "name": str(name), "unit_type": str(utype)}
        for oid, name, utype in org_rows
    ]

    # 知识库授权：kb_members 是主写入路径（grants 是过渡期的双写目标），
    # 所以这里读 kb_members，读到的就是当前实际生效的授权
    grant_rows = db.execute(
        select(KnowledgeBase.id, KnowledgeBase.name, KbMember.role)
        .join(KbMember, KbMember.kb_id == KnowledgeBase.id)
        .where(KbMember.user_id == user_id, KnowledgeBase.is_deleted.is_(False))
        .order_by(KnowledgeBase.id)
    ).all()
    kb_grants = [
        {"kb_id": int(kid), "name": str(name), "role": str(role)}
        for kid, name, role in grant_rows
    ]

    # 自己建的库：owner 不在 kb_members 里登记（后端判定时 owner 天然是管理员），
    # 界面上要单独标出来，否则「他明明能管这个库，为什么授权列表里没有」说不通
    owned = db.execute(
        select(KnowledgeBase.id, KnowledgeBase.name)
        .where(KnowledgeBase.owner_id == user_id, KnowledgeBase.is_deleted.is_(False))
        .order_by(KnowledgeBase.id)
    ).all()

    audit_rows = db.scalars(
        select(PermissionAudit)
        .where(PermissionAudit.target == f"user:{user_id}")
        .order_by(PermissionAudit.created_at.desc(), PermissionAudit.id.desc())
        .limit(10)
    ).all()
    recent_audit = []
    for row in audit_rows:
        try:
            detail = _json.loads(str(row.detail or "{}"))
        except (TypeError, ValueError):
            detail = {"_raw": str(row.detail or "")}
        recent_audit.append({
            "id": int(row.id),
            "action": str(row.action),
            "detail": detail,
            "created_at": row.created_at.isoformat() if row.created_at else None,
        })

    return {
        "orgs": orgs,
        "kb_grants": kb_grants,
        "owned_kbs": [{"kb_id": int(kid), "name": str(name)} for kid, name in owned],
        "recent_audit": recent_audit,
    }


@router.get("/{user_id}", response_model=UserAdminOut, summary="按 ID 获取成员（管理员）")
def get_user(
    user_id: int,
    ctx: OrgAdminDep,
    db: Annotated[Session, Depends(get_db)],
) -> UserAdminOut:
    user = user_service.get_by_id(db, user_id)
    if user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="用户不存在")
    _assert_target_in_scope(ctx, user)
    return _load_one(db, user_id)


@router.patch("/{user_id}", response_model=UserAdminOut, summary="修改成员（管理员）")
def update_user(
    user_id: int,
    body: UserUpdate,
    ctx: OrgAdminDep,
    db: Annotated[Session, Depends(get_db)],
) -> UserAdminOut:
    """改别人的状态 / 超管标记 / 归属组织 / 重置密码。

    平台超管不受限（也是「把 admin 之外的人变成超管」的唯一口子）；
    组织管理员只能改**本组织且非超管**的目标，且调归属组织（tenant_id）、
    超管标记（is_superuser）两个字段对组织管理员关闭 —— 那是平台运营动作。
    """
    user = user_service.get_by_id(db, user_id)
    if user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="用户不存在")
    _assert_target_in_scope(ctx, user)

    if not ctx.is_superuser:
        forbidden = body.model_fields_set & {"tenant_id", "is_superuser"}
        if forbidden:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="调整所属组织与超管标记需要平台管理员",
            )
    # 超管标记对所有人关闭：超级管理员由平台初始化指定，界面与接口都不再变更
    # （防止「不能停用自己的账号」那组防线被绕过的同时，也统一了口径）
    if "is_superuser" in body.model_fields_set:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="超级管理员由平台初始化指定，不能通过界面变更",
        )

    # 防自锁：把自己停用或摘掉超管，在只有一个超管时等于把系统锁死。
    # 拦住之后「至少还有一个超管」这条不变量天然成立，不用再单独数人头。
    if user.id == ctx.user_id:
        if body.is_active is False:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail="不能停用自己的账号"
            )
        if body.is_superuser is False:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="不能取消自己的超级管理员权限",
            )

    if "tenant_id" in body.model_fields_set and body.tenant_id is not None:
        if db.get(Tenant, body.tenant_id) is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="组织不存在")

    user, changed = user_service.admin_update(db, db_user=user, user_in=body)

    # 只记字段名，不记值 —— 其中可能有 password
    if changed:
        detail: dict = {"username": user.username, "fields": changed}
        # 如果改了组织归属，把新组织名塞进去（历史记录里能直接看到）
        if "tenant_id" in changed and user.tenant_id is not None:
            t = db.get(Tenant, user.tenant_id)
            if t is not None:
                detail["tenant_name"] = t.name
        permission_service.record_audit(
            db,
            tenant_id=ctx.tenant_id,
            actor_id=ctx.user_id,
            action="update_user",
            target=f"user:{user.id}",
            detail=detail,
        )
    return _load_one(db, user.id)


@router.delete("/{user_id}", status_code=status.HTTP_204_NO_CONTENT, summary="删除成员（管理员）")
def delete_user(
    user_id: int,
    ctx: OrgAdminDep,
    db: Annotated[Session, Depends(get_db)],
) -> None:
    """从系统移除一个成员。

    **不是 `is_active=false` 的停用** —— 是物理删除：该用户从所有归属里清掉，
    从 `users` 表移除。**审计记录保留**（历史真实性优先）。

    防误删：
    - 不能删自己；
    - 不能删超级管理员（由平台初始化脚本管理，防止锁死系统）。

    外键清理顺序（参考 Experience 2115542）：
    1. 先清**强依赖表**（user_id 不可置空）→ 删掉这张表里指向该用户的所有行；
    2. 再清**可转交 / 可兜底**的引用：`knowledge.owner_id` **转交**给本组织所有者
       （没有所有者则转交给执行删除的管理员），`grants.granted_by` 用哨兵值 0
       兜底（granted_by 定义为 NOT NULL）；
    3. 最后删 users 主表记录。
    """
    from app.models.knowledge import KnowledgeBase
    from app.models.tenant import Grant, KbMember, UserOrgUnit

    user = db.get(User, user_id)
    if user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="成员不存在")
    _assert_target_in_scope(ctx, user)

    if user.id == ctx.user_id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="不能删除自己")
    if user.is_superuser:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="超级管理员不能删除")

    # 1. 强依赖表：user_org_units / kb_members / tenant_members / wf_tenant_members
    #    两张成员表都要清：tenant_members 是设置/权限体系（Tenant.id），
    #    wf_tenant_members 是 workflow 模块体系（WfTenant.id，自动开个人工作空间时塞的 owner）
    for row in db.scalars(select(UserOrgUnit).where(UserOrgUnit.user_id == user_id)).all():
        db.delete(row)
    for row in db.scalars(select(KbMember).where(KbMember.user_id == user_id)).all():
        db.delete(row)
    for row in db.scalars(select(TenantMember).where(TenantMember.user_id == user_id)).all():
        db.delete(row)
    from app.models.workflow import WfTenantMember as _WfTenantMember
    for row in db.scalars(select(_WfTenantMember).where(_WfTenantMember.user_id == user_id)).all():
        db.delete(row)
    # grant（subject_type='user' 且 subject_id 指向该用户）—— 这是给这个人的授权，一起删
    for row in db.scalars(
        select(Grant).where(Grant.subject_type == "user", Grant.subject_id == user_id)
    ).all():
        db.delete(row)

    # 2. 可转交 / 可兜底。
    #    ⚠️ 知识库所有权**必须转交，不能置空**：`owner_id` 是「自己人」的唯一凭据
    #    （见 permission_service.can_write_kb / can_manage_kb）。置空会让这个库对
    #    所有人永久只读 —— 而且加成员同样要 can_manage_kb，组织里没人能把它救回来。
    #    实际表现就是「自己建的库突然不能导入知识了」。这里按库所在组织解析接手人。
    owned_kbs = list(
        db.scalars(select(KnowledgeBase).where(KnowledgeBase.owner_id == user_id)).all()
    )
    if owned_kbs:
        successor: dict[int, int] = {}
        for kb in owned_kbs:
            tenant_id = int(kb.tenant_id or DEFAULT_TENANT_ID)
            if tenant_id not in successor:
                successor[tenant_id] = _kb_owner_successor(
                    db,
                    tenant_id=tenant_id,
                    actor_id=int(ctx.user_id),
                    exclude_user_id=user_id,
                )
            kb.owner_id = successor[tenant_id]
    #    granted_by 定义为 NOT NULL，用哨兵值 0 兜底
    db.query(Grant).where(Grant.granted_by == user_id).update({"granted_by": 0})

    # 3. 删主表
    db.delete(user)
    db.commit()

    permission_service.record_audit(
        db,
        tenant_id=ctx.tenant_id,
        actor_id=ctx.user_id,
        action="delete_user",
        target=f"user:{user_id}",
        detail={
            "username": user.username,
            # 把「知识库转交给了谁」写进审计：事后有人问「库怎么到他名下」才有据可查
            "kb_transferred": len(owned_kbs),
            "kb_successor": sorted(set(successor.values())) if owned_kbs else [],
        },
    )
