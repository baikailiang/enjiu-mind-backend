"""知识库目录文件夹与文档归属。

Revision ID: 0061_knowledge_folders
Revises: 0060_chunk_parent_content
Create Date: 2026-11-03
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0061_knowledge_folders"
down_revision: str = "0060_chunk_parent_content"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())
    if "knowledge_folders" not in tables:
        op.create_table(
            "knowledge_folders",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True, comment="主键"),
            sa.Column("tenant_id", sa.Integer(), nullable=True, comment="所属租户"),
            sa.Column("kb_id", sa.Integer(), nullable=False, comment="知识库 ID"),
            sa.Column("parent_id", sa.Integer(), nullable=True, comment="父文件夹"),
            sa.Column("name", sa.String(length=128), nullable=False, comment="文件夹名称"),
            sa.Column("sort_order", sa.Integer(), nullable=False, server_default="0", comment="排序"),
            sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False, comment="创建时间"),
            sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False, comment="更新时间"),
            sa.UniqueConstraint("kb_id", "parent_id", "name", name="uq_kb_folder_name"),
        )
        op.create_index("ix_knowledge_folders_tenant", "knowledge_folders", ["tenant_id"])
        op.create_index("ix_knowledge_folders_kb", "knowledge_folders", ["kb_id"])
        op.create_index("ix_knowledge_folders_parent", "knowledge_folders", ["parent_id"])

    columns = {column["name"] for column in inspector.get_columns("knowledge_import_tasks")}
    if "folder_id" not in columns:
        op.add_column(
            "knowledge_import_tasks",
            sa.Column("folder_id", sa.Integer(), nullable=True, comment="目录文件夹；空表示根目录"),
        )
        op.create_index("ix_import_tasks_folder", "knowledge_import_tasks", ["folder_id"])
    if "sort_order" not in columns:
        op.add_column(
            "knowledge_import_tasks",
            sa.Column("sort_order", sa.Integer(), nullable=False, server_default="0", comment="目录内排序"),
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    columns = {column["name"] for column in inspector.get_columns("knowledge_import_tasks")}
    if "sort_order" in columns:
        op.drop_column("knowledge_import_tasks", "sort_order")
    if "folder_id" in columns:
        op.drop_index("ix_import_tasks_folder", table_name="knowledge_import_tasks")
        op.drop_column("knowledge_import_tasks", "folder_id")
    if "knowledge_folders" in set(inspector.get_table_names()):
        op.drop_index("ix_knowledge_folders_parent", table_name="knowledge_folders")
        op.drop_index("ix_knowledge_folders_kb", table_name="knowledge_folders")
        op.drop_index("ix_knowledge_folders_tenant", table_name="knowledge_folders")
        op.drop_table("knowledge_folders")
