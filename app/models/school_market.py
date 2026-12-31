from datetime import datetime
from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, LargeBinary, String, Text, UniqueConstraint
from sqlalchemy.dialects.mysql import LONGBLOB, MEDIUMTEXT
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base_class import Base


class SchoolMarketDraft(Base):
    """Editable configuration for one market item and its published revision."""

    __tablename__ = "school_market_drafts"

    slug: Mapped[str] = mapped_column(String(49), primary_key=True)
    tenant_id: Mapped[int] = mapped_column(Integer, index=True)
    kind: Mapped[str] = mapped_column(String(12))
    name: Mapped[str] = mapped_column(String(120))
    config: Mapped[str] = mapped_column(Text().with_variant(MEDIUMTEXT(), "mysql", "mariadb"), default="{}")
    package: Mapped[bytes | None] = mapped_column(LargeBinary().with_variant(LONGBLOB(), "mysql", "mariadb"))
    revision: Mapped[int] = mapped_column(Integer, default=1)
    published_revision: Mapped[int] = mapped_column(Integer, default=0)
    version: Mapped[str] = mapped_column(String(32), default="")
    enabled: Mapped[bool] = mapped_column(Boolean, default=False)


class SchoolMarketRole(Base):
    __tablename__ = "school_market_roles"
    __table_args__ = (UniqueConstraint("slug", "role_id", name="uq_school_market_role"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    slug: Mapped[str] = mapped_column(ForeignKey("school_market_drafts.slug", ondelete="CASCADE"), index=True)
    role_id: Mapped[int] = mapped_column(ForeignKey("roles.id", ondelete="CASCADE"))


class SchoolMarketRelease(Base):
    __tablename__ = "school_market_releases"

    slug: Mapped[str] = mapped_column(ForeignKey("school_market_drafts.slug", ondelete="CASCADE"), primary_key=True)
    version: Mapped[str] = mapped_column(String(32), primary_key=True)
    config: Mapped[str] = mapped_column(Text().with_variant(MEDIUMTEXT(), "mysql", "mariadb"))

class SchoolMarketBundledSkill(Base):
    """Expert draft child: normalized skill ZIP bytes and digest."""

    __tablename__ = "school_market_bundled_skills"

    slug: Mapped[str] = mapped_column(
        ForeignKey("school_market_drafts.slug", ondelete="CASCADE"), primary_key=True
    )
    skill_id: Mapped[str] = mapped_column(String(48), primary_key=True)
    name: Mapped[str] = mapped_column(String(120), default="")
    version: Mapped[str] = mapped_column(String(32), default="1.0.0")
    tools: Mapped[str] = mapped_column(Text, default="[]")
    content: Mapped[bytes] = mapped_column(
        LargeBinary().with_variant(LONGBLOB(), "mysql", "mariadb"), nullable=False
    )
    digest: Mapped[str] = mapped_column(String(64), default="")


class SchoolMarketEnterpriseUpload(Base):
    """已发布学校能力上传企业端公共池的同步状态。"""

    __tablename__ = "school_market_enterprise_uploads"
    __table_args__ = (
        UniqueConstraint("tenant_id", "slug", name="uq_school_market_enterprise_upload"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    slug: Mapped[str] = mapped_column(
        ForeignKey("school_market_drafts.slug", ondelete="CASCADE"), nullable=False
    )
    version: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    digest: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    pool_id: Mapped[str] = mapped_column(String(40), nullable=False, default="")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="uploaded")
    error_message: Mapped[str] = mapped_column(String(500), nullable=False, default="")
    uploaded_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    updated_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
