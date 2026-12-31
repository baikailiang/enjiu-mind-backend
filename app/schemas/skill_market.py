"""技能市场 Pydantic Schema（对应 SKILL.md 技能包，独立于业务技能包）。"""

from datetime import datetime
from typing import Any, Optional

from pydantic import BaseModel, Field


class SkillMarketItemOut(BaseModel):
    id: int
    slug: str
    name: str = ""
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


class SkillMarketVersionOut(BaseModel):
    id: Optional[int] = None
    semver: str
    status: str = "published"
    sha256: str = ""
    fingerprint: str = ""
    size: int = 0
    file_count: int = 0
    prompt_chars: int = 0
    allowed_tools: list[str] = Field(default_factory=list)
    changelog: str = ""
    published_at: Optional[datetime] = None


class SkillMarketListOut(BaseModel):
    items: list[SkillMarketItemOut]
    total: int
    page: int
    page_size: int
    categories: list[str] = Field(default_factory=list)


class SkillMarketDetailOut(SkillMarketItemOut):
    versions: list[SkillMarketVersionOut] = Field(default_factory=list)


class SkillMarketPublishOut(BaseModel):
    item: SkillMarketItemOut
    version: SkillMarketVersionOut
    created: bool = False
    repeated: bool = False


class SkillMarketInstallReportRequest(BaseModel):
    version: str = Field(default="", max_length=32)
    device_id: str = Field(default="", max_length=64)
    uninstall: bool = False


class SkillMarketInstallOut(BaseModel):
    slug: str
    status: str
    version: str = ""


class SkillMarketCatalogOut(BaseModel):
    max_description: int = 200
    max_total: int = 12000


class SkillMarketConfigOut(BaseModel):
    catalog: SkillMarketCatalogOut = Field(default_factory=SkillMarketCatalogOut)
    disabled: list[str] = Field(default_factory=list)
    approval_rules: dict[str, Any] = Field(default_factory=dict)
