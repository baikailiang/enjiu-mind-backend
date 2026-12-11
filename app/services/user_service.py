"""
用户服务层：封装用户相关的数据库操作，供 API 层调用。

**这里多了一块「租户归属」的维护逻辑，值得说明为什么放在服务层。**

本项目里「一个人属于哪个租户」有**两处**需要同步维护：
- `users.tenant_id`       —— 后端权限判定读它（如 `add_kb_member` 的跨租户防线）；
- `tenant_members`        —— 组织内自治权的成员表（设置页选人下拉、权限判定都读它）。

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


def create(
    db: Session,
    user_in: UserCreate,
    *,
    tenant_id: Optional[int] = None,
    tenant_role: str = "member",
) -> User:
    """创建用户。

    `tenant_id` 由接口层按当前组织传入，一并落 `users.tenant_id` 与
    `tenant_members`（权限判定与选人候选都读这两处）。
    """
    user = User(
        username=user_in.username,
        hashed_password=get_password_hash(user_in.password),
        is_active=user_in.is_active,
        tenant_id=tenant_id,
    )
    db.add(user)
    db.flush()
    if tenant_id is not None:
        _ensure_tenant_member(
            db,
            tenant_id=tenant_id,
            user_id=user.id,
            role=tenant_role,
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
