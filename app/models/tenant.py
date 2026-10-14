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
    Text,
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
def _configured_scope_types() -> tuple[str, ...]:
    """组织类型白名单 —— 从配置读，不再是写死的学校词汇。

    默认值仍是学校那一套（`college/department/class/team`），
    企业场景改 `ORG_UNIT_TYPES` 环境变量即可，**不用改代码**。
    解析失败回落默认值：配置写错不该让建组织直接不可用。
    """
    fallback = (
        SCOPE_TYPE_TENANT, SCOPE_TYPE_COLLEGE, SCOPE_TYPE_DEPARTMENT,
        SCOPE_TYPE_CLASS, SCOPE_TYPE_TEAM,
    )
    try:
        from app.core.config import settings

        raw = str(getattr(settings, "ORG_UNIT_TYPES", "") or "")
        items = tuple(t.strip() for t in raw.split(",") if t.strip())
        return items or fallback
    except Exception:  # noqa: BLE001
        return fallback


#: 组织类型白名单。**模块级常量**，从配置初始化 —— 调用方（org.py / knowledge.py）
#: 的 `xxx not in SCOPE_TYPE_VALUES` 判断不用改。
SCOPE_TYPE_VALUES = _configured_scope_types()


class Tenant(Base):
    """组织（一所学校 / 一家企业）。界面术语统一叫「组织」。"""

    __tablename__ = "tenants"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True, comment="主键")
    name: Mapped[str] = mapped_column(String(128), nullable=False, comment="组织名称")
    #: 备注：组织的用途 / 归属说明，平台运营在列表里辨认用
    description: Mapped[str] = mapped_column(
        String(512), nullable=False, default="", server_default="", comment="备注"
    )
    is_default: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, comment="是否默认组织（存量数据归属）"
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


class TenantMember(Base):
    """组织内成员的自治权绑定（谁在哪个组织里有 admin 权限）。

    历史上这个表的角色由 wf_tenant_members 兼任（工作流模块内部表被跨模块复用），
    现已拆分成独立的 tenant_members —— 那张 wf_tenant_members 表**仅属工作流模块**
    （WfTenant.id 体系，自动开个人工作空间时塞的 owner 记录）；
    本类 TenantMember 承载平台级 Tenant.id 体系下的组织内成员关系。

    列与 wf_tenant_members 完全一致（id / tenant_id / user_id / role / created_at），
    唯一区别是 tenant_id 指向 Tenant.id（组织/租户）而不是 WfTenant.id（工作空间）。
    """

    __tablename__ = "tenant_members"
    __table_args__ = (
        UniqueConstraint("tenant_id", "user_id", name="uq_tenant_member"),
        Index("ix_tenant_members_user", "user_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True, comment="主键")
    tenant_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("tenants.id"), nullable=False, comment="组织（Tenant.id）"
    )
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id"), nullable=False, comment="用户"
    )
    role: Mapped[str] = mapped_column(String(32), nullable=False, default="member", comment="组织内角色：owner / admin / member")
    #: 成员在本组织持有的「模型角色」（org 域角色的 code）。为空 = 未显式指定，
    #: 模型权限回落按 role（owner/admin/member）的硬编码映射（见 permission_service）。
    org_role_code: Mapped[Optional[str]] = mapped_column(
        String(64), nullable=True,
        comment="模型（组织域）角色 code；空=回落组织角色映射",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False, comment="加入时间"
    )


# 知识库内的角色（租户内的细粒度写权限）
#
# ⚠️ 只有 **editor** 一档，没有「viewer（只读）」：知识库的**读权限由「可见范围」
# （PUBLIC_TENANT / SCOPE / PRIVATE）表达**，选中范围内的人自然就能读；而成员角色
# 只表达"进来之后能做什么"——editor 授予写、owner（在 kb.owner_id 上）授予写+管理。
# 「只读」这个语义既不含写也不含管理，读又不归它管，是个**无事可做的冗余角色**：
# 它只带 kb.read，而读判定从不查成员表（见 permission_service.has_kb_permission
# 的说明）。2026-10-13 移除：此时 kb_members 为 0 行，零使用、零数据风险。
#
# 收回某个成员的权限 = **移除成员**（见 DELETE /knowledge/{kb_id}/members/{user_id}），
# 不再提供"降级为只读"这种看着生效、实则与移除等价的中间态。
KB_ROLE_EDITOR = "editor"
KB_ROLE_VALUES = (KB_ROLE_EDITOR,)


