"""Cloud collaboration projects, memberships and shared task threads."""

import sqlalchemy as sa
from alembic import op

revision = "0098_collab"
down_revision = "0097_connector_market"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "collab_projects",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("tenant_id", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("owner_id", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
    )
    op.create_index("ix_collab_projects_tenant_id", "collab_projects", ["tenant_id"])
    op.create_table(
        "collab_project_members",
        sa.Column("project_id", sa.String(32), sa.ForeignKey("collab_projects.id"), primary_key=True),
        sa.Column("user_id", sa.Integer(), primary_key=True),
        sa.Column("role", sa.String(16), nullable=False),
    )
    op.create_index("ix_collab_member_user", "collab_project_members", ["user_id", "project_id"])
    op.create_table(
        "collab_threads",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("project_id", sa.String(32), sa.ForeignKey("collab_projects.id"), nullable=False),
        sa.Column("title", sa.String(160), nullable=False),
        sa.Column("created_by", sa.Integer(), nullable=False),
        sa.Column("next_turn", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
    )
    op.create_index("ix_collab_threads_project_id", "collab_threads", ["project_id"])
    op.add_column("agent_tasks", sa.Column("collab_thread_id", sa.String(32), nullable=True))
    op.add_column("agent_tasks", sa.Column("collab_dispatch_after", sa.Integer(), nullable=True))
    with op.batch_alter_table("agent_tasks") as batch:
        batch.create_foreign_key(
            "fk_agent_tasks_collab_thread", "collab_threads", ["collab_thread_id"], ["id"]
        )
        batch.create_unique_constraint("uq_agent_tasks_collab_turn", ["collab_thread_id", "turn_index"])
        batch.create_index("ix_agent_tasks_collab_queue", ["status", "collab_dispatch_after"])


def downgrade():
    with op.batch_alter_table("agent_tasks") as batch:
        batch.drop_index("ix_agent_tasks_collab_queue")
        batch.drop_constraint("uq_agent_tasks_collab_turn", type_="unique")
        batch.drop_constraint("fk_agent_tasks_collab_thread", type_="foreignkey")
        batch.drop_column("collab_dispatch_after")
        batch.drop_column("collab_thread_id")
    op.drop_table("collab_threads")
    op.drop_table("collab_project_members")
    op.drop_table("collab_projects")
