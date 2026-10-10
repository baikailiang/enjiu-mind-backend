"""模型角色去掉「所有者」：删除内置 org_owner。

模型中心不再需要与知识库 owner 对应的「所有者(模型)」——`org_admin` 已覆盖
全部模型权限。0030 灌入的 org_owner 在这里删除：先清引用它的 grants /
role_permissions，再删角色行；并把成员上残留的 `org_role_code='org_owner'`
清空（这些成员回落 `tenant_role` 映射）。

Revision ID: 0031_drop_org_owner
Revises: 0030_role_scope_split
Create Date: 2026-10-10
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0031_drop_org_owner"
down_revision: str = "0030_role_scope_split"
branch_labels = None
depends_on = None

# 与 0030 中 org_owner 一致的权限集合（downgrade 时原样恢复）
ORG_OWNER_PERMS = ("model.read", "model.create", "model.update", "model.delete")


def _org_owner_id(bind):
    return bind.execute(
        sa.text("SELECT id FROM roles WHERE code = 'org_owner' AND tenant_id IS NULL")
    ).scalar()


def upgrade() -> None:
    bind = op.get_bind()

    # 成员上残留的 org_owner 指定清空（与角色是否存在无关，先做）
    bind.execute(sa.text(
        "UPDATE tenant_members SET org_role_code = NULL WHERE org_role_code = 'org_owner'"
    ))

    role_id = _org_owner_id(bind)
    if role_id is None:
        return
    bind.execute(sa.text("DELETE FROM grants WHERE role_id = :rid"), {"rid": role_id})
    bind.execute(
        sa.text("DELETE FROM role_permissions WHERE role_id = :rid"), {"rid": role_id}
    )
    bind.execute(sa.text("DELETE FROM roles WHERE id = :rid"), {"rid": role_id})


def downgrade() -> None:
    bind = op.get_bind()

    if _org_owner_id(bind) is not None:
        return
    bind.execute(sa.text(
        "INSERT INTO roles (tenant_id, code, name, description, is_builtin, scope) "
        "VALUES (NULL, 'org_owner', '所有者(模型)', '模型中心全部权限', 1, 'org')"
    ))
    role_id = _org_owner_id(bind)
    for perm in ORG_OWNER_PERMS:
        bind.execute(
            sa.text(
                "INSERT INTO role_permissions (role_id, permission_code) "
                "VALUES (:rid, :p)"
            ),
            {"rid": role_id, "p": perm},
        )