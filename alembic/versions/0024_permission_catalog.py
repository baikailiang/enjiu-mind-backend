"""权限目录 / 角色 / 角色权限三张表 + 内置角色灌入

Revision ID: 0024_permission_catalog
Revises: 0023_task_storage_keys
Create Date: 2026-09-29

把「谁能做什么」从代码搬进数据库。

**改动前**：「editor 能干什么」写在 permission_service 的 can_write_kb /
can_manage_kb 两个函数里 —— 想知道 editor 的权限得读代码。

**改动后**：角色 → 权限是数据。三张表：
- `permissions`       权限目录（系统里一共有哪些权限）
- `roles`             角色（tenant_id 为 NULL = 系统内置）
- `role_permissions`  角色拥有哪些权限

**内置角色的权限集合与改动前逐条等价**：
- owner  → kb.read + kb.content.write + kb.manage
- editor → kb.read + kb.content.write（**不含 kb.manage** —— 编辑者不能删库或安插成员）
- viewer → kb.read

表名与字段命名不带任何教育领域词汇，跨行业通用。
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0024_permission_catalog"
down_revision: Union[str, None] = "0023_task_storage_keys"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# 权限目录。code 用「资源.动作」，与行业无关
PERMISSIONS = [
    ("kb.read", "kb", "read", "查看知识库及其内容", True),
    ("kb.content.write", "kb", "write", "上传文档、修改抓取配置、触发同步", True),
    ("kb.manage", "kb", "manage", "改名、删除知识库、管理成员", True),
]

# 内置角色（tenant_id = NULL）
ROLES = [
    ("owner", "所有者", "创建者，拥有该知识库的全部权限", True),
    ("editor", "可编辑", "可上传文档与改配置，但不能删库或管理成员", True),
    ("viewer", "只读", "只能查看", True),
]

# 角色 → 权限。与改动前 can_write_kb / can_manage_kb 的判定等价
ROLE_PERMISSIONS = {
    "owner": ["kb.read", "kb.content.write", "kb.manage"],
    "editor": ["kb.read", "kb.content.write"],
    "viewer": ["kb.read"],
}


def upgrade() -> None:
    op.create_table(
        "permissions",
        sa.Column("code", sa.String(64), primary_key=True),
        sa.Column("resource", sa.String(32), nullable=False),
        sa.Column("action", sa.String(32), nullable=False),
        sa.Column("description", sa.String(255), nullable=False, server_default=""),
        sa.Column("scoped", sa.Boolean(), nullable=False, server_default=sa.text("1")),
    )
    op.create_index("ix_permissions_resource", "permissions", ["resource"])

    op.create_table(
        "roles",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("tenant_id", sa.Integer(), nullable=True),
        sa.Column("code", sa.String(64), nullable=False),
        sa.Column("name", sa.String(64), nullable=False),
        sa.Column("description", sa.String(255), nullable=False, server_default=""),
        sa.Column("is_builtin", sa.Boolean(), nullable=False, server_default=sa.text("0")),
        sa.UniqueConstraint("tenant_id", "code", name="uq_role_tenant_code"),
    )
    op.create_index("ix_roles_tenant_id", "roles", ["tenant_id"])

    op.create_table(
        "role_permissions",
        sa.Column("role_id", sa.Integer(), primary_key=True),
        sa.Column("permission_code", sa.String(64), primary_key=True),
    )

    # ── 灌入内置数据 ──
    permissions_tbl = sa.table(
        "permissions",
        sa.column("code", sa.String), sa.column("resource", sa.String),
        sa.column("action", sa.String), sa.column("description", sa.String),
        sa.column("scoped", sa.Boolean),
    )
    op.bulk_insert(permissions_tbl, [
        {"code": c, "resource": r, "action": a, "description": d, "scoped": s}
        for c, r, a, d, s in PERMISSIONS
    ])

    roles_tbl = sa.table(
        "roles",
        sa.column("id", sa.Integer), sa.column("tenant_id", sa.Integer),
        sa.column("code", sa.String), sa.column("name", sa.String),
        sa.column("description", sa.String), sa.column("is_builtin", sa.Boolean),
    )
    op.bulk_insert(roles_tbl, [
        {"id": i + 1, "tenant_id": None, "code": c, "name": n,
         "description": d, "is_builtin": b}
        for i, (c, n, d, b) in enumerate(ROLES)
    ])

    rp_tbl = sa.table(
        "role_permissions",
        sa.column("role_id", sa.Integer), sa.column("permission_code", sa.String),
    )
    role_id_by_code = {c: i + 1 for i, (c, _, _, _) in enumerate(ROLES)}
    op.bulk_insert(rp_tbl, [
        {"role_id": role_id_by_code[role], "permission_code": perm}
        for role, perms in ROLE_PERMISSIONS.items()
        for perm in perms
    ])


def downgrade() -> None:
    op.drop_table("role_permissions")
    op.drop_index("ix_roles_tenant_id", table_name="roles")
    op.drop_table("roles")
    op.drop_index("ix_permissions_resource", table_name="permissions")
    op.drop_table("permissions")
