"""Library team spaces (independent from collaboration projects)."""

import sqlalchemy as sa
from alembic import op

revision = "0103_library_teams"
down_revision = "0102_collab_repository"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "library_teams",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("tenant_id", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("owner_id", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("tenant_id", "name", name="uq_library_team_tenant_name"),
    )
    op.create_index("ix_library_teams_tenant_id", "library_teams", ["tenant_id"])

    op.create_table(
        "library_team_members",
        sa.Column("team_id", sa.String(32), sa.ForeignKey("library_teams.id"), primary_key=True),
        sa.Column("user_id", sa.Integer(), primary_key=True),
        sa.Column("role", sa.String(16), nullable=False),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
    )
    op.create_index(
        "ix_library_team_member_user", "library_team_members", ["user_id", "team_id"]
    )

    op.create_table(
        "library_team_folders",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("team_id", sa.String(32), sa.ForeignKey("library_teams.id"), nullable=False),
        sa.Column("parent_id", sa.String(32), nullable=False, server_default=""),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("created_by", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("team_id", "parent_id", "name", name="uq_library_folder_sibling_name"),
    )
    op.create_index(
        "ix_library_folder_team_parent", "library_team_folders", ["team_id", "parent_id"]
    )

    op.create_table(
        "library_team_files",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("team_id", sa.String(32), sa.ForeignKey("library_teams.id"), nullable=False),
        sa.Column("folder_id", sa.String(32), nullable=False, server_default=""),
        sa.Column("upload_id", sa.String(64), nullable=False),
        sa.Column("name", sa.String(180), nullable=False),
        sa.Column("mime", sa.String(128), nullable=False, server_default=""),
        sa.Column("size", sa.Integer(), nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("storage_key", sa.String(512), nullable=False),
        sa.Column("uploader_id", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("team_id", "folder_id", "name", name="uq_library_file_sibling_name"),
        sa.UniqueConstraint("team_id", "uploader_id", "upload_id", name="uq_library_file_upload"),
    )
    op.create_index("ix_library_file_team_folder", "library_team_files", ["team_id", "folder_id"])


def downgrade():
    op.drop_table("library_team_files")
    op.drop_table("library_team_folders")
    op.drop_table("library_team_members")
    op.drop_table("library_teams")
