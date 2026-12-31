"""专家市场 Pydantic Schema。"""

from datetime import datetime
from typing import Optional

from pydantic import BaseModel, Field


class ExpertMarketItemOut(BaseModel):
    id: int
    bundle: str
    display_name: str = ""
    profession: str = ""
    description: str = ""
    category: str = ""
    tags: list[str] = Field(default_factory=list)
    resource_id: str = ""
    visibility: str = "tenant"
    status: str = "published"
    access_kind: str = "free"
    latest_version: str = ""
    version_count: int = 0
    install_count: int = 0
    publisher_name: str = ""
    source: str = "local"
    source_school_code: str = ""
    source_school_name: str = ""
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None


class ExpertMarketPermissionsOut(BaseModel):
    tools: list[str] = Field(default_factory=list)
    connectors: list[str] = Field(default_factory=list)
    limits: dict[str, int] = Field(default_factory=dict)


class ExpertMarketSkillOut(BaseModel):
    id: str
    name: str = ""


class ExpertMarketVersionOut(BaseModel):
    id: Optional[int] = None
    semver: str
    status: str = "published"
    sha256: str
    fingerprint: str
    size: int = 0
    file_count: int = 0
    prompt_chars: int = 0
    changelog: str = ""
    published_at: Optional[datetime] = None
    permissions: ExpertMarketPermissionsOut = Field(default_factory=ExpertMarketPermissionsOut)
    skills: list[ExpertMarketSkillOut] = Field(default_factory=list)


class ExpertMarketListOut(BaseModel):
    items: list[ExpertMarketItemOut]
    total: int
    page: int
    page_size: int
    categories: list[str] = Field(default_factory=list)


class ExpertMarketAuthorizeIn(BaseModel):
    device_id: str = Field(default="", max_length=64)


class ExpertMarketAuthorizeOut(BaseModel):
    bundle: str
    resource_id: str = ""
    access_kind: str = "free"
    allowed: bool
    reason: str = ""
    expires_at: Optional[datetime] = None
    checked_at: Optional[datetime] = None


class ExpertMarketDetailOut(ExpertMarketItemOut):
    versions: list[ExpertMarketVersionOut] = Field(default_factory=list)
    access: ExpertMarketAuthorizeOut


class ExpertMarketPublishOut(BaseModel):
    item: ExpertMarketItemOut
    version: ExpertMarketVersionOut
    created: bool = False
    repeated: bool = False


class ExpertMarketInstallReportRequest(BaseModel):
    version: str = Field(default="", max_length=32)
    device_id: str = Field(default="", max_length=64)
    uninstall: bool = False


class ExpertMarketInstallOut(BaseModel):
    bundle: str
    status: str
    version: str = ""


class ExpertMarketReviewOut(BaseModel):
    bundle: str
    display_name: str = ""
    tenant_id: Optional[int] = None
    visibility: str = "tenant"
    item_status: str = "draft"
    access_kind: str = "free"
    status: str = "pending"
    version: ExpertMarketVersionOut
    changelog: str = ""
    review_note: str = ""
    submitted_by: Optional[int] = None
    created_at: Optional[datetime] = None


class ExpertMarketReviewListOut(BaseModel):
    items: list[ExpertMarketReviewOut]
    total: int
    page: int
    page_size: int


class ExpertMarketReviewActionIn(BaseModel):
    note: str = Field(default="", max_length=2000)


class ExpertShareCodeIn(BaseModel):
    bundle: str = Field(..., min_length=3, max_length=64)
    version: str = Field(default="", max_length=32)
    expires_hours: int = Field(default=168, ge=1, le=720)
    max_uses: Optional[int] = Field(default=None, ge=1, le=10000)


class ExpertShareCodeOut(BaseModel):
    code: str
    bundle: str
    version: str
    expires_at: Optional[datetime] = None
    max_uses: Optional[int] = None
    link: str


class ExpertShareResolveOut(BaseModel):
    code: str
    item: ExpertMarketItemOut
    version: ExpertMarketVersionOut
    access: ExpertMarketAuthorizeOut


class ExpertMarketRecommendationOut(ExpertMarketItemOut):
    reason: str = ""
    scenario: str = ""
    recommendation_id: Optional[int] = None


class ExpertMarketRecommendationListOut(BaseModel):
    items: list[ExpertMarketRecommendationOut]
    scenario: str = ""


class ExpertMarketRecommendationIn(BaseModel):
    bundle: str = Field(..., min_length=3, max_length=64)
    scenario: str = Field(default="", max_length=40)
    priority: int = Field(default=0, ge=0, le=9999)
    note: str = Field(default="", max_length=200)


class ExpertEntitlementOut(BaseModel):
    id: int
    item_id: int
    tenant_id: int
    user_id: Optional[int] = None
    kind: str
    source: str = ""
    granted_at: Optional[datetime] = None
    expires_at: Optional[datetime] = None


class ExpertEntitlementListOut(BaseModel):
    items: list[ExpertEntitlementOut]


class ExpertEntitlementIn(BaseModel):
    kind: str = Field(..., pattern="^(subscription|paid|tenant)$")
    user_id: Optional[int] = None
    expires_at: Optional[datetime] = None
    source: str = Field(default="", max_length=64)