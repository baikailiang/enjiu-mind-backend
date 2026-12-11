"""删除「模型角色」功能：校内角色授权表与 model.authorize 权限码。

该功能已无意义：模型的使用不再按校内角色判定（运行时只看启用 / 归属 /
企业授权），页面上的角色授权只剩展示。数据已核为空表，直接删除。

- drop table `model_role_grants`；
- 清掉权限目录里的 `model.authorize`，以及角色上引用它的 role_permissions 行。

Revision ID: 0107_drop_model_role_grants
Revises: 0106_model_school_enabled
Create Date: 2026-12-10
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0107_drop_model_role_grants"
down_revision: str = "0106_model_school_enabled"
branch_labels = None
depends_on = None

PERMISSION_CODE = "model.authorize"


def upgrade() -> None:
    op.drop_table("model_role_grants")
    op.execute(
        sa.text(
            "DELETE FROM role_permissions WHERE permission_code = :c"
        ).bindparams(c=PERMISSION_CODE)
    )
    op.execute(
        sa.text("DELETE FROM permissions WHERE code = :c").bindparams(c=PERMISSION_CODE)
    )


def downgrade() -> None:
    op.create_table(
        "model_role_grants",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("tenant_id", sa.Integer(), nullable=False),
        sa.Column("model_id", sa.Integer(), nullable=False),
        sa.Column("role_id", sa.Integer(), nullable=False),
        sa.Column("granted_by", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("tenant_id", "model_id", "role_id", name="uq_model_role_grant"),
    )
    op.create_index("ix_model_role_grants_tenant", "model_role_grants", ["tenant_id"])
    op.create_index("ix_model_role_grants_model", "model_role_grants", ["model_id"])
    op.create_index("ix_model_role_grants_role", "model_role_grants", ["role_id"])

    bind = op.get_bind()
    exists = bind.execute(
        sa.text("SELECT 1 FROM permissions WHERE code = :c"), {"c": PERMISSION_CODE}
    ).first()
    if not exists:
        bind.execute(
            sa.text(
                "INSERT INTO permissions (code, resource, action, description, scoped) "
                "VALUES (:c, 'model', 'authorize', '授权模型给校内角色', 1)"
            ),
            {"c": PERMISSION_CODE},
        )
    role_ids = [
        int(row[0])
        for row in bind.execute(
            sa.text("SELECT id FROM roles WHERE scope = 'org'")
        ).all()
    ]
    for role_id in role_ids:
        taken = bind.execute(
            sa.text(
                "SELECT 1 FROM role_permissions "
                "WHERE role_id = :r AND permission_code = :c"
            ),
            {"r": role_id, "c": PERMISSION_CODE},
        ).first()
        if not taken:
            bind.execute(
                sa.text(
                    "INSERT INTO role_permissions (role_id, permission_code) "
                    "VALUES (:r, :c)"
                ),
                {"r": role_id, "c": PERMISSION_CODE},
            )
