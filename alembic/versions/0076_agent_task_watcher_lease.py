"""任务事件消费租约：多 worker 下只允许一个进程消费同一任务。

Revision ID: 0076_agent_task_watcher_lease
Revises: 0075_agent_task_pending_input
Create Date: 2026-11-11
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0076_agent_task_watcher_lease"
down_revision: str = "0075_agent_task_pending_input"
branch_labels = None
depends_on = None

_TABLE = "agent_tasks"


def _columns() -> set[str]:
    return {column["name"] for column in sa.inspect(op.get_bind()).get_columns(_TABLE)}


def upgrade() -> None:
    columns = _columns()
    if "watcher_owner" not in columns:
        op.add_column(
            _TABLE,
            sa.Column(
                "watcher_owner",
                sa.String(length=128),
                nullable=True,
                comment="持有事件消费租约的进程标识",
            ),
        )
    if "watcher_lease_until" not in columns:
        op.add_column(
            _TABLE,
            sa.Column(
                "watcher_lease_until",
                sa.DateTime(),
                nullable=True,
                comment="事件消费租约到期时间；过期可被其他进程接管",
            ),
        )


def downgrade() -> None:
    columns = _columns()
    if "watcher_lease_until" in columns:
        op.drop_column(_TABLE, "watcher_lease_until")
    if "watcher_owner" in columns:
        op.drop_column(_TABLE, "watcher_owner")
