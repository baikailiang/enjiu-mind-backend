"""技能包（Skill Packs）Pydantic Schema。"""
from datetime import datetime
from typing import Any, Optional

from pydantic import BaseModel, Field


class SkillPackOut(BaseModel):
    """技能包列表 / 详情响应。"""

    id: int
    name: str
    display_name: str = ""
    description: str = ""
    version: str = "1.0.0"
    source_type: str = "zip"
    source_url: Optional[str] = None
    license: Optional[str] = None
    compatibility: Optional[str] = None
    metadata: dict[str, str] = Field(default_factory=dict)
    allowed_tools: str = ""
    scripts_enabled: bool = False
    status: str = "pending"
    script_count: int = 0
    file_count: int = 0
    risk_level: str = "low"
    owner_id: Optional[int] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None


class SkillPackDetailOut(SkillPackOut):
    """详情多带一份 SKILL.md 正文（前端预览用）。"""

    body: str = ""


class SkillPackListResponse(BaseModel):
    items: list[SkillPackOut]
    total: int


class SkillPackFileOut(BaseModel):
    path: str
    size: int = 0
    kind: str = "other"
    risk_flags: list[str] = Field(default_factory=list)


class SkillPackFileListResponse(BaseModel):
    items: list[SkillPackFileOut]
    total: int


class SkillPackAuthoredRequest(BaseModel):
    """自建 / 编辑技能包的 SKILL.md（保存时生成标准包）。"""

    name: str = Field(..., min_length=1, max_length=64, description="技能包名（小写字母/数字/连字符）")
    description: str = Field(..., min_length=1, max_length=1024, description="做什么 + 什么时候用")
    body: str = Field(default="", description="Markdown 说明书正文")
    display_name: Optional[str] = Field(default=None, max_length=100, description="界面显示名（可中文）")
    license: Optional[str] = Field(default=None, max_length=500)
    compatibility: Optional[str] = Field(default=None, max_length=500)
    allowed_tools: Optional[str] = Field(default=None, description="空格分隔的预授权工具名")


class SkillPackGitImportRequest(BaseModel):
    url: str = Field(..., min_length=8, max_length=500, description="http(s)/git 仓库地址")
    ref: Optional[str] = Field(default=None, max_length=100, description="分支 / tag")
    skill_name: Optional[str] = Field(default=None, max_length=64, description="仓库里指定的技能目录名")
    display_name: Optional[str] = Field(default=None, max_length=100)


class SkillPackMarketItem(BaseModel):
    name: str
    description: str = ""
    installs: int = 0
    source: str = ""
    install_url: str = ""


class SkillPackMarketSearchResponse(BaseModel):
    items: list[SkillPackMarketItem]
    total: int
    query: str = ""


class SkillPackMarketInstallRequest(BaseModel):
    source: str = Field(..., min_length=3, max_length=200, description="owner/repo")
    skill_name: Optional[str] = Field(default=None, max_length=64, description="仓库里的技能目录名")


class SkillPackScriptPolicyRequest(BaseModel):
    """脚本开关（决策②：默认关，管理员逐技能开）。"""

    enabled: bool = Field(..., description="是否允许该技能包执行脚本")


class SkillPackDraftRequest(BaseModel):
    """从「示例 / 过程说明」反推技能包草稿。"""

    source_text: str = Field(..., min_length=1, description="过程说明 / 对话记录 / 录音转写")
    hints: str = Field(default="", max_length=2000, description="用户补充说明")


class SkillPackDraftOut(BaseModel):
    """草拟结果（未落库，用户确认后再保存）。"""

    name: str = ""
    description: str = ""
    body: str = ""
    skill_md: str = ""
    source_text: str = ""
