"""拆分 tenant_members 表，让 wf_tenant_members 回归 workflow 模块专属。

历史上「一个人属于哪个组织」的组织内成员关系被两套体系共用：
平台级 Tenant.id 体系（Tenant 表，tenants.id）和工作流级 WfTenant.id 体系
（WfTenant 表，wf_tenants.id）。两套表独立自增，却共用 wf_tenant_members
这一张表，导致 tenant_id 在这张表里有双重语义 —— 读的时候到底是 Tenant.id
还是 WfTenant.id 完全取决于调用方是谁（permission_service 读 Tenant.id，
workflow_service 读 WfTenant.id）。

本迁移把"平台级 Tenant.id 体系的组织成员关系"从 wf_tenant_members 里抽出来，
新建独立的 tenant_members 表。workflow 模块继续用 wf_tenant_members，互不干扰。

字段完全对齐，唯一区别是 tenant_id 的语义：
- wf_tenant_members.tenant_id  →  WfTenant.id  （工作流模块独占）
- tenant_members.tenant_id     →  Tenant.id    （设置/权限/用户管理）

Revision ID: 0028_tenant_members_split
Revises: 0027_tenant_description
Create Date: 2026-10-08
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0028_tenant_members_split"
down_revision: str = "0027_tenant_description"
branch_labels = None
depends_on = None


def _table_exists(name: str) -> bool:
    bind = op.get_bind()
    return sa.inspect(bind).has_table(name)


def upgrade() -> None:
    # 1. 建 tenant_members 表
    if not _table_exists("tenant_members"):
        op.create_table(
            "tenant_members",
            sa.Column("id", sa.Integer(), autoincrement=True, nullable=False, comment="主键"),
            sa.Column("tenant_id", sa.Integer(), nullable=False, comment="组织（Tenant.id）"),
            sa.Column("user_id", sa.Integer(), nullable=False, comment="用户"),
            sa.Column("role", sa.String(length=32), nullable=False, server_default="member",
                      comment="组织内角色：owner / admin / member"),
            sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(),
                      nullable=False, comment="加入时间"),
            sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], name="fk_tenant_members_tenant"),
            sa.ForeignKeyConstraint(["user_id"], ["users.id"], name="fk_tenant_members_user"),
            sa.PrimaryKeyConstraint("id", name="pk_tenant_members"),
            sa.UniqueConstraint("tenant_id", "user_id", name="uq_tenant_member"),
        )
        op.create_index("ix_tenant_members_user", "tenant_members", ["user_id"])

    # 2. 回填历史数据：wf_tenant_members 里 tenant_id 属于 Tenant 表的行
    #    （即历史上被跨模块复用时塞进去的记录）复制过来。
    op.execute(
        sa.text(
            """
            INSERT INTO tenant_members (tenant_id, user_id, role, created_at)
            SELECT wtm.tenant_id, wtm.user_id, wtm.role, wtm.created_at
            FROM wf_tenant_members wtm
            WHERE wtm.tenant_id IN (SELECT id FROM tenants)
              AND NOT EXISTS (
                  SELECT 1 FROM tenant_members tm
                  WHERE tm.tenant_id = wtm.tenant_id AND tm.user_id = wtm.user_id
              )
            """
        )
    )


def downgrade() -> None:
    op.drop_index("ix_tenant_members_user", table_name="tenant_members")
    op.drop_table("tenant_members")
