"""通用连接器市场 + OAuth broker 的持久化模型。

与 `app/models/desktop_connector.py`（GitHub 专用代理）完全独立：那边一张表
只服务一个 provider，这里是「任意 MCP 连接器」的目录、版本、安装遥测与
OAuth 绑定/一次性授权事务。

连接器包本体是 ZIP（根目录 plugin.json + mcp.json），文件存对象存储；
库里只放索引、版本元数据、遥测与加密凭据。服务端**只校验和存储**包，
不执行包内任何脚本。

OAuth 凭据（access / refresh token、PKCE verifier）一律用 secret_box
加密后落库，明文只在一次请求的内存里出现。
"""

from datetime import datetime
from typing import Optional

from sqlalchemy import DateTime, Integer, String, Text, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base_class import Base

# ── 条目 / 版本状态 ─────────────────────────────────────────────────────────
ITEM_STATUS_PUBLISHED = "published"
ITEM_STATUS_DISABLED = "disabled"
ITEM_STATUS_VALUES = (ITEM_STATUS_PUBLISHED, ITEM_STATUS_DISABLED)

VERSION_STATUS_PUBLISHED = "published"
VERSION_STATUS_REJECTED = "rejected"
VERSION_STATUS_VALUES = (VERSION_STATUS_PUBLISHED, VERSION_STATUS_REJECTED)

#: 可见性：tenant = 仅发布者租户；public = 平台公共（只有平台超管可发布）
VISIBILITY_TENANT = "tenant"
VISIBILITY_PUBLIC = "public"
VISIBILITY_VALUES = (VISIBILITY_TENANT, VISIBILITY_PUBLIC)

# ── 安装遥测 ────────────────────────────────────────────────────────────────
INSTALL_STATUS_INSTALLED = "installed"
INSTALL_STATUS_UNINSTALLED = "uninstalled"
INSTALL_STATUS_VALUES = (INSTALL_STATUS_INSTALLED, INSTALL_STATUS_UNINSTALLED)

# ── OAuth 绑定 / 授权事务状态 ──────────────────────────────────────────────
BINDING_STATUS_CONNECTED = "connected"
#: token 刷新被上游拒绝（invalid_grant）后置为该状态：本地不再保留可用 token
BINDING_STATUS_REAUTHORIZE = "reauthorize"
BINDING_STATUS_VALUES = (BINDING_STATUS_CONNECTED, BINDING_STATUS_REAUTHORIZE)

ATTEMPT_STATUS_PENDING = "pending"
ATTEMPT_STATUS_COMPLETED = "completed"
ATTEMPT_STATUS_FAILED = "failed"
ATTEMPT_STATUS_CANCELLED = "cancelled"
ATTEMPT_STATUS_EXPIRED = "expired"
ATTEMPT_STATUS_VALUES = (
    ATTEMPT_STATUS_PENDING,
    ATTEMPT_STATUS_COMPLETED,
    ATTEMPT_STATUS_FAILED,
    ATTEMPT_STATUS_CANCELLED,
    ATTEMPT_STATUS_EXPIRED,
)


class ConnectorMarketItem(Base):
    """一个连接器条目；slug 是稳定标识，也是桌面端本地连接器目录名。

    tenant_id 为 NULL 表示平台公共条目（只有平台超管可发布）。
    """

    __tablename__ = "connector_market_items"
    __table_args__ = (
        UniqueConstraint("tenant_id", "slug", name="uq_connector_market_item_tenant_slug"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[Optional[int]] = mapped_column(
        Integer, nullable=True, index=True, comment="所属租户；NULL 表示平台公共"
    )
    slug: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False, default="")
    display_name: Mapped[str] = mapped_column(String(120), nullable=False, default="")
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


class ConnectorMarketVersion(Base):
    """不可变版本；ZIP 只追加不覆盖，存储 key 由 item + semver 推导。

    `mcp_url` 与 `auth_json` 是发布时从包内 mcp.json / plugin.json 提炼的
    受控摘要 —— 服务端之后只按这里存的值发请求，不再回读 ZIP。
    """

    __tablename__ = "connector_market_versions"
    __table_args__ = (
        UniqueConstraint("item_id", "semver", name="uq_connector_market_version_semver"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    item_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    semver: Mapped[str] = mapped_column(String(32), nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    fingerprint: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    size: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    file_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    mcp_url: Mapped[str] = mapped_column(String(2048), nullable=False, default="")
    auth_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    changelog: Mapped[str] = mapped_column(Text, nullable=False, default="")
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default=VERSION_STATUS_PUBLISHED, index=True
    )
    published_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)


class ConnectorMarketInstall(Base):
    """安装遥测；桌面端仍以自己的安装状态为准，这里只做运营统计与幂等。"""

    __tablename__ = "connector_market_installs"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id", "user_id", "device_id", "item_id",
            name="uq_connector_market_install_device",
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


class ConnectorOAuthBinding(Base):
    """用户对某个连接器的 OAuth 绑定（每租户+用户+slug 唯一）。

    access / refresh token 均加密存储；桌面端永远拿不到 refresh token，
    也不会拿到 client secret —— 刷新与撤销都由后端 broker 代办。
    """

    __tablename__ = "connector_oauth_bindings"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id", "user_id", "slug", name="uq_connector_oauth_binding_owner"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    user_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    slug: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    status: Mapped[str] = mapped_column(
        String(24), nullable=False, default=BINDING_STATUS_CONNECTED
    )
    account: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    access_token_enc: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    refresh_token_enc: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    scopes_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now(), nullable=False
    )


class ConnectorOAuthAttempt(Base):
    """一次性的 OAuth 授权事务（state + PKCE）。

    state 只存 sha256：数据库泄露也拿不到可用的 state；verifier 加密存储，
    回调成功/失败后立刻清空，保证单次使用。完成后短暂保留 access token
    密文（10 分钟内）供桌面轮询取一次，之后由清理逻辑删除。
    """

    __tablename__ = "connector_oauth_attempts"
    __table_args__ = (
        UniqueConstraint("state_hash", name="uq_connector_oauth_attempt_state"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    state_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    tenant_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    user_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    slug: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    verifier_enc: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default=ATTEMPT_STATUS_PENDING
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)
    access_token_enc: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    token_expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    account: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    scopes_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    error: Mapped[str] = mapped_column(Text, nullable=False, default="")
