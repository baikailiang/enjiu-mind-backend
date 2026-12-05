"""Pin project file revisions to individual collaboration turns."""

import sqlalchemy as sa
from alembic import op

revision = "0101_collab_task_files"
down_revision = "0100_collab_project_files"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("agent_tasks", sa.Column("collab_files_json", sa.Text(), nullable=True))


def downgrade():
    op.drop_column("agent_tasks", "collab_files_json")
