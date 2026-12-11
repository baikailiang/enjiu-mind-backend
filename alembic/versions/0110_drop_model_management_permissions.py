"""删除「模型管理权限」：model.* 权限码与 org 域模型角色下线。

学校管理端的模型模块改为按「学校管理员（tenant_members.role = owner/admin）」
放行，不再维护细粒度权限码。删除范围：

- `permissions` 里 resource='model' 的 5 行（kb 的 3 行保留）；
- `roles` 里 scope='org' 的角色（org_admin / org_member，以及可能存在的自定义 org 角色）；
- 引用这些角色的 `role_permissions` / `grants` 行（当前 grants 为空，兜底清理）；
- `tenant_members.org_role_code` 列（成员不再持有模型角色）。

`permissions` / `roles` / `role_permissions` 三张表 kb 域仍在使用，只删行不删表。

Revision ID: 0110_drop_model_management_permissions
Revises: 0109_drop_user_is_superuser
Create Date: 2026-12-10
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0110_drop_model_management_permissions"
down_revision: str = "0109_drop_user_is_superuser"
branch_labels = None
depends_on = None

MODEL_PERMISSIONS = [
    ("model.read", "read", "查看模型中心与模型列表"),
    ("model.create", "create", "新增模型"),
    ("model.update", "update", "修改模型、设为默认"),
    ("model.delete", "delete", "删除模型"),
    ("model.test", "test", "对模型发起接入测试"),
]

ORG_ROLES = [
    ("org_admin", "模型管理员", "模型中心全部权限",
     [c for c, *_ in MODEL_PERMISSIONS]),
    ("org_member", "模型成员", "仅可查看模型中心",
     ["model.read", "model.test"]),
]


def _has_column(bind, table: str, column: str) -> bool:
    return column in {c["name"] for c in sa.inspect(bind).get_columns(table)}


def upgrade() -> None:
    bind = op.get_bind()

    # 1. 引用 org 角色的授权 / 权限行先清理（外键语义在服务层，这里直接按 id）
    bind.execute(sa.text(
        "DELETE FROM role_permissions WHERE role_id IN "
        "(SELECT id FROM roles WHERE scope = 'org')"
    ))
    bind.execute(sa.text(
        "DELETE FROM grants WHERE role_id IN "
        "(SELECT id FROM roles WHERE scope = 'org')"
    ))

    # 2. model.* 权限码（含历史遗留的其他角色引用）
    bind.execute(sa.text(
        "DELETE FROM role_permissions WHERE permission_code LIKE 'model.%'"
    ))
    bind.execute(sa.text("DELETE FROM permissions WHERE resource = 'model'"))

    # 3. org 域角色本身
    bind.execute(sa.text("DELETE FROM roles WHERE scope = 'org'"))

    # 4. 成员不再持有模型角色
    if _has_column(bind, "tenant_members", "org_role_code"):
        bind.execute(sa.text("UPDATE tenant_members SET org_role_code = NULL"))
        op.drop_column("tenant_members", "org_role_code")


def downgrade() -> None:
    bind = op.get_bind()

    if not _has_column(bind, "tenant_members", "org_role_code"):
        op.add_column(
            "tenant_members",
            sa.Column(
                "org_role_code", sa.String(64), nullable=True,
                comment="模型（组织域）角色 code；空=回落组织角色映射",
            ),
        )

    for code, action, desc in MODEL_PERMISSIONS:
        taken = bind.execute(
            sa.text("SELECT 1 FROM permissions WHERE code = :c"), {"c": code}
        ).first()
        if not taken:
            bind.execute(
                sa.text(
                    "INSERT INTO permissions (code, resource, action, description, scoped) "
                    "VALUES (:c, 'model', :a, :d, 1)"
                ),
                {"c": code, "a": action, "d": desc},
            )

    for code, name, desc, perms in ORG_ROLES:
        role_id = bind.execute(
            sa.text(
                "SELECT id FROM roles WHERE code = :c AND tenant_id IS NULL"
            ),
            {"c": code},
        ).scalar()
        if role_id is None:
            bind.execute(
                sa.text(
                    "INSERT INTO roles (tenant_id, code, name, description, is_builtin, scope) "
                    "VALUES (NULL, :c, :n, :d, 1, 'org')"
                ),
                {"c": code, "n": name, "d": desc},
            )
            role_id = bind.execute(
                sa.text(
                    "SELECT id FROM roles WHERE code = :c AND tenant_id IS NULL"
                ),
                {"c": code},
            ).scalar()
        for perm in perms:
            taken = bind.execute(
                sa.text(
                    "SELECT 1 FROM role_permissions "
                    "WHERE role_id = :r AND permission_code = :p"
                ),
                {"r": role_id, "p": perm},
            ).first()
            if not taken:
                bind.execute(
                    sa.text(
                        "INSERT INTO role_permissions (role_id, permission_code) "
                        "VALUES (:r, :p)"
                    ),
                    {"r": role_id, "p": perm},
                )
