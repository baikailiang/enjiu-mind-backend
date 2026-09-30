"""grants 表：通用的「主体 × 角色 × 资源范围」授权

Revision ID: 0025_grants
Revises: 0024_permission_catalog
Create Date: 2026-09-29

把 `kb_members`（用户 × 知识库 × editor/viewer 的特例）升级成通用授权模型。

**为什么通用**：`subject_type` / `resource_type` 都是字符串 ——
将来给「工作流」「模型」授权不用加表，只加一行数据。

**迁移是双向兼容的**：
- 已有 `kb_members` 数据**全部搬进 grants**（role 映射到 roles.id）
- `kb_members` 表**保留**，读取侧在过渡期做 union，写入侧双写
- 回滚（downgrade）只删 grants，kb_members 原样还在，不会丢权限
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0025_grants"
down_revision: Union[str, None] = "0024_permission_catalog"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "grants",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("tenant_id", sa.Integer(), nullable=False),
        sa.Column("subject_type", sa.String(16), nullable=False, server_default="user"),
        sa.Column("subject_id", sa.Integer(), nullable=False),
        sa.Column("resource_type", sa.String(32), nullable=False),
        sa.Column("resource_id", sa.Integer(), nullable=True),
        sa.Column("role_id", sa.Integer(), nullable=False),
        sa.Column("granted_by", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("granted_at", sa.DateTime(), nullable=False,
                  server_default=sa.func.now()),
        sa.Column("expires_at", sa.DateTime(), nullable=True),
        sa.UniqueConstraint(
            "subject_type", "subject_id", "resource_type", "resource_id", "role_id",
            name="uq_grant_subject_resource_role",
        ),
    )
    op.create_index("ix_grants_tenant_id", "grants", ["tenant_id"])
    op.create_index("ix_grants_subject_id", "grants", ["subject_id"])
    op.create_index("ix_grants_resource_type", "grants", ["resource_type"])
    op.create_index("ix_grants_resource_id", "grants", ["resource_id"])

    # ── 把已有的 kb_members 搬过来 ──
    #
    # role 是字符串（editor/viewer），要换成 roles.id；
    # tenant_id 取知识库的租户（kb_members 本身不带租户）；
    # granted_by 用知识库的 owner_id（谁建的库谁就是授权人）。
    op.execute("""
        INSERT IGNORE INTO grants
            (tenant_id, subject_type, subject_id, resource_type, resource_id,
             role_id, granted_by, granted_at)
        SELECT
            COALESCE(k.tenant_id, 1), 'user', m.user_id, 'kb', m.kb_id,
            r.id, COALESCE(k.owner_id, 0), NOW()
        FROM kb_members m
        JOIN roles r ON r.code = m.role AND r.tenant_id IS NULL
        LEFT JOIN knowledge_bases k ON k.id = m.kb_id
    """)


def downgrade() -> None:
    op.drop_index("ix_grants_resource_id", table_name="grants")
    op.drop_index("ix_grants_resource_type", table_name="grants")
    op.drop_index("ix_grants_subject_id", table_name="grants")
    op.drop_index("ix_grants_tenant_id", table_name="grants")
    op.drop_table("grants")
