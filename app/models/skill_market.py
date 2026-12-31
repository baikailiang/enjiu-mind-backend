"""技能市场：独立于既有业务技能包（skill_pack）的 SKILL.md 技能目录。

技能包本体是 ZIP（根目录 SKILL.md + 可选 resources/），文件存对象存储，
这里只放索引、版本与安装遥测。与 app/models/skill_pack.py 是两套完全
独立的表，互不引用。
"""

from datetime import datetime
from typing import Optional

from sqlalchemy import DateTime, Integer, String, Text, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base_class import Base

ITEM_STATUS_DRAFT = "draft"
ITEM_STATUS_PENDING = "pending"
ITEM_STATUS_PUBLISHED = "published"
ITEM_STATUS_DISABLED = "disabled"
ITEM_STATUS_VALUES = (
    ITEM_STATUS_DRAFT,
    ITEM_STATUS_PENDING,
    ITEM_STATUS_PUBLISHED,
    ITEM_STATUS_DISABLED,
)

VERSION_STATUS_PENDING = "pending"
VERSION_STATUS_PUBLISHED = "published"
VERSION_STATUS_REJECTED = "rejected"
VERSION_STATUS_VALUES = (
    VERSION_STATUS_PENDING,
    VERSION_STATUS_PUBLISHED,
    VERSION_STATUS_REJECTED,
)

VISIBILITY_TENANT = "tenant"
VISIBILITY_PUBLIC = "public"
VISIBILITY_VALUES = (VISIBILITY_TENANT, VISIBILITY_PUBLIC)

INSTALL_STATUS_INSTALLED = "installed"
INSTALL_STATUS_UNINSTALLED = "uninstalled"
INSTALL_STATUS_VALUES = (INSTALL_STATUS_INSTALLED, INSTALL_STATUS_UNINSTALLED)


class SkillMarketItem(Base):
    """一个技能条目；slug 是稳定标识，也是桌面端本地技能目录名。"""

    __tablename__ = "skill_market_items"
    __table_args__ = (
        UniqueConstraint("tenant_id", "slug", name="uq_skill_market_item_tenant_slug"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[Optional[int]] = mapped_column(
        Integer, nullable=True, index=True, comment="所属租户；NULL 表示平台公共"
    )
    slug: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False, default="")
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    category: Mapped[str] = mapped_column(String(40), nullable=False, default="")
    tags_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    visibility: Mapped[str] = mapped_column(
        String(16), nullable=False, default=VISIBILITY_TENANT
    )
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default=ITEM_STATUS_PUBLISHED, index=True
    )
    latest_version: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    install_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    publisher_name: Mapped[str] = mapped_column(String(80), nullable=False, default="")
    origin_kind: Mapped[str] = mapped_column(String(16), nullable=False, default="local")
    source_school_code: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    source_school_name: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    origin_slug: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    created_by: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now(), nullable=False
    )


class SkillMarketVersion(Base):
    """不可变版本；ZIP 只追加不覆盖，存储 key 由 item + semver 推导。"""

    __tablename__ = "skill_market_versions"
    __table_args__ = (
        UniqueConstraint("item_id", "semver", name="uq_skill_market_version_semver"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    item_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    semver: Mapped[str] = mapped_column(String(32), nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    fingerprint: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    size: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    file_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    prompt_chars: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    allowed_tools_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    changelog: Mapped[str] = mapped_column(Text, nullable=False, default="")
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default=VERSION_STATUS_PUBLISHED, index=True
    )
    published_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)


class SkillMarketInstall(Base):
    """安装遥测；客户端仍以自己的安装状态为准，这里做运营统计与幂等。"""

    __tablename__ = "skill_market_installs"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id", "user_id", "device_id", "item_id",
            name="uq_skill_market_install_device",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    user_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    device_id: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    item_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    version: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default=INSTALL_STATUS_INSTALLED
    )
    installed_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False
    )
    last_seen_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now(), nullable=False
    )
