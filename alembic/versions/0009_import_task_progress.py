"""import_tasks: record processing stage and progress

Revision ID: 0009_import_task_progress
Revises: 0008_ai_models_modality
Create Date: 2026-09-09
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0009_import_task_progress"
down_revision: Union[str, None] = "0008_ai_models_modality"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "knowledge_import_tasks",
        sa.Column(
            "current_stage",
            sa.String(length=32),
            nullable=False,
            server_default="queued",
            comment="当前处理阶段",
        ),
    )
    op.add_column(
        "knowledge_import_tasks",
        sa.Column(
            "progress",
            sa.Integer(),
            nullable=False,
            server_default="0",
            comment="处理进度百分比",
        ),
    )
    op.add_column(
        "knowledge_import_tasks",
        sa.Column(
            "stage_message",
            sa.String(length=255),
            nullable=True,
            comment="当前阶段说明",
        ),
    )


def downgrade() -> None:
    op.drop_column("knowledge_import_tasks", "stage_message")
    op.drop_column("knowledge_import_tasks", "progress")
    op.drop_column("knowledge_import_tasks", "current_stage")
