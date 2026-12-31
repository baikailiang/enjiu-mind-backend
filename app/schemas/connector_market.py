"""通用连接器市场 + OAuth broker 的 Pydantic Schema。"""

from datetime import datetime
from typing import Any, Optional

from pydantic import BaseModel, Field


class ConnectorAuthOut(BaseModel):
    """auth 摘要；client secret 永远不出来（后端环境变量持有）。"""

    type: str = "none"
    authorize_url: str = ""
    token_url: str = ""
    revoke_url: str = ""
    client_id: str = ""
    scopes: list[str] = Field(default_factory=list)
    header: str = ""
    value_template: str = ""


class ConnectorMarketItemOut(BaseModel):
    id: int
    slug: str
    name: str = ""
    display_name: str = ""
    description: str = ""
    category: str = ""
    tags: list[str] = Field(default_factory=list)
    visibility: str = "tenant"
    status: str = "published"
    latest_version: str = ""
    install_count: int = 0
    publisher_name: str = ""
    source: str = "local"
    source_school_code: str = ""
    source_school_name: str = ""
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None


class ConnectorMarketVersionOut(BaseModel):
    id: Optional[int] = None
    semver: str
    status: str = "published"
    sha256: str = ""
    fingerprint: str = ""
    size: int = 0
    file_count: int = 0
    mcp_url: str = ""
    auth: ConnectorAuthOut = Field(default_factory=ConnectorAuthOut)
    changelog: str = ""
    published_at: Optional[datetime] = None


class ConnectorMarketListOut(BaseModel):
    items: list[ConnectorMarketItemOut]
    total: int
    page: int
    page_size: int


class ConnectorMarketDetailOut(ConnectorMarketItemOut):
    versions: list[ConnectorMarketVersionOut] = Field(default_factory=list)


class ConnectorMarketPublishOut(BaseModel):
    item: ConnectorMarketItemOut
    version: ConnectorMarketVersionOut
    created: bool = False
    repeated: bool = False


class ConnectorInstallReportRequest(BaseModel):
    version: str = Field(default="", max_length=32)
    device_id: str = Field(default="", max_length=64)
    uninstall: bool = False


class ConnectorInstallOut(BaseModel):
    slug: str
    status: str
    version: str = ""


class ConnectorMarketCatalogOut(BaseModel):
    max_description: int = 200
    max_total: int = 12000


class ConnectorMarketConfigOut(BaseModel):
    catalog: ConnectorMarketCatalogOut = Field(default_factory=ConnectorMarketCatalogOut)
    disabled: list[str] = Field(default_factory=list)
    approval_rules: dict[str, Any] = Field(default_factory=dict)


class ConnectorOAuthStartRequest(BaseModel):
    slug: str = Field(min_length=3, max_length=64)


class ConnectorOAuthStartOut(BaseModel):
    id: str
    url: str


class ConnectorOAuthAttemptOut(BaseModel):
    id: str
    status: str
    access_token: Optional[str] = None
    expires_at: Optional[datetime] = None
    account: str = ""
    scopes: list[str] = Field(default_factory=list)
    completed_at: Optional[datetime] = None
    error: str = ""


class ConnectorOAuthRefreshRequest(BaseModel):
    slug: str = Field(min_length=3, max_length=64)


class ConnectorOAuthRefreshOut(BaseModel):
    access_token: str
    expires_at: Optional[datetime] = None
    scopes: list[str] = Field(default_factory=list)


class ConnectorOAuthRevokeRequest(BaseModel):
    slug: str = Field(min_length=3, max_length=64)


class ConnectorOAuthRevokeOut(BaseModel):
    revoked: bool = True
    upstream_revoked: bool = False
    error: str = ""
