"""权限上下文与钥匙包：多租户隔离的统一判定点。

核心概念——**钥匙包（Key Bundle）**：每次请求时动态解析当前用户的可用范围
`allowed_scopes = [tenant_id, ...用户所属组织(含祖先链), ...用户本人]`，
读取侧（SQL / Milvus / 图谱）都用同一把钥匙做前置过滤：

    tenant_id == $tenant
      AND (visibility == 'PUBLIC_TENANT'
           OR scope_id IN $org_scopes
           OR owner_id == $user)

兜底原则（红线）：任何解析失败都回落到「默认租户 + 空组织 + 本人」的最小
安全上下文并记 warning，绝不抛 500；存量数据的 tenant_id / visibility 为
NULL 时按「默认租户 + 公开」处理（与迁移脚本的回填语义一致），保证旧数据
升级后照常可查。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Optional, Sequence

from sqlalchemy import delete, func, or_, select
from sqlalchemy.orm import Session

from app.models.tenant import (
    DEFAULT_TENANT_ID,
    VISIBILITY_PRIVATE,
    VISIBILITY_PUBLIC_TENANT,
    VISIBILITY_SCOPE,
    VISIBILITY_VALUES,
    OrgUnit,
    UserOrgUnit,
)

log = logging.getLogger(__name__)

# 祖先链向上追溯的层数上限：防止组织表里出现环把递归打死
MAX_SCOPE_ANCESTRY = 8


@dataclass(frozen=True)
class PermissionContext:
    """一次请求的钥匙包。所有读取路径的过滤都从它派生。"""

    user_id: int
    tenant_id: int
    is_superuser: bool = False
    #: 用户所属组织（含祖先链）的 org_unit id 集合；空列表=无组织钥匙
    org_scopes: frozenset[int] = field(default_factory=frozenset)
    #: 用户在本组织成员表里的角色（owner/admin/member；None=未加入成员表）。
    #: 组织管理类端点的权限判定读它（见 deps.require_org_admin）
    tenant_role: Optional[str] = None
    #: 用户在本组织显式指定的「模型角色」code（tenant_members.org_role_code）。
    #: 有值时模型权限从该 org 域角色取；为空则回落 tenant_role 硬编码映射。
    org_role_code: Optional[str] = None

    # ── 关系库（SQLAlchemy）过滤条件 ─────────────────────────────────

    def kb_read_conditions(self, kb_model):
        """知识库可见行的 WHERE 条件列表（调用方 and_ 起来）。

        - 超级管理员：本租户内全可见（管理员仍不跨租户，跨租户属于平台运维）
        - 普通用户：公开 OR 组织范围内 OR 本人所有者
        - 存量兜底：tenant_id / visibility 为 NULL 的行按默认租户 + 公开处理
        """
        from sqlalchemy import and_, or_

        tenant_ok = or_(
            kb_model.tenant_id == self.tenant_id,
            kb_model.tenant_id.is_(None),
        )
        if self.is_superuser:
            return [tenant_ok]
        visible = or_(
            kb_model.visibility.is_(None),
            kb_model.visibility == VISIBILITY_PUBLIC_TENANT,
        )
        if self.org_scopes:
            visible = or_(
                visible,
                and_(
                    kb_model.visibility == VISIBILITY_SCOPE,
                    kb_model.scope_id.in_(self.org_scopes),
                ),
            )
        visible = or_(visible, kb_model.owner_id == self.user_id)
        return [tenant_ok, visible]

    def can_read_row(
        self,
        *,
        tenant_id: Optional[int],
        visibility: Optional[str],
        scope_id: Optional[int],
        owner_id: Optional[int],
    ) -> bool:
        """单行数据的可见性判定（详情接口 / 任务行用，不进 SQL）。"""
        if tenant_id is not None and tenant_id != self.tenant_id:
            return False
        if self.is_superuser:
            return True
        if visibility in (None, VISIBILITY_PUBLIC_TENANT):
            return True
        if visibility == VISIBILITY_SCOPE:
            # 与 kb_read_conditions 对齐：owner 始终可读自己的库，SCOPE 只限制别人。
            # 原先只判 scope_id，把 owner 漏在外面 —— 建了 SCOPE 库的人自己反而
            # 读不到（库详情 / 统计 / 任务 / 成员 / 删库全部 404），列表里却可见，
            # 连删库都做不到，只能走 DB 软删。
            return (scope_id is not None and scope_id in self.org_scopes) or (
                owner_id is not None and owner_id == self.user_id
            )
        if visibility == VISIBILITY_PRIVATE:
            return owner_id is not None and owner_id == self.user_id
        # 认不出的可见性值：按公开处理（宁可多显示也不让存量不可查）
        return True

    def can_manage_row(self, *, owner_id: Optional[int]) -> bool:
        """编辑 / 删除权限：所有者或超级管理员。"""
        return self.is_superuser or owner_id == self.user_id

    # ── 模型中心的可见性（与知识库同构，归属轴换成「本租户 OR 平台级」）──────

    def model_read_conditions(self, model):
        """模型可见行的 WHERE 条件列表（调用方 and_ 起来）。

        - **归属**：本租户的模型 OR 平台级（`PLATFORM_TENANT_ID`）。平台级是超管
          显式共享出来的那一批，对所有组织可见；其余租户的模型一概看不见。
        - **超级管理员**：本租户内全可见，**不跨租户** —— 与知识库同一条约定
          （见 `kb_read_conditions`），跨租户查看属于平台运维，不做成产品功能。

        本组织内**逐人**收窄的那一档（`visibility` 三档）已整体移除：现在
        本组织的成员看到的就是本组织的全部模型 + 平台级，判定只剩归属这一层。
        （去掉三档之后，超管与非超管的可见集合一致，两档合并成同一个条件。）
        """
        from sqlalchemy import or_

        from app.models.ai_model import PLATFORM_TENANT_ID

        tenant_ok = or_(
            model.tenant_id == self.tenant_id,
            model.tenant_id == PLATFORM_TENANT_ID,
        )
        return [tenant_ok]

    def can_manage_model_row(self, entity: Any) -> bool:
        """模型的行级可写判定：平台级只有超管能改，其余必须同租户。

        这是**归属**这一层；「有没有 model.update / delete 这个权限码」由端点上的
        `_require_model_perm` 单独把关，两者都过才放行。加这层之前只看权限码，
        于是甲组织管理员（有 model.update）可以直接 `PUT /models/{乙组织的id}`
        把 `api_base` 改到自己的服务器上，乙组织的调用与密钥流向就被劫持了。
        """
        from app.models.ai_model import PLATFORM_TENANT_ID

        tenant_id = getattr(entity, "tenant_id", None)
        if tenant_id is None or int(tenant_id) == PLATFORM_TENANT_ID:
            return self.is_superuser
        return int(tenant_id) == self.tenant_id

    # ── 向量库（Milvus）前置过滤表达式 ────────────────────────────────

    def milvus_prefilter(self) -> str:
        """拼 Milvus 检索的权限前置过滤表达式（与 build_filter 的白名单口径一致）。

        tenant 恒定过滤；可见性三档 OR 起来。superuser 本租户全可见。
        表达式里的值全部来自 int()/白名单校验后的字段，无注入面。
        """
        tenant_part = f"tenant_id == {int(self.tenant_id)}"
        if self.is_superuser:
            return tenant_part
        scopes = sorted(int(s) for s in self.org_scopes)
        visibility_part = (
            f'(visibility == "{VISIBILITY_PUBLIC_TENANT}"'
            + (
                f' or scope_id in [{", ".join(str(s) for s in scopes)}]'
                if scopes
                else ""
            )
            + f" or owner_id == {int(self.user_id)})"
        )
        return f"{tenant_part} and {visibility_part}"


def normalize_visibility(value: object) -> str:
    """可见性取值归一化：空 / 认不出的值按 PUBLIC_TENANT（旧行为）处理。"""
    text = str(value or "").strip().upper()
    return text if text in VISIBILITY_VALUES else VISIBILITY_PUBLIC_TENANT


def visible_kb_ids(db: Session, ctx: "PermissionContext") -> list[int]:
    """当前用户**可见**的知识库 id 列表（与列表页同一套 `kb_read_conditions`）。

    给「图谱侧」这类**没有可见性属性**的存储用：图节点 id 里带着来源库
    （`kb{kb_id}:course:...` / `kb{kb_id}:program`），拿到可见库集合就能在图谱
    查询里剪掉不可见的库。图谱只按 `tenant_id` 隔离时，PRIVATE / 别人组织 SCOPE
    的库会被同租户任何人读到 —— 这正是本函数要补上的那一层。

    软删的库不算可见（与列表页同一条件）。查询失败抛异常、按"没有可见库"处理的
    事情交给调用方 —— 这里不吞异常，避免把故障静默变成"全不可见"或"全可见"。
    """
    from sqlalchemy import select

    from app.models.knowledge import KnowledgeBase

    stmt = select(KnowledgeBase.id).where(
        KnowledgeBase.is_deleted == False,  # noqa: E712 - 与列表页口径一致
        *ctx.kb_read_conditions(KnowledgeBase),
    )
    return [int(row) for row in db.scalars(stmt).all()]


def resolve_permission_context(
    db: Session, user: Any, *, tenant_hint: Optional[int] = None
) -> PermissionContext:
    """解析用户的钥匙包。**任何异常都不外抛**，失败回落最小安全上下文。

    tenant_hint 是请求头 X-Tenant-Id 的提示值：只在用户未落库租户时参考，
    以数据库记录为权威（防止前端伪造跨租户）。
    """
    user_id = int(getattr(user, "id", 0) or 0)
    is_superuser = bool(getattr(user, "is_superuser", False))
    tenant_id = getattr(user, "tenant_id", None)
    if tenant_id is None and tenant_hint:
        try:
            tenant_id = int(tenant_hint)
        except (TypeError, ValueError):
            tenant_id = None
    if not isinstance(tenant_id, int) or tenant_id <= 0:
        tenant_id = DEFAULT_TENANT_ID  # 兜底：未分配租户 → 默认租户

    org_scopes: frozenset[int] = frozenset()
    try:
        org_scopes = _load_user_org_scopes(db, user_id)
    except Exception:  # noqa: BLE001 - 组织表缺失 / 查询失败都不能挡请求
        log.warning(
            "解析用户组织钥匙失败，按无组织处理：user_id=%s", user_id, exc_info=True
        )

    tenant_role, org_role_code = _load_tenant_roles(db, user_id, tenant_id)

    return PermissionContext(
        user_id=user_id,
        tenant_id=tenant_id,
        is_superuser=is_superuser,
        org_scopes=org_scopes,
        tenant_role=tenant_role,
        org_role_code=org_role_code,
    )


def _load_tenant_roles(
    db: Session, user_id: int, tenant_id: int
) -> tuple[Optional[str], Optional[str]]:
    """用户在**本组织**成员表里的 (role, org_role_code)；无记录为 (None, None)。

    role 取值 owner / admin / member；org_role_code 是显式指定的模型角色 code
    （可为 None）。数据源是 tenant_members 表（Tenant.id 体系）。与工作流模块的
    wf_tenant_members 表完全独立 —— 那张表承载 WfTenant.id 体系下 workflow 内部
    的租户隔离。任何异常都不外抛，回落 (None, None)。
    """
    if user_id <= 0:
        return None, None
    try:
        from app.models.tenant import TenantMember

        row = db.execute(
            select(TenantMember.role, TenantMember.org_role_code).where(
                TenantMember.user_id == user_id,
                TenantMember.tenant_id == tenant_id,
            )
        ).first()
        if row is None:
            return None, None
        return row[0], row[1]
    except Exception:  # noqa: BLE001
        log.warning(
            "解析用户组织角色失败，按普通成员处理：user_id=%s", user_id, exc_info=True
        )
        # org_role_code 列可能尚未迁移（缺列会让上面的双列查询整体失败）：
        # 退回只读 role，保证组织角色不因缺列而丢失
        try:
            from app.models.tenant import TenantMember

            return db.scalar(
                select(TenantMember.role).where(
                    TenantMember.user_id == user_id,
                    TenantMember.tenant_id == tenant_id,
                )
            ), None
        except Exception:  # noqa: BLE001
            return None, None


def _load_user_org_scopes(db: Session, user_id: int) -> frozenset[int]:
    """用户直接归属的组织 + 沿 parent 链向上继承的祖先组织。

    组织层级支持多级继承：院系下的班级成员自动持有院系钥匙，院系资料
    （SCOPE 指到院系）对班级成员可见。
    """
    if user_id <= 0:
        return frozenset()
    direct_ids = list(
        db.scalars(
            select(UserOrgUnit.org_unit_id).where(UserOrgUnit.user_id == user_id)
        ).all()
    )
    if not direct_ids:
        return frozenset()

    collected = set(direct_ids)
    frontier = list(direct_ids)
    for _ in range(MAX_SCOPE_ANCESTRY):
        if not frontier:
            break
        parents = list(
            db.scalars(
                select(OrgUnit.parent_id).where(
                    OrgUnit.id.in_(frontier), OrgUnit.parent_id.isnot(None)
                )
            ).all()
        )
        parents = [p for p in parents if p not in collected]
        if not parents:
            break
        collected.update(parents)
        frontier = parents
    return frozenset(collected)


def chunk_permission_from(
    *,
    tenant_id: Optional[int],
    owner_id: Optional[int],
    scope_type: Optional[str],
    scope_id: Optional[int],
    visibility: Optional[str],
) -> dict[str, Any]:
    """把行上的权限标签整成写入向量 / 图谱用的干净 dict（缺省回落旧语义）。"""
    try:
        tenant = int(tenant_id) if tenant_id else DEFAULT_TENANT_ID
    except (TypeError, ValueError):
        tenant = DEFAULT_TENANT_ID
    try:
        owner = int(owner_id) if owner_id else 0
    except (TypeError, ValueError):
        owner = 0
    try:
        scope = int(scope_id) if scope_id else 0
    except (TypeError, ValueError):
        scope = 0
    return {
        "tenant_id": tenant,
        "owner_id": owner,
        "scope_type": str(scope_type or "tenant"),
        "scope_id": scope,
        "visibility": normalize_visibility(visibility),
    }


def kb_write_role(
    db: Session, kb_id: int, user_id: int, *, tenant_id: Optional[int] = None
) -> Optional[str]:
    """用户在某知识库的成员角色 **code**；非成员返回 None。

    **过渡期两表 union**：`grants`（新）和 `kb_members`（旧）任一命中即算成员，
    两者都有时取**权限更多**的那个。

    为什么是 union 而不是「以新表为准」：迁移前后写入侧是**双写**，
    但万一有一边漏了（比如迁移没跑、或某条路径只写了旧表），
    union 能保证**不会因为表不同步而丢掉已有的权限** ——
    权限判定的失败方向必须朝「不放权」走。

    **返回值不再归一成 editor / viewer 两档**：归一那一步会把「内置 owner
    角色」与「本租户自定义的 kb 角色」一起丢掉 —— `role_permissions` 里明明
    写着它们有哪些权限，却因为 code 不在白名单里被判成非成员，表现是
    「接口授角色成功（201）、成员列表也显示这个角色，实际却零权限」。
    现在原样返回角色的 code，由调用方去 `role_permissions` 查它有哪些权限，
    判定彻底变成数据驱动。

    `tenant_id` 可选：给了就只取该租户（含内置）的角色权限做比较，
    避免同名角色跨租户互相干扰。

    查询失败按非成员处理，不抛异常。
    """
    codes: set[str] = set()

    # 新表：grants（通用授权）
    try:
        from app.models.tenant import Grant, Role

        codes.update(
            str(c)
            for c in db.scalars(
                select(Role.code)
                .join(Grant, Grant.role_id == Role.id)
                .where(
                    Grant.subject_type == "user",
                    Grant.subject_id == int(user_id),
                    Grant.resource_type == "kb",
                    Grant.resource_id == int(kb_id),
                    # 过期的不算 —— expires_at 为空表示永久
                    or_(Grant.expires_at.is_(None), Grant.expires_at > func.now()),
                )
            ).all()
        )
    except Exception:  # noqa: BLE001 - 表未建 / 查询失败：继续看旧表
        log.warning("查询 grants 失败：kb_id=%s", kb_id, exc_info=True)

    # 旧表：kb_members（过渡期保留）
    try:
        from app.models.tenant import KbMember

        row = db.scalar(
            select(KbMember).where(
                KbMember.kb_id == int(kb_id), KbMember.user_id == int(user_id)
            )
        )
        if row is not None:
            codes.add(str(row.role))
    except Exception:  # noqa: BLE001
        log.warning("查询知识库成员角色失败：kb_id=%s", kb_id, exc_info=True)

    # 多角色并存时取权限最多的那个。角色本身是**单值**语义（与 `kb_members`
    # 的 uq_kb_member 一致，写入侧 `grant_kb_role` 也会整份替换），并存只可能
    # 来自历史残留 —— 此时取更高权限，保证读取侧不会因为并存的脏数据而丢权限。
    # 平手按 code 字典序，结果稳定、不随查询顺序变。
    if not codes:
        return None
    return max(
        codes, key=lambda c: (len(role_permissions(db, c, tenant_id=tenant_id)), c)
    )


# ── 权限码（与 permissions 表里登记的 code 一致）─────────────────────────
#
# 用「资源.动作」的通用形式，不带任何教育领域词汇。
KB_PERM_READ = "kb.read"
KB_PERM_CONTENT_WRITE = "kb.content.write"
KB_PERM_MANAGE = "kb.manage"

# 角色作用域：把「知识库角色」与「模型角色」拆成两套互不相干的角色。
# kb 域只承载 kb.*、只在知识库成员管理分配；org 域只承载 model.*、
# 只在组织成员管理分配。role_permissions 可据此过滤。
ROLE_SCOPE_KB = "kb"
ROLE_SCOPE_ORG = "org"

#: 无主知识库（`owner_id` 为空）的接管角色：本组织的所有者 / 管理员。
#: 取值来自 `tenant_members.role`，由 `resolve_permission_context` 填进
#: `PermissionContext.tenant_role`。见 `has_kb_permission` 里第二道判定。
KB_TAKEOVER_TENANT_ROLES = ("owner", "admin")

# 模型中心权限码。模型**有自己的归属**（`ai_models.tenant_id`，见 0032 迁移），
# 所以在归属之上还叠了一层可写判定（`model_read_conditions` /
# `can_manage_model_row`）；但权限码这一层没有「库成员表」那种逐资源的成员关系
# 可查 —— 判定轴只能落到用户在本组织的角色（tenant_role / org_role_code）。
MODEL_PERM_READ = "model.read"
MODEL_PERM_CREATE = "model.create"
MODEL_PERM_UPDATE = "model.update"
MODEL_PERM_DELETE = "model.delete"

#: 模型中心的全部权限码（权限目录 / 角色矩阵 / 超管全量授权共用）
MODEL_PERMISSIONS: tuple[str, ...] = (
    MODEL_PERM_READ,
    MODEL_PERM_CREATE,
    MODEL_PERM_UPDATE,
    MODEL_PERM_DELETE,
)

#: 内置角色的权限集合 —— **兜底用**。
#:
#: 正常情况下从 `role_permissions` 表读；表还没建（迁移未跑）或查询失败时
#: 回落到这份表，保证权限判定**永远不会因为缺表而放开**。
#: 内容与 0024（知识库权限）+ 0030/0031（作用域拆分：kb / org 各一套）迁移灌入的一致：
#: - kb 域（owner/editor）：只承载 kb.* —— 见 KB_ROLE_EDITOR 处关于「没有 viewer 只读档」的说明；
#: - org 域（org_admin/org_member）：只承载 model.*。
_BUILTIN_ROLE_PERMISSIONS: dict[str, frozenset[str]] = {
    "owner": frozenset({KB_PERM_READ, KB_PERM_CONTENT_WRITE, KB_PERM_MANAGE}),
    "editor": frozenset({KB_PERM_READ, KB_PERM_CONTENT_WRITE}),
    "org_admin": frozenset(MODEL_PERMISSIONS),
    "org_member": frozenset({MODEL_PERM_READ}),
}

#: 组织角色（tenant_members.role）→ 模型权限，**未指定模型角色时的回落映射**。
#:
#: 成员在 `tenant_members.org_role_code` 上显式指定了模型角色时，判定走
#: `role_permissions(db, org_role_code, scope=ROLE_SCOPE_ORG)`（见
#: `model_permissions_for`）；为空时才回落到这份硬编码映射，保持改动前行为。
#: owner / admin 为管理员（模型全量），member 只读；未加入成员名单（tenant_role
#: 为 None）→ 连 model.read 都没有。
_TENANT_ROLE_MODEL_PERMISSIONS: dict[str, frozenset[str]] = {
    "owner": frozenset(MODEL_PERMISSIONS),
    "admin": frozenset(MODEL_PERMISSIONS),
    "member": frozenset({MODEL_PERM_READ}),
}


def role_permissions(
    db: Session,
    role_code: Optional[str],
    *,
    scope: Optional[str] = None,
    tenant_id: Optional[int] = None,
) -> frozenset[str]:
    """某个角色拥有哪些权限。

    从 `role_permissions` 表读（角色 → 权限是数据，改一处全局生效）；
    表缺失或查询失败时回落到 `_BUILTIN_ROLE_PERMISSIONS`。

    `scope` 可选：给了就只取该作用域（`Role.scope`）下的角色，未给则不加过滤。

    `tenant_id` 可选：给了就只取「内置角色（`tenant_id` 为空）+ 该租户自定义
    角色」。**判权时应当传**：`roles` 表上的唯一索引是
    `uq_role_tenant_code (tenant_id, code)` —— 只保证**同租户内** code 唯一，
    MySQL 里 NULL 互不相等，所以内置与租户之间、两个租户之间都可能出现同名
    code（`create_role` 的查重只挡住了走 API 的路径，数据库层没有兜底）。
    不传租户就会把同名角色**在多个租户上的权限并成一份**，等于把别家配的
    高权限角色借给了自己人。不传（None）保持旧口径，供不关心租户的调用方用。

    **回落方向很重要**：查不到时用**内置表**，而不是返回空集或全集 ——
    前者会让 owner 也失去权限，后者是安全漏洞。
    """
    code = str(role_code or "").strip()
    if not code:
        return frozenset()
    try:
        from app.models.tenant import Role, RolePermission

        # **不能只查内置角色**（tenant_id IS NULL）—— 自定义角色也要能取到权限，
        # 否则租户建了角色、授了权，实际却没有任何权限。
        stmt = (
            select(RolePermission.permission_code)
            .join(Role, Role.id == RolePermission.role_id)
            .where(Role.code == code)
            .order_by(Role.tenant_id.is_(None).desc())   # 同名时内置优先
        )
        if scope is not None:
            stmt = stmt.where(Role.scope == scope)
        if tenant_id is not None:
            stmt = stmt.where(
                or_(Role.tenant_id.is_(None), Role.tenant_id == int(tenant_id))
            )
        rows = db.scalars(stmt).all()
        if rows:
            return frozenset(str(r) for r in rows)
    except Exception:  # noqa: BLE001 - 表未建 / 查询失败：回落内置表
        log.warning("读取角色权限失败，回落内置表：role=%s", code, exc_info=True)
    return _BUILTIN_ROLE_PERMISSIONS.get(code, frozenset())


def has_kb_permission(
    db: Session, kb, ctx: "PermissionContext", permission: str
) -> bool:
    """知识库维度的权限判定 —— 所有 KB 相关判断的统一入口。

    判定顺序（与改动前的 can_write_kb / can_manage_kb 逐条等价）：
    1. 超级管理员 / 库所有者 → 全部权限
    2. **无主库**（`owner_id` 为空）→ 本组织的所有者 / 管理员代管
    3. 否则查该用户在这个库的成员角色，再看角色有没有这个权限
    4. 不是成员 → 没有这个权限

    **成员角色（`kb_members.role`，即 editor 等）只授予写权限**（能否上传内容 /
    管理库），**读权限完全由知识库可见性（visibility / scope_id / owner_id）决定**、
    不经过这里 —— 所以"谁能读这个库"要靠**可见范围**来设，不存在「只读成员」这一档
    （2026-10-13 移除了 viewer：它只带 kb.read，而读判定从不查成员表，无事可做）。
    想收回某人权限就**移除成员**，而不是降级成某个"只读"角色。

    第 2 条是「孤儿资源」的兜底，**不能省**：`owner_id` 是「自己人」的唯一凭据，
    一旦为空，这个库对所有人（平台超管除外）都变成只读 —— 而且**连自救都做不到**，
    因为「加成员」走的是 `can_manage_kb`，同样为假，组织里没人能把它恢复可用。

    历史上 `owner_id` 为空有两条来源：① 迁移 0021 新增该列时只回填了
    `knowledge_import_tasks`，存量库没回填；② 删除成员时曾把它置空
    （现已改为转交，见 `users.delete_user`）。实测症状就是「自己建的库
    突然不能导入知识了」。交给本组织所有者 / 管理员代管，是为了让这种库
    始终有一条可治理路径，而不是永久锁死。

    **代管必须限定在「库所属租户」内**（`kb.tenant_id == ctx.tenant_id`）：
    原先这一条只看 `ctx.tenant_role`，不看库归谁 —— 而 `tenant_role` 是用户在
    **自己租户**里的角色。于是任何租户的 owner / admin，只要能把一个
    `tenant_id` 为空（存量脏数据）且无主的库读出来（`can_read_row` 对
    `tenant_id IS NULL` 是放行的，那是存量兼容红线），就能直接接管它、
    改它、删它。租户归属拿不准时**不放权**，交给平台超管处理。
    """
    if ctx.is_superuser or getattr(kb, "owner_id", None) == ctx.user_id:
        return True
    # 无主库：由**本库所属租户**的所有者 / 管理员代管（tenant_role 来自 tenant_members）
    kb_tenant = getattr(kb, "tenant_id", None)
    if (
        not getattr(kb, "owner_id", None)
        and kb_tenant is not None
        and int(kb_tenant) == int(ctx.tenant_id)
        and ctx.tenant_role in KB_TAKEOVER_TENANT_ROLES
    ):
        return True
    role = kb_write_role(db, kb.id, ctx.user_id, tenant_id=ctx.tenant_id)
    if role is None:
        return False
    return permission in role_permissions(db, role, tenant_id=ctx.tenant_id)


def can_write_kb(db: Session, kb, ctx: "PermissionContext") -> bool:
    """内容写权限（上传文档 / 改抓取配置 / 触发同步）：
    owner / editor 成员 / 超级管理员。

    同租户但**不是成员**的用户只读 —— "能读"来自可见范围（可见性档位），
    与是不是成员无关；成员身份只加"写/管理"。没有"只读成员"这一档（见
    `KB_ROLE_EDITOR` 处说明），想收回写权限就移除成员。
    """
    return has_kb_permission(db, kb, ctx, KB_PERM_CONTENT_WRITE)


def can_manage_kb(db: Session, kb, ctx: "PermissionContext") -> bool:
    """库管理权限（改名 / 删除 / 成员管理）：owner / 超级管理员。
    editor 只授内容写权限，不给库管理——避免编辑者可删库或安插成员。

    这条约束现在由数据表达：`role_permissions` 里 editor **没有** kb.manage。
    """
    return has_kb_permission(db, kb, ctx, KB_PERM_MANAGE)


def model_permissions_for(db: Session, ctx: "PermissionContext") -> frozenset[str]:
    """当前用户对模型中心持有的权限集合。

    - 平台超管：全量（模型是全局资源，超管本就是平台运维角色）；
    - 显式指定了模型角色（`ctx.org_role_code`）：从该 org 域角色取权限，
      与 `MODEL_PERMISSIONS` 取交集（org 角色理论上只承载 model.*，取交集是
      防线，防止误配的 kb.* 混进来当成模型权限）；
    - 否则：回落 `_TENANT_ROLE_MODEL_PERMISSIONS`（owner/admin 全量、member
      只读）；无组织角色 = 空集（连查看都没有）。
    """
    if ctx.is_superuser:
        return frozenset(MODEL_PERMISSIONS)
    org_role_code = str(ctx.org_role_code or "").strip()
    if org_role_code:
        return role_permissions(
            db, org_role_code, scope=ROLE_SCOPE_ORG, tenant_id=ctx.tenant_id
        ) & frozenset(MODEL_PERMISSIONS)
    return _TENANT_ROLE_MODEL_PERMISSIONS.get(str(ctx.tenant_role or ""), frozenset())


def has_model_permission(
    db: Session, ctx: "PermissionContext", permission: str
) -> bool:
    """模型维度的权限判定 —— 所有模型端点与前端菜单/按钮的统一入口。"""
    return permission in model_permissions_for(db, ctx)


def record_audit(
    db: Session, *, tenant_id: int, actor_id: int, action: str,
    target: str = "", detail: Optional[dict] = None,
) -> None:
    """写一条权限变更审计。

    **审计失败不能拖垮主流程** —— 权限本身已经改成功了，记不下日志是次要问题，
    所以这里吞异常只记 warning。但**调用方不该省这一步**：
    这是出了安全问题后唯一能追溯的东西，写入成本极低。
    """
    import json as _json

    try:
        from app.models.tenant import PermissionAudit

        db.add(PermissionAudit(
            tenant_id=int(tenant_id), actor_id=int(actor_id), action=str(action),
            target=str(target or "")[:255],
            detail=_json.dumps(detail or {}, ensure_ascii=False),
        ))
        db.commit()
    except Exception:  # noqa: BLE001
        db.rollback()
        log.warning("写权限审计失败：action=%s target=%s", action, target, exc_info=True)


def grant_kb_role(
    db: Session, *, kb_id: int, user_id: int, role: str,
    tenant_id: int, granted_by: int,
) -> None:
    """给用户授知识库角色（写 grants）。

    与 `KbMember` 的写入是**双写**：调用方两边都写，过渡期两表并存。
    这里只负责新表，写失败不抛异常 —— 旧表写成功了权限仍然生效
    （读取侧是 union），不让新表的问题影响主流程。

    **角色是单值语义**（与 `kb_members` 的 `uq_kb_member` 一致）：写入前先把该
    用户在该库上的**其它角色整份清掉**。不清的话「换一个角色」只会在 grants 里
    多出一行，而 union 仍会取到权限更高的那一个 —— 表现就是接口返回成功、
    成员列表也照着显示新角色，实际权限却一点没收回（实测踩过）。

    角色查找认「内置角色 + **本租户**自定义角色」：只认内置的话，租户自建的
    kb 角色根本写不进 grants（旧表写进去了、新表没有），双写在读到该角色时
    还会因为两表不一致而放大困惑。
    """
    try:
        from app.models.tenant import Grant, Role

        role_id = db.scalar(
            select(Role.id)
            .where(
                Role.code == role,
                or_(Role.tenant_id.is_(None), Role.tenant_id == int(tenant_id)),
            )
            .order_by(Role.tenant_id.is_(None).desc())   # 同名时内置优先
        )
        if role_id is None:
            log.warning("角色不存在，跳过 grants 写入：role=%s", role)
            return
        # 先清该用户在该库上的其它角色（整份替换，见上面的 docstring）
        db.execute(
            delete(Grant).where(
                Grant.subject_type == "user",
                Grant.subject_id == int(user_id),
                Grant.resource_type == "kb",
                Grant.resource_id == int(kb_id),
                Grant.role_id != int(role_id),
            )
        )
        existing = db.scalar(
            select(Grant).where(
                Grant.subject_type == "user",
                Grant.subject_id == int(user_id),
                Grant.resource_type == "kb",
                Grant.resource_id == int(kb_id),
                Grant.role_id == int(role_id),
            )
        )
        if existing is None:
            db.add(Grant(
                tenant_id=int(tenant_id), subject_type="user",
                subject_id=int(user_id), resource_type="kb",
                resource_id=int(kb_id), role_id=int(role_id),
                granted_by=int(granted_by),
            ))
            db.commit()
            record_audit(
                db, tenant_id=int(tenant_id), actor_id=int(granted_by),
                action="grant", target=f"kb:{kb_id}:user:{user_id}",
                detail={"role": role},
            )
        else:
            db.commit()
    except Exception:  # noqa: BLE001 - 新表写失败不影响旧表已生效的权限
        db.rollback()
        log.warning("写 grants 失败（旧表已生效）：kb_id=%s user_id=%s",
                    kb_id, user_id, exc_info=True)


def revoke_kb_role(
    db: Session, *, kb_id: int, user_id: int, actor_id: Optional[int] = None
) -> None:
    """撤销用户在某知识库的全部授权（清 grants 里该用户该库的所有行）。

    `actor_id` 是**执行撤销的人**（调用方的 `ctx.user_id`）。不传时回落到被撤
    用户本人 —— 那只是「管理员操作」这一事实拿不到时的兜底，会把审计记成
    「自己撤自己」，所以调用方应当传。审计是出事以后唯一能追溯的东西。
    """
    try:
        from app.models.tenant import Grant

        rows = db.scalars(
            select(Grant).where(
                Grant.subject_type == "user",
                Grant.subject_id == int(user_id),
                Grant.resource_type == "kb",
                Grant.resource_id == int(kb_id),
            )
        ).all()
        if rows:
            tenant = int(rows[0].tenant_id)
            for row in rows:
                db.delete(row)
            db.commit()
            record_audit(
                db, tenant_id=tenant,
                actor_id=int(actor_id if actor_id is not None else user_id),
                action="revoke", target=f"kb:{kb_id}:user:{user_id}",
            )
        else:
            db.commit()
    except Exception:  # noqa: BLE001
        db.rollback()
        log.warning("清 grants 失败：kb_id=%s user_id=%s", kb_id, user_id, exc_info=True)


def visibility_choices() -> list[dict[str, str]]:
    """可见范围的可选项（前端选择器与后端校验共用一份文案）。"""
    return [
        {"value": VISIBILITY_PUBLIC_TENANT, "label": "组织内公开"},
        {"value": VISIBILITY_SCOPE, "label": "指定组织（部门 / 团队）"},
        {"value": VISIBILITY_PRIVATE, "label": "仅自己可见"},
    ]
