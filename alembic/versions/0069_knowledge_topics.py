"""智能专题：自动归纳、归属与整理任务。

Revision ID: 0069_knowledge_topics
Revises: 0068_tenant_agent_engines
Create Date: 2026-11-09

专题与手动目录正交：目录保持原样，专题由后台聚类生成，
支持人工改名/移动/合并，重建时保留人工调整。
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0069_knowledge_topics"
down_revision: str = "0068_tenant_agent_engines"
branch_labels = None
depends_on = None


def _has_table(name: str) -> bool:
    return name in set(sa.inspect(op.get_bind()).get_table_names())


def upgrade() -> None:
    if not _has_table("knowledge_topics"):
        op.create_table(
            "knowledge_topics",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("tenant_id", sa.Integer(), nullable=True),
            sa.Column("kb_id", sa.Integer(), nullable=False),
            sa.Column("name", sa.String(length=64), nullable=False),
            sa.Column("description", sa.Text(), nullable=False),
            sa.Column("keywords_json", sa.Text(), nullable=False),
            sa.Column(
                "source", sa.String(length=16), nullable=False, server_default="auto"
            ),
            sa.Column(
                "name_locked",
                sa.Boolean(),
                nullable=False,
                server_default=sa.false(),
            ),
            sa.Column("centroid_json", sa.Text(), nullable=False),
            sa.Column("doc_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("cover_task_id", sa.String(length=32), nullable=True),
            sa.Column(
                "status", sa.String(length=16), nullable=False, server_default="active"
            ),
            sa.Column(
                "created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()
            ),
            sa.Column(
                "updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()
            ),
        )
        op.create_index("ix_knowledge_topics_tenant_id", "knowledge_topics", ["tenant_id"])
        op.create_index("ix_knowledge_topics_kb_id", "knowledge_topics", ["kb_id"])
        op.create_index("ix_knowledge_topics_status", "knowledge_topics", ["status"])
        op.create_index(
            "ix_knowledge_topics_cover_task_id",
            "knowledge_topics",
            ["cover_task_id"],
        )

    if not _has_table("knowledge_topic_documents"):
        op.create_table(
            "knowledge_topic_documents",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("tenant_id", sa.Integer(), nullable=True),
            sa.Column("kb_id", sa.Integer(), nullable=False),
            sa.Column("topic_id", sa.Integer(), nullable=False),
            sa.Column("task_id", sa.String(length=32), nullable=False),
            sa.Column("score", sa.Float(), nullable=False, server_default="0"),
            sa.Column(
                "source", sa.String(length=16), nullable=False, server_default="auto"
            ),
            sa.Column(
                "created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()
            ),
            sa.UniqueConstraint("task_id", name="uq_topic_document_task"),
        )
        op.create_index(
            "ix_knowledge_topic_documents_tenant_id",
            "knowledge_topic_documents",
            ["tenant_id"],
        )
        op.create_index(
            "ix_knowledge_topic_documents_kb_id",
            "knowledge_topic_documents",
            ["kb_id"],
        )
        op.create_index(
            "ix_knowledge_topic_documents_topic_id",
            "knowledge_topic_documents",
            ["topic_id"],
        )
        op.create_index(
            "ix_knowledge_topic_documents_task_id",
            "knowledge_topic_documents",
            ["task_id"],
        )

    if not _has_table("knowledge_topic_jobs"):
        op.create_table(
            "knowledge_topic_jobs",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("tenant_id", sa.Integer(), nullable=True),
            sa.Column("kb_id", sa.Integer(), nullable=False),
            sa.Column("batch_id", sa.String(length=32), nullable=True),
            sa.Column(
                "mode",
                sa.String(length=16),
                nullable=False,
                server_default="incremental",
            ),
            sa.Column(
                "status",
                sa.String(length=16),
                nullable=False,
                server_default="queued",
            ),
            sa.Column("progress", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("total", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("processed", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("error_message", sa.String(length=500), nullable=True),
            sa.Column(
                "created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()
            ),
            sa.Column(
                "updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()
            ),
            sa.Column("finished_at", sa.DateTime(), nullable=True),
        )
        op.create_index(
            "ix_knowledge_topic_jobs_tenant_id", "knowledge_topic_jobs", ["tenant_id"]
        )
        op.create_index("ix_knowledge_topic_jobs_kb_id", "knowledge_topic_jobs", ["kb_id"])
        op.create_index(
            "ix_knowledge_topic_jobs_batch_id", "knowledge_topic_jobs", ["batch_id"]
        )
        op.create_index(
            "ix_knowledge_topic_jobs_status", "knowledge_topic_jobs", ["status"]
        )


def downgrade() -> None:
    op.drop_table("knowledge_topic_jobs")
    op.drop_table("knowledge_topic_documents")
    op.drop_table("knowledge_topics")