class KbMember(Base):
    """知识库成员与角色：成员只承载**写权限**，editor 可上传/编辑内容。

    「谁能读这个库」由知识库自己的可见性决定，不经过这张表 —— 所以不存在
    「只读成员」这一档（详见上方 KB_ROLE_EDITOR 的说明）。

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
        String(16), nullable=False, default=KB_ROLE_EDITOR,
        comment="角色：editor（可上传/编辑内容）",
    )

# ═══════════════════ 权限元数据：权限目录 / 角色 / 角色权限 ═══════════════════
#
# 这三张表把「谁能做什么」从代码搬进数据库。
#
# **为什么要有权限目录**：原来「editor 能干什么」写在 permission_service 的
# can_write_kb / can_manage_kb 两个函数里 —— 想知道 editor 的权限得读代码。
# 有了目录表，「角色 → 权限」是数据，改一处全局生效。
#
# 目前角色仍是**内置**的（tenant_id 为 NULL），自定义角色是下一步的事。
# 内置角色的权限集合在 0024 迁移里灌入，与改动前的行为**逐条等价**。


class Permission(Base):
    """权限目录：系统里一共有哪些权限。

    权限码用 `资源.动作` 的形式（如 kb.content.write），跨行业通用 ——
    不带任何教育领域词汇。
    """

    __tablename__ = "permissions"

    code: Mapped[str] = mapped_column(String(64), primary_key=True)
    #: 资源类型：kb / document / model / workflow / graph
    resource: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    #: 动作：read / write / manage / delete / share
    action: Mapped[str] = mapped_column(String(32), nullable=False)
    description: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    #: 该权限是否支持「按资源范围授予」。全局权限（如「建租户」）为 False
    scoped: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)


class Role(Base):
    """角色：权限的集合。

    `tenant_id` 为 NULL 表示**系统内置角色**（kb 域 owner / editor，org 域
    org_admin / org_member），非 NULL 表示该租户自定义的角色。
    """

    __tablename__ = "roles"
    __table_args__ = (UniqueConstraint("tenant_id", "code", name="uq_role_tenant_code"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, index=True)
    code: Mapped[str] = mapped_column(String(64), nullable=False)
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    description: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    is_builtin: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    #: 作用域：kb=知识库角色（只承载 kb.*），org=模型/组织角色（只承载 model.*）。
    #: 两个作用域的角色互不通用，分配入口也分开。
    scope: Mapped[str] = mapped_column(
        String(16), nullable=False, default="kb", server_default="kb",
        comment="作用域：kb / org",
    )


class RolePermission(Base):
    """角色拥有哪些权限。"""

    __tablename__ = "role_permissions"

    role_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    permission_code: Mapped[str] = mapped_column(String(64), primary_key=True)

class Grant(Base):
    """授权：谁 · 在哪个资源范围 · 担任什么角色。

    这是通用模型 —— `subject_type` / `resource_type` 都是字符串，
    加一个新资源类型（工作流、模型…）不用改表结构。

    与 `KbMember` 的关系：`KbMember` 是「用户 × 知识库 × 角色」的特例
    （角色是一个 kb 域的 code：内置的 editor，或本租户自定义的 kb 角色）。
    0025 迁移会把已有数据搬进来，之后**读写都走 grants**，
    `kb_members` 保留一段时间做双写过渡。
    """

    __tablename__ = "grants"
    __table_args__ = (
        UniqueConstraint(
            "subject_type", "subject_id", "resource_type", "resource_id", "role_id",
            name="uq_grant_subject_resource_role",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    #: 主体类型：user / org / group（目前只用到 user）
    subject_type: Mapped[str] = mapped_column(String(16), nullable=False, default="user")
    #: 主体 id（用户 id / 组织 id / 组 id）
    subject_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    #: 资源类型：kb / workflow / model ...（目前只用到 kb）
    resource_type: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    #: 资源 id；NULL 表示「整个租户范围」
    resource_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, index=True)
    role_id: Mapped[int] = mapped_column(Integer, nullable=False)
    #: 谁授的 —— 审计用
    granted_by: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    granted_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False
    )
    #: 到期时间；NULL = 永久。支持临时授权
    expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)

class PermissionAudit(Base):
    """权限变更审计。

    **所有权限变更都要留痕**：谁、什么时候、给谁、做了什么、结果如何。
    这是出了安全问题之后唯一能追溯的东西，写入成本很低 —— 别省。

    `detail` 存 JSON 文本（SQLAlchemy 的 JSON 类型在 MySQL 上行为随版本变，
    这里用 Text 存序列化结果，跨库更稳）。
    """

    __tablename__ = "permission_audit"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    #: 操作者
    actor_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    #: 动作：grant / revoke / create_role / update_role / delete_role / seed
    action: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    #: 被操作对象（如 "kb:7:user:3"），便于按对象检索
    target: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    #: 变更明细（JSON 文本）
    detail: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False, index=True
    )
