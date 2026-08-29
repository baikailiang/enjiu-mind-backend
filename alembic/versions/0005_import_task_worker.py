"""add worker_id and attempt_count to import tasks

Revision ID: 0005_import_task_worker
Revises: 0004_create_import_tasks
Create Date: 2026-08-24

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0005_import_task_worker"
down_revision: Union[str, None] = "0004_create_import_tasks"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "knowledge_import_tasks",
        sa.Column("worker_id", sa.String(length=128), nullable=True, comment="最近一次领取任务的 worker 标识"),
    )
    op.add_column(
        "knowledge_import_tasks",
        sa.Column(
            "attempt_count",
            sa.Integer(),
            nullable=False,
            server_default="0",
            comment="被投递执行的次数",
        ),
    )


def downgrade() -> None:
    op.drop_column("knowledge_import_tasks", "attempt_count")
    op.drop_column("knowledge_import_tasks", "worker_id")
