"""B 端多租户与组织层级模型。

设计原则（与全链路改造配套，见 app/services/permission_service.py）：
- `tenant_id` 是最高层级的逻辑隔离边界，所有业务数据（知识库 / 任务 / 向量 /
  图谱）都携带；
- `org_units` 表达租户内的组织层级（院系 / 部门 / 班级 / 团队），支持 parent
  多级继承；用户的钥匙包 = 租户 + 所属组织（含祖先链）+ 个人；
- `visibility` 三档：PUBLIC_TENANT（全校公开）/ SCOPE（组织范围内可见）/
  PRIVATE（仅所有者）。

兼容性：所有新列均可空，存量数据由 `scripts/backfill_tenant_defaults.py`
回填到默认租户（id=1）与全校公开；未回填前读取侧带 NULL 兜底（见
permission_service），不会出现「存量数据不可查」。
"""
from datetime import datetime
from typing import Optional

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base_class import Base

# 默认租户：存量数据与未指定租户的请求都归入这一家，保证升级即兼容
DEFAULT_TENANT_ID = 1

# 可见性取值（白名单，写入与过滤两侧共用）
VISIBILITY_PUBLIC_TENANT = "PUBLIC_TENANT"
VISIBILITY_SCOPE = "SCOPE"
VISIBILITY_PRIVATE = "PRIVATE"
VISIBILITY_VALUES = (VISIBILITY_PUBLIC_TENANT, VISIBILITY_SCOPE, VISIBILITY_PRIVATE)

# 范围类型：tenant=全校（等价于 PUBLIC_TENANT 的 scope 载体），其余为组织层级
SCOPE_TYPE_TENANT = "tenant"
SCOPE_TYPE_COLLEGE = "college"
SCOPE_TYPE_DEPARTMENT = "department"
SCOPE_TYPE_CLASS = "class"
SCOPE_TYPE_TEAM = "team"
SCOPE_TYPE_VALUES = (
    SCOPE_TYPE_TENANT,
    SCOPE_TYPE_COLLEGE,
    SCOPE_TYPE_DEPARTMENT,
    SCOPE_TYPE_CLASS,
    SCOPE_TYPE_TEAM,
)


class Tenant(Base):
    """租户（一所学校 / 一家企业）。"""

    __tablename__ = "tenants"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True, comment="主键")
    name: Mapped[str] = mapped_column(String(128), nullable=False, comment="租户名称")
    is_default: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, comment="是否默认租户（存量数据归属）"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False, comment="创建时间"
    )


class OrgUnit(Base):
    """租户内的组织单元：院系 / 部门 / 班级 / 团队，parent_id 构成层级。"""

    __tablename__ = "org_units"
    __table_args__ = (
        Index("ix_org_units_tenant_type", "tenant_id", "unit_type"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True, comment="主键")
    tenant_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True, comment="所属租户")
    # 组织类型；取值见 SCOPE_TYPE_VALUES，这里不做 DB 级枚举约束（软白名单）
    unit_type: Mapped[str] = mapped_column(
        String(32), nullable=False, comment="组织类型：college/department/class/team"
    )
    name: Mapped[str] = mapped_column(String(128), nullable=False, comment="组织名称")
    parent_id: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("org_units.id"), nullable=True, comment="上级组织（多级继承）"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False, comment="创建时间"
    )


class UserOrgUnit(Base):
    """用户与组织的归属关系（一把「钥匙」）。"""

    __tablename__ = "user_org_units"
    __table_args__ = (
        UniqueConstraint("user_id", "org_unit_id", name="uq_user_org_unit"),
        Index("ix_user_org_units_user", "user_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True, comment="主键")
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id"), nullable=False, comment="用户"
    )
    org_unit_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("org_units.id"), nullable=False, comment="组织"
    )


# 知识库内的角色（租户内的细粒度写权限）
KB_ROLE_EDITOR = "editor"
KB_ROLE_VIEWER = "viewer"
KB_ROLE_VALUES = (KB_ROLE_EDITOR, KB_ROLE_VIEWER)


class KbMember(Base):
    """知识库成员与角色：editor 可上传/编辑，viewer 只读与问答。

    owner（kb.owner_id）天然是管理员，不重复登记在这里；superuser 全局可管。
    """

    __tablename__ = "kb_members"
    __table_args__ = (
        UniqueConstraint("kb_id", "user_id", name="uq_kb_member"),
        Index("ix_kb_members_kb", "kb_id"),
        Index("ix_kb_members_user", "user_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    kb_id: Mapped[int] = mapped_column(Integer, nullable=False, comment="知识库")
    user_id: Mapped[int] = mapped_column(Integer, nullable=False, comment="成员用户")
    role: Mapped[str] = mapped_column(
        String(16), nullable=False, default=KB_ROLE_VIEWER,
        comment="角色：editor/viewer",
    )
