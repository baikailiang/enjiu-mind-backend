"""
用户服务层：封装用户相关的数据库操作，供 API 层调用。

**这里多了一块「租户归属」的维护逻辑，值得说明为什么放在服务层。**

本项目里「一个人属于哪个租户」有**两处**需要同步维护：
- `users.tenant_id`       —— 后端权限判定读它（如 `add_kb_member` 的跨租户防线）；
- `tenant_members`        —— 组织内自治权的成员表（设置页选人下拉、权限判定都读它）。

workflow 模块的 wf_tenant_members 表与本服务无关，由 workflow_service 懒初始化，
各用各的 tenant_id 体系（Tenant.id vs WfTenant.id）。

凡是要动租户归属的地方（建人、改租户），都走这里的函数 —— 调用方不需要记得写两遍。
"""
from typing import Optional, Tuple

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.security import get_password_hash, verify_password
from app.models.tenant import TenantMember
from app.models.user import User
from app.schemas.user import UserCreate, UserUpdate


def get_by_username(db: Session, username: str) -> Optional[User]:
    return db.scalar(select(User).where(User.username == username))


def get_by_id(db: Session, user_id: int) -> Optional[User]:
    return db.get(User, user_id)


def _ensure_tenant_member(
    db: Session, *, tenant_id: int, user_id: int, role: str = "member"
) -> None:
    """确保 `tenant_members` 里有 (tenant_id, user_id) 这条记录。

    幂等：建人、改租户都可能重跑，不该因为记录已在而报错。
    不 commit：让调用方和主变更一起提交，避免中间态。
    """
    row = db.scalar(
        select(TenantMember).where(
            TenantMember.tenant_id == tenant_id,
            TenantMember.user_id == user_id,
        )
    )
    if row is None:
        db.add(TenantMember(tenant_id=tenant_id, user_id=user_id, role=role))


def _move_tenant(db: Session, *, db_user: User, new_tenant: Optional[int]) -> None:
    """把用户搬到另一个组织，或从组织里搬出来（new_tenant 为 None）。

    **必须清掉旧组织的成员记录**：否则他会一直留在旧组织的选人下拉里，
    而权限判定（读 `tenant_members`）已经不认他了 —— 界面和后端各说各话。

    只清 `users.tenant_id` 指向的那一个组织的记录。若该用户在别的组织
    还有成员记录，那些是独立的归属，不动。
    """
    old_tenant = db_user.tenant_id
    if old_tenant is not None:
        for row in db.scalars(
            select(TenantMember).where(
                TenantMember.user_id == db_user.id,
                TenantMember.tenant_id == old_tenant,
            )
        ).all():
            db.delete(row)
    db_user.tenant_id = new_tenant
    if new_tenant is not None:
        _ensure_tenant_member(db, tenant_id=new_tenant, user_id=db_user.id, role="member")


def create(db: Session, user_in: UserCreate) -> User:
    """创建用户。

    给了 `tenant_id` 就一并落租户归属（`users.tenant_id` + `tenant_members`），
    省得建完还要再走一遍「加成员」。`tenant_role` 只在写成员表时用。
    """
    user = User(
        username=user_in.username,
        hashed_password=get_password_hash(user_in.password),
        is_active=user_in.is_active,
        is_superuser=user_in.is_superuser,
        tenant_id=user_in.tenant_id,
    )
    db.add(user)
    # 先 flush 拿到自增 id，才能写成员表；这一步不落库，后面一起 commit
    db.flush()
    if user_in.tenant_id is not None:
        _ensure_tenant_member(
            db,
            tenant_id=user_in.tenant_id,
            user_id=user.id,
            role=user_in.tenant_role,
        )
    db.commit()
    db.refresh(user)
    return user


def update(db: Session, db_user: User, user_in: UserUpdate) -> User:
    """改自己的信息（`PATCH /users/me`）。**不处理租户归属** ——
    那是管理员才有的权力，调用方（`update_me`）会先把这个字段挡掉。"""
    data = user_in.model_dump(exclude_unset=True)
    if "password" in data and data["password"]:
        db_user.hashed_password = get_password_hash(data.pop("password"))
    else:
        data.pop("password", None)
    for field, value in data.items():
        setattr(db_user, field, value)
    db.add(db_user)
    db.commit()
    db.refresh(db_user)
    return db_user


def admin_update(
    db: Session, *, db_user: User, user_in: UserUpdate
) -> Tuple[User, list[str]]:
    """管理员改别人（`PATCH /users/{id}`）。

    比 `update` 多两件事：

    1. **允许改租户归属**，并连带维护 `tenant_members`（理由见模块顶部）。
    2. **返回实际变更的字段名**，供写审计 —— 审计里只记「改了哪些字段」，
       **绝不落密码明文**，所以返回值是字段名列表而不是新旧值。

    只把真正发生变化的字段计入返回值：界面重提一次相同值不该在审计里留痕。
    """
    data = user_in.model_dump(exclude_unset=True)
    changed: list[str] = []

    if data.get("password"):
        db_user.hashed_password = get_password_hash(data["password"])
        changed.append("password")
    data.pop("password", None)

    # 租户变更必须先摘出来单独处理：它要连带维护成员表，不是简单 setattr
    if "tenant_id" in data:
        new_tenant = data.pop("tenant_id")
        if new_tenant != db_user.tenant_id:
            _move_tenant(db, db_user=db_user, new_tenant=new_tenant)
            changed.append("tenant_id")

    for field, value in data.items():
        if getattr(db_user, field) != value:
            changed.append(field)
        setattr(db_user, field, value)

    db.add(db_user)
    db.commit()
    db.refresh(db_user)
    return db_user, changed


def delete(db: Session, db_user: User) -> None:
    """物理删除用户。

    ⚠️ **不要从接口层调用它。** `kb_members` / `grants` / `user_org_units` /
    `wf_tenant_members` 都按 user_id 引用，删完会留下一堆指向空用户的记录。
    停用请走 `admin_update(is_active=False)`。保留这个函数只给脚本/测试用。
    """
    db.delete(db_user)
    db.commit()


def authenticate(db: Session, username: str, password: str) -> Optional[User]:
    """
    校验用户名和密码。返回 User 或 None。
    """
    user = get_by_username(db, username)
    if not user:
        return None
    if not verify_password(password, user.hashed_password):
        return None
    return user
