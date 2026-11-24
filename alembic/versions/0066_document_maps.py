"""文档知识地图。

Revision ID: 0066_document_maps
Revises: 0065_import_content_hash
Create Date: 2026-11-06

每份导入任务一份地图：目录、章节摘要、表格目录、文档简报。
智能体通过工具读取，不把整篇文档塞进 prompt。
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0066_document_maps"
down_revision: str = "0065_import_content_hash"
branch_labels = None
depends_on = None

_TABLE = "knowledge_document_maps"


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if _TABLE in set(inspector.get_table_names()):
        return
    op.create_table(
        _TABLE,
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("tenant_id", sa.Integer(), nullable=True),
        sa.Column("kb_id", sa.Integer(), nullable=False),
        sa.Column("task_id", sa.String(length=32), nullable=False),
        sa.Column(
            "status", sa.String(length=16), nullable=False, server_default="building"
        ),
        sa.Column("version", sa.String(length=64), nullable=False, server_default="1"),
        sa.Column("brief", sa.Text(), nullable=False),
        sa.Column("outline_json", sa.Text(), nullable=False),
        sa.Column("sections_json", sa.Text(), nullable=False),
        sa.Column("tables_json", sa.Text(), nullable=False),
        sa.Column("model_name", sa.String(length=128), nullable=True),
        sa.Column("error_message", sa.String(length=500), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()
        ),
        sa.UniqueConstraint("task_id", name="uq_document_map_task"),
    )
    op.create_index("ix_document_maps_tenant_id", _TABLE, ["tenant_id"])
    op.create_index("ix_document_maps_kb_id", _TABLE, ["kb_id"])
    op.create_index("ix_document_maps_task_id", _TABLE, ["task_id"])


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if _TABLE not in set(inspector.get_table_names()):
        return
    op.drop_table(_TABLE)
