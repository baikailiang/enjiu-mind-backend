"""Shared task recovery controls and project board metadata."""

import sqlalchemy as sa
from alembic import op

revision = "0099_collab_workflow"
down_revision = "0098_collab"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("agent_tasks", sa.Column("collab_stop_requested", sa.Boolean(), server_default="0", nullable=False))
    op.add_column("agent_tasks", sa.Column("collab_retry_of_id", sa.Integer(), nullable=True))
    with op.batch_alter_table("agent_tasks") as batch:
        batch.create_unique_constraint("uq_agent_tasks_collab_retry", ["collab_retry_of_id"])
        batch.create_index("ix_agent_tasks_collab_stop", ["collab_stop_requested", "status", "collab_dispatch_after"])
    op.add_column("collab_threads", sa.Column("board_status", sa.String(16), server_default="todo", nullable=False))
    op.add_column("collab_threads", sa.Column("assignee_id", sa.Integer(), nullable=True))
    op.add_column("collab_threads", sa.Column("due_on", sa.Date(), nullable=True))
    op.add_column("collab_threads", sa.Column("card_version", sa.Integer(), server_default="0", nullable=False))
    op.create_table(
        "collab_handoffs",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("thread_id", sa.String(32), sa.ForeignKey("collab_threads.id"), nullable=False),
        sa.Column("actor_id", sa.Integer(), nullable=False),
        sa.Column("from_user_id", sa.Integer(), nullable=True),
        sa.Column("to_user_id", sa.Integer(), nullable=True),
        sa.Column("last_completed_task_id", sa.Integer(), nullable=True),
        sa.Column("note", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
    )
    op.create_index("ix_collab_handoffs_thread_id", "collab_handoffs", ["thread_id"])


def downgrade():
    op.drop_table("collab_handoffs")
    with op.batch_alter_table("collab_threads") as batch:
        for column in ("card_version", "due_on", "assignee_id", "board_status"):
            batch.drop_column(column)
    with op.batch_alter_table("agent_tasks") as batch:
        batch.drop_index("ix_agent_tasks_collab_stop")
        batch.drop_constraint("uq_agent_tasks_collab_retry", type_="unique")
        batch.drop_column("collab_retry_of_id")
        batch.drop_column("collab_stop_requested")
