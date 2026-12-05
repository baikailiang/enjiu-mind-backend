"""Repository binding, isolated task queue, and reviewed deliveries."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.mysql import MEDIUMTEXT

revision = "0102_collab_repository"
down_revision = "0101_collab_task_files"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("collab_projects", sa.Column("repository", sa.String(180)))
    op.add_column("collab_projects", sa.Column("repository_branch", sa.String(150)))
    op.create_table(
        "collab_repo_jobs",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("thread_id", sa.String(32), sa.ForeignKey("collab_threads.id"), nullable=False),
        sa.Column("tenant_id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("request_id", sa.String(32), nullable=False),
        sa.Column("repository", sa.String(180), nullable=False),
        sa.Column("branch", sa.String(150), nullable=False),
        sa.Column("base_sha", sa.String(40), nullable=False),
        sa.Column("spec_json", sa.Text(), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("lease_until", sa.Integer(), nullable=False),
        sa.Column("lease_token", sa.String(32)),
        sa.Column("patch", sa.Text().with_variant(MEDIUMTEXT(), "mysql")),
        sa.Column("changes_json", sa.Text().with_variant(MEDIUMTEXT(), "mysql")),
        sa.Column("patch_digest", sa.String(64)),
        sa.Column("test_status", sa.String(20)),
        sa.Column("test_output", sa.Text()),
        sa.Column("error", sa.String(500)),
        sa.Column("approved_by", sa.Integer()),
        sa.Column("pr_url", sa.String(500)),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("thread_id", "user_id", "request_id", name="uq_collab_repo_request"),
    )
    op.create_index("ix_collab_repo_dispatch", "collab_repo_jobs", ["status", "lease_until"])
    op.create_index("ix_collab_repo_thread", "collab_repo_jobs", ["thread_id", "created_at"])


def downgrade():
    op.drop_table("collab_repo_jobs")
    op.drop_column("collab_projects", "repository_branch")
    op.drop_column("collab_projects", "repository")
