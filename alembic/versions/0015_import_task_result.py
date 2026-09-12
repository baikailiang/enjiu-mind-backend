"""add import task result details (chunks/vectors/models)"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0015_import_task_result"
down_revision: Union[str, None] = "0014_url_sync_state"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _add_column(table: str, column: sa.Column) -> None:
    inspector = sa.inspect(op.get_bind())
    names = {item["name"] for item in inspector.get_columns(table)}
    if column.name not in names:
        op.add_column(table, column)


def upgrade() -> None:
    _add_column(
        "knowledge_import_tasks",
        sa.Column(
            "result_json",
            sa.Text(),
            nullable=True,
            comment="任务结果详情（JSON）：分块/向量数量、各阶段使用的模型",
        ),
    )


def downgrade() -> None:
    # Downgrade is intentionally conservative for mixed-version deployments.
    pass
