"""资料库团队空间：独立于协作项目，只服务桌面端资料库的团队资料。"""

from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Index, Integer, String, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base_class import Base


class LibraryTeam(Base):
    __tablename__ = "library_teams"
    __table_args__ = (
        UniqueConstraint("tenant_id", "name", name="uq_library_team_tenant_name"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    tenant_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    owner_id: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)


class LibraryTeamMember(Base):
    __tablename__ = "library_team_members"
    __table_args__ = (Index("ix_library_team_member_user", "user_id", "team_id"),)

    team_id: Mapped[str] = mapped_column(
        String(32), ForeignKey("library_teams.id"), primary_key=True
    )
    user_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    role: Mapped[str] = mapped_column(String(16), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)


class LibraryTeamFolder(Base):
    __tablename__ = "library_team_folders"
    __table_args__ = (
        UniqueConstraint("team_id", "parent_id", "name", name="uq_library_folder_sibling_name"),
        Index("ix_library_folder_team_parent", "team_id", "parent_id"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    team_id: Mapped[str] = mapped_column(
        String(32), ForeignKey("library_teams.id"), nullable=False
    )
    parent_id: Mapped[str] = mapped_column(String(32), nullable=False, default="", server_default="")
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    created_by: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now(), nullable=False
    )


class LibraryTeamFile(Base):
    __tablename__ = "library_team_files"
    __table_args__ = (
        UniqueConstraint("team_id", "folder_id", "name", name="uq_library_file_sibling_name"),
        UniqueConstraint("team_id", "uploader_id", "upload_id", name="uq_library_file_upload"),
        Index("ix_library_file_team_folder", "team_id", "folder_id"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    team_id: Mapped[str] = mapped_column(
        String(32), ForeignKey("library_teams.id"), nullable=False
    )
    folder_id: Mapped[str] = mapped_column(String(32), nullable=False, default="", server_default="")
    upload_id: Mapped[str] = mapped_column(String(64), nullable=False)
    name: Mapped[str] = mapped_column(String(180), nullable=False)
    mime: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    size: Mapped[int] = mapped_column(Integer, nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    storage_key: Mapped[str] = mapped_column(String(512), nullable=False)
    uploader_id: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now(), nullable=False
    )
