"""专家市场：独立于技能包 / 知识广场的服务端专家目录。

专家包本体是 `enjiu-expert-1` tar.gz（plugin.json + agents/*.md + skills +
resources），文件存对象存储，这里只存索引、版本、授权与安装记录。
"""

from datetime import datetime
from typing import Optional

from sqlalchemy import DateTime, Integer, String, Text, UniqueConstraint, func
from sqlalchemy.dialects.mysql import MEDIUMTEXT
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base_class import Base

ITEM_STATUS_DRAFT = "draft"
ITEM_STATUS_PUBLISHED = "published"
ITEM_STATUS_DISABLED = "disabled"
ITEM_STATUS_VALUES = (ITEM_STATUS_DRAFT, ITEM_STATUS_PUBLISHED, ITEM_STATUS_DISABLED)

VISIBILITY_TENANT = "tenant"
VISIBILITY_PUBLIC = "public"
VISIBILITY_VALUES = (VISIBILITY_TENANT, VISIBILITY_PUBLIC)

ACCESS_FREE = "free"
ACCESS_TENANT = "tenant"
ACCESS_SUBSCRIPTION = "subscription"
ACCESS_PAID = "paid"
ACCESS_KIND_VALUES = (ACCESS_FREE, ACCESS_TENANT, ACCESS_SUBSCRIPTION, ACCESS_PAID)


class ExpertMarketItem(Base):
    """一个专家条目；bundle 是稳定标识，也是本地插件目录名。"""

    __tablename__ = "expert_market_items"
    __table_args__ = (
        UniqueConstraint("tenant_id", "bundle", name="uq_expert_market_item_tenant_bundle"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[Optional[int]] = mapped_column(
        Integer, nullable=True, index=True, comment="所属租户；NULL 表示平台公共"
    )
    bundle: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    display_name: Mapped[str] = mapped_column(String(60), nullable=False, default="")
    profession: Mapped[str] = mapped_column(String(40), nullable=False, default="")
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    category: Mapped[str] = mapped_column(String(40), nullable=False, default="")
    tags_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    resource_id: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    visibility: Mapped[str] = mapped_column(
        String(16), nullable=False, default=VISIBILITY_TENANT
    )
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default=ITEM_STATUS_PUBLISHED, index=True
    )
    access_policy_json: Mapped[str] = mapped_column(Text, nullable=False, default='{"kind":"free"}')
    latest_version_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    install_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    favorite_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_by: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    publisher_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    publisher_name: Mapped[str] = mapped_column(String(80), nullable=False, default="")
    origin_kind: Mapped[str] = mapped_column(String(16), nullable=False, default="local")
    source_school_code: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    source_school_name: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    origin_slug: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now(), nullable=False
    )


class ExpertMarketVersion(Base):
    """不可变版本；包内容只追加，不覆盖。"""

    __tablename__ = "expert_market_versions"
    __table_args__ = (
        UniqueConstraint("item_id", "semver", name="uq_expert_market_version_semver"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    item_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    semver: Mapped[str] = mapped_column(String(32), nullable=False)
    storage_key: Mapped[str] = mapped_column(String(500), nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    fingerprint: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    size: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    file_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    prompt_chars: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    plugin_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    agent_md: Mapped[str] = mapped_column(Text().with_variant(MEDIUMTEXT(), "mysql", "mariadb"), nullable=False, default="")
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="published", index=True
    )
    changelog: Mapped[str] = mapped_column(Text, nullable=False, default="")
    review_note: Mapped[str] = mapped_column(Text, nullable=False, default="")
    published_by: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False
    )
    published_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)


class ExpertMarketEntitlement(Base):
    """订阅 / 付费 / 租户授权的凭据。免费与租户授权不必落行。"""

    __tablename__ = "expert_market_entitlements"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    item_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    user_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    kind: Mapped[str] = mapped_column(String(16), nullable=False, default=ACCESS_SUBSCRIPTION)
    source: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    granted_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False
    )
    expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)


class ExpertMarketInstall(Base):
    """安装遥测，用于授权依据与运营统计；客户端仍以自己的安装状态为准。"""

    __tablename__ = "expert_market_installs"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id", "user_id", "device_id", "item_id",
            name="uq_expert_market_install_device",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    user_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    device_id: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    item_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    version: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="installed")
    installed_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False
    )
    last_seen_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now(), nullable=False
    )


class ExpertShareCode(Base):
    """分享码：只做安装入口，不携带授权（付费专家仍需 entitlement）。"""

    __tablename__ = "expert_share_codes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    code: Mapped[str] = mapped_column(String(32), nullable=False, unique=True, index=True)
    item_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    version: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    created_by: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    max_uses: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    uses: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False
    )


class ExpertMarketRecommendation(Base):
    """管理员维护的场景化推荐；同一专家只保留一条。"""

    __tablename__ = "expert_market_recommendations"
    __table_args__ = (
        UniqueConstraint("item_id", name="uq_expert_market_recommendation_item"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    item_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    scenario: Mapped[str] = mapped_column(String(40), nullable=False, default="")
    priority: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    note: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    created_by: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False
    )
