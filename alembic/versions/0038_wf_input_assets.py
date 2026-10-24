"""工作流运行输入的用户上传资产表。

纯新增一张表，不改动既有表：
- 文档 / 图片先上传为短期资产，运行输入只带 `asset://id`；
- 执行器按 tenant_id + workflow_id 复核，过期后拒绝；
- 对象存储 key 记录在本表，过期清理时连带删除对象。

Revision ID: 0038_wf_input_assets
Revises: 0037_rag_conversations
Create Date: 2026-10-21
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0038_wf_input_assets"
down_revision: str = "0037_rag_conversations"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "wf_input_assets",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True, comment="主键"),
        sa.Column("tenant_id", sa.Integer(), nullable=False, comment="所属租户"),
        sa.Column("workflow_id", sa.Integer(), nullable=False, comment="所属工作流"),
        sa.Column("uploader_id", sa.Integer(), nullable=False, comment="上传人用户ID"),
        sa.Column("kind", sa.String(length=16), nullable=False, comment="document / image"),
        sa.Column("original_name", sa.String(length=255), nullable=False, comment="原始文件名"),
        sa.Column("content_type", sa.String(length=128), nullable=False, comment="实际内容类型"),
        sa.Column("size_bytes", sa.Integer(), nullable=False, comment="存储后的字节数"),
        sa.Column("sha256", sa.String(length=64), nullable=False, comment="内容指纹"),
        sa.Column("storage_key", sa.String(length=512), nullable=False, comment="对象存储 key"),
        sa.Column("expires_at", sa.DateTime(), nullable=False, comment="过期时间"),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now(), comment="创建时间"),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now(), comment="更新时间"),
        sa.UniqueConstraint("storage_key", name="uq_wf_input_assets_storage_key"),
        comment="工作流运行输入的用户上传资产",
    )
    op.create_index(
        "ix_wf_input_assets_tenant_workflow",
        "wf_input_assets",
        ["tenant_id", "workflow_id", "created_at"],
    )
    op.create_index("ix_wf_input_assets_expires", "wf_input_assets", ["expires_at"])


def downgrade() -> None:
    op.drop_index("ix_wf_input_assets_expires", table_name="wf_input_assets")
    op.drop_index("ix_wf_input_assets_tenant_workflow", table_name="wf_input_assets")
    op.drop_table("wf_input_assets")
