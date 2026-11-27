"""Personal OAuth bindings and single-use authorization attempts."""
from sqlalchemy import BigInteger, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base_class import Base


class DesktopConnectorBinding(Base):
    __tablename__ = "desktop_connector_bindings"
    __table_args__ = (UniqueConstraint("tenant_id", "user_id", "provider", name="uq_dc_owner"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    tenant_id: Mapped[int] = mapped_column(Integer)
    user_id: Mapped[int] = mapped_column(Integer)
    provider: Mapped[str] = mapped_column(String(32))
    status: Mapped[str] = mapped_column(String(24))
    account: Mapped[str] = mapped_column(String(128))
    credential: Mapped[str | None] = mapped_column(Text)
    attempt_id: Mapped[str | None] = mapped_column(String(36))
    last_activity: Mapped[int] = mapped_column(BigInteger)
    credential_version: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    revoke_requested_at: Mapped[int | None] = mapped_column(BigInteger)
    revoke_error: Mapped[str | None] = mapped_column(Text)


class DesktopConnectorAttempt(Base):
    __tablename__ = "desktop_connector_attempts"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    state_hash: Mapped[str] = mapped_column(String(64), unique=True)
    tenant_id: Mapped[int] = mapped_column(Integer, index=True)
    user_id: Mapped[int] = mapped_column(Integer)
    provider: Mapped[str] = mapped_column(String(32))
    verifier: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(24))
    expires_at: Mapped[int] = mapped_column(BigInteger, index=True)