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

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.models.tenant import (
    DEFAULT_TENANT_ID,
    KB_ROLE_EDITOR,
    KB_ROLE_VIEWER,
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
            return scope_id is not None and scope_id in self.org_scopes
        if visibility == VISIBILITY_PRIVATE:
            return owner_id is not None and owner_id == self.user_id
        # 认不出的可见性值：按公开处理（宁可多显示也不让存量不可查）
        return True

    def can_manage_row(self, *, owner_id: Optional[int]) -> bool:
        """编辑 / 删除权限：所有者或超级管理员。"""
        return self.is_superuser or owner_id == self.user_id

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

    return PermissionContext(
        user_id=user_id,
        tenant_id=tenant_id,
        is_superuser=is_superuser,
        org_scopes=org_scopes,
        tenant_role=_load_tenant_role(db, user_id, tenant_id),
    )


def _load_tenant_role(db: Session, user_id: int, tenant_id: int) -> Optional[str]:
    """用户在**本组织**成员表里的角色（owner / admin / member；无记录为 None）。

    这是「组织管理员」判定的数据源：成员管理 / 组织架构 / 角色 / 审计这批
    管理端点对 owner、admin 开放（见 deps.require_org_admin）。
    读取失败按无角色处理 —— 宁可少放开管理权限，也不能误放开。
    """
    if user_id <= 0:
        return None
    try:
        from app.models.workflow import WfTenantMember

        return db.scalar(
            select(WfTenantMember.role).where(
                WfTenantMember.user_id == user_id,
                WfTenantMember.tenant_id == tenant_id,
            )
        )
    except Exception:  # noqa: BLE001
        log.warning(
            "解析用户组织角色失败，按普通成员处理：user_id=%s", user_id, exc_info=True
        )
        return None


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


def kb_write_role(db: Session, kb_id: int, user_id: int) -> Optional[str]:
    """用户在某知识库的成员角色（editor/viewer）；非成员返回 None。

    **过渡期两表 union**：`grants`（新）和 `kb_members`（旧）任一命中即算成员，
    两者都有时取权限更高的那个（editor > viewer）。

    为什么是 union 而不是「以新表为准」：迁移前后写入侧是**双写**，
    但万一有一边漏了（比如迁移没跑、或某条路径只写了旧表），
    union 能保证**不会因为表不同步而丢掉已有的权限** ——
    权限判定的失败方向必须朝「不放权」走。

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

    # editor 优先：同时命中两个角色时取权限更大的
    if KB_ROLE_EDITOR in codes:
        return KB_ROLE_EDITOR
    if KB_ROLE_VIEWER in codes:
        return KB_ROLE_VIEWER
    return None


# ── 权限码（与 permissions 表里登记的 code 一致）─────────────────────────
#
# 用「资源.动作」的通用形式，不带任何教育领域词汇。
KB_PERM_READ = "kb.read"
KB_PERM_CONTENT_WRITE = "kb.content.write"
KB_PERM_MANAGE = "kb.manage"

#: 内置角色的权限集合 —— **兜底用**。
#:
#: 正常情况下从 `role_permissions` 表读；表还没建（迁移未跑）或查询失败时
#: 回落到这份表，保证权限判定**永远不会因为缺表而放开**。
#: 内容与 0024 迁移灌入的完全一致。
_BUILTIN_ROLE_PERMISSIONS: dict[str, frozenset[str]] = {
    "owner": frozenset({KB_PERM_READ, KB_PERM_CONTENT_WRITE, KB_PERM_MANAGE}),
    "editor": frozenset({KB_PERM_READ, KB_PERM_CONTENT_WRITE}),
    "viewer": frozenset({KB_PERM_READ}),
}


def role_permissions(db: Session, role_code: Optional[str]) -> frozenset[str]:
    """某个角色拥有哪些权限。

    从 `role_permissions` 表读（角色 → 权限是数据，改一处全局生效）；
    表缺失或查询失败时回落到 `_BUILTIN_ROLE_PERMISSIONS`。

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
        # 不加租户过滤是安全的：角色码全局唯一（建角色时会对内置和本租户都查重）。
        rows = db.scalars(
            select(RolePermission.permission_code)
            .join(Role, Role.id == RolePermission.role_id)
            .where(Role.code == code)
            .order_by(Role.tenant_id.is_(None).desc())   # 同名时内置优先
        ).all()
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
    2. 否则查该用户在这个库的成员角色，再看角色有没有这个权限
    3. 不是成员 → 没有这个权限（读权限由 visibility 三档控制，不走这里）
    """
    if ctx.is_superuser or getattr(kb, "owner_id", None) == ctx.user_id:
        return True
    role = kb_write_role(db, kb.id, ctx.user_id)
    if role is None:
        return False
    return permission in role_permissions(db, role)


def can_write_kb(db: Session, kb, ctx: "PermissionContext") -> bool:
    """内容写权限（上传文档 / 改抓取配置 / 触发同步）：
    owner / editor 成员 / 超级管理员。viewer 与无成员关系的同租户用户只读。
    """
    return has_kb_permission(db, kb, ctx, KB_PERM_CONTENT_WRITE)


def can_manage_kb(db: Session, kb, ctx: "PermissionContext") -> bool:
    """库管理权限（改名 / 删除 / 成员管理）：owner / 超级管理员。
    editor 只授内容写权限，不给库管理——避免编辑者可删库或安插成员。

    这条约束现在由数据表达：`role_permissions` 里 editor **没有** kb.manage。
    """
    return has_kb_permission(db, kb, ctx, KB_PERM_MANAGE)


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
    """
    try:
        from app.models.tenant import Grant, Role

        role_id = db.scalar(
            select(Role.id).where(Role.code == role, Role.tenant_id.is_(None))
        )
        if role_id is None:
            log.warning("角色不存在，跳过 grants 写入：role=%s", role)
            return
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


def revoke_kb_role(db: Session, *, kb_id: int, user_id: int) -> None:
    """撤销用户在某知识库的全部授权（清 grants 里该用户该库的所有行）。"""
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
                db, tenant_id=tenant, actor_id=int(user_id),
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
