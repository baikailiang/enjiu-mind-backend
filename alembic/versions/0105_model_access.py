"""模型模块：平台授权 / 校内角色授权 / 接入测试记录。

新增三张表：

- `model_tenant_access`：平台模型对学校的授权状态与有效期；
- `model_role_grants`：本组织模型对校内 org 角色的授权；
- `model_test_results`：接入测试记录（错误已脱敏）。

同时把两个新权限码 `model.authorize` / `model.test` 登记进权限目录，并挂到
现有全部 org 域角色（内置 org_owner / org_admin 与租户自定义 org 角色）上。

按既定开发口径，本迁移**不做存量回填**：平台模型默认不授权给任何学校，
由平台超管在界面上逐条授权。

Revision ID: 0105_model_access
Revises: 0104_desktop_media
Create Date: 2026-12-09
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0105_model_access"
down_revision: str = "0104_desktop_media"
branch_labels = None
depends_on = None

NEW_PERMISSIONS = [
    ("model.authorize", "model", "authorize", "授权模型给学校 / 校内角色", True),
    ("model.test", "model", "test", "发起模型接入测试", True),
]


def upgrade() -> None:
    op.create_table(
        "model_tenant_access",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("tenant_id", sa.Integer(), nullable=False),
        sa.Column("model_id", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="authorized"),
        sa.Column("expires_at", sa.DateTime(), nullable=True),
        sa.Column("remark", sa.String(255), nullable=False, server_default=""),
        sa.Column("granted_by", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("tenant_id", "model_id", name="uq_model_tenant_access"),
    )
    op.create_index("ix_model_tenant_access_tenant", "model_tenant_access", ["tenant_id"])
    op.create_index("ix_model_tenant_access_model", "model_tenant_access", ["model_id"])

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

    op.create_table(
        "model_test_results",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("tenant_id", sa.Integer(), nullable=False),
        sa.Column("model_id", sa.Integer(), nullable=False),
        sa.Column("tested_by", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("success", sa.Boolean(), nullable=False, server_default=sa.text("0")),
        sa.Column("http_status", sa.Integer(), nullable=True),
        sa.Column("latency_ms", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("error", sa.String(500), nullable=False, server_default=""),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_model_test_results_tenant", "model_test_results", ["tenant_id"])
    op.create_index("ix_model_test_results_model", "model_test_results", ["model_id"])
    op.create_index(
        "ix_model_test_results_model_time", "model_test_results", ["model_id", "created_at"]
    )

    bind = op.get_bind()

    # 1. 权限目录登记（幂等）
    for code, resource, action, desc, scoped in NEW_PERMISSIONS:
        exists = bind.execute(
            sa.text("SELECT 1 FROM permissions WHERE code = :c"), {"c": code}
        ).first()
        if exists:
            continue
        bind.execute(
            sa.text(
                "INSERT INTO permissions (code, resource, action, description, scoped) "
                "VALUES (:c, :r, :a, :d, :s)"
            ),
            {"c": code, "r": resource, "a": action, "d": desc, "s": 1 if scoped else 0},
        )

    # 2. 现有全部 org 域角色补上新权限码（内置 + 租户自定义）
    role_ids = [
        int(row[0])
        for row in bind.execute(
            sa.text("SELECT id FROM roles WHERE scope = 'org'")
        ).all()
    ]
    for role_id in role_ids:
        for code, *_ in NEW_PERMISSIONS:
            exists = bind.execute(
                sa.text(
                    "SELECT 1 FROM role_permissions "
                    "WHERE role_id = :rid AND permission_code = :p"
                ),
                {"rid": role_id, "p": code},
            ).first()
            if exists:
                continue
            bind.execute(
                sa.text(
                    "INSERT INTO role_permissions (role_id, permission_code) "
                    "VALUES (:rid, :p)"
                ),
                {"rid": role_id, "p": code},
            )


def downgrade() -> None:
    bind = op.get_bind()
    codes = [code for code, *_ in NEW_PERMISSIONS]
    for code in codes:
        bind.execute(
            sa.text("DELETE FROM role_permissions WHERE permission_code = :p"),
            {"p": code},
        )
        bind.execute(sa.text("DELETE FROM permissions WHERE code = :c"), {"c": code})

    op.drop_table("model_test_results")
    op.drop_table("model_role_grants")
    op.drop_table("model_tenant_access")
