"""Shared project files and independent copies of task artifacts."""

import sqlalchemy as sa
from alembic import op

revision = "0100_collab_project_files"
down_revision = "0099_collab_workflow"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "collab_project_files",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("project_id", sa.String(32), sa.ForeignKey("collab_projects.id"), nullable=False),
        sa.Column("uploader_id", sa.Integer(), nullable=False),
        sa.Column("request_id", sa.String(32)),
        sa.Column("name", sa.String(180), nullable=False),
        sa.Column("mime", sa.String(128), nullable=False),
        sa.Column("size", sa.Integer(), nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("storage_key", sa.String(512), nullable=False),
        sa.Column("source_thread_id", sa.String(32)),
        sa.Column("source_artifact_id", sa.Integer()),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column("removed_at", sa.DateTime()),
        sa.UniqueConstraint("project_id", "uploader_id", "request_id", name="uq_collab_file_request"),
        sa.UniqueConstraint("project_id", "source_artifact_id", name="uq_collab_file_artifact"),
    )
    op.create_index("ix_collab_files_project_visible", "collab_project_files", ["project_id", "removed_at", "created_at"])


def downgrade():
    op.drop_table("collab_project_files")
