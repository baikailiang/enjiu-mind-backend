from sqlalchemy import BigInteger, Index, Integer, JSON, String
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base_class import Base


class DesktopMediaJob(Base):
    __tablename__ = "desktop_media_jobs"
    __table_args__ = (
        Index("ix_desktop_media_cache", "tenant_id", "user_id", "sha256", "suffix"),
        Index("ix_desktop_media_expiry", "expires_at"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    tenant_id: Mapped[int] = mapped_column(Integer)
    user_id: Mapped[int] = mapped_column(Integer)
    name: Mapped[str] = mapped_column(String(255))
    suffix: Mapped[str] = mapped_column(String(8))
    kind: Mapped[str] = mapped_column(String(8))
    sha256: Mapped[str] = mapped_column(String(64))
    source_key: Mapped[str | None] = mapped_column(String(255))
    state: Mapped[str] = mapped_column(String(16))
    progress: Mapped[int] = mapped_column(Integer)
    message: Mapped[str] = mapped_column(String(255))
    result: Mapped[dict | None] = mapped_column(JSON)
    expires_at: Mapped[int] = mapped_column(BigInteger)
