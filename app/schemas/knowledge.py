"""
KnowledgeBase 相关 Pydantic Schema。
"""
from datetime import datetime
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator

SceneType = Literal["general", "customer_service", "legal", "hr", "finance", "tech"]


def _strip_required(value: str) -> str:
    """去掉首尾空白；全是空白的输入按「没填」处理。

    重名校验依赖这个规整化：否则「客服知识库」和「客服知识库 」会被当成两个名字。
    """
    stripped = value.strip()
    if not stripped:
        raise ValueError("不能为空")
    return stripped


class KnowledgeBaseCreate(BaseModel):
    """创建知识库请求。"""

    name: str = Field(..., min_length=1, max_length=128, description="知识库名称")
    description: str = Field(..., min_length=1, max_length=500, description="描述")
    scene: Optional[SceneType] = Field(default="general", description="场景标签（已废弃）")
    icon: Optional[str] = Field(default=None, max_length=255, description="图标标识")
    embedding_model_id: Optional[int] = Field(
        default=None,
        ge=1,
        description="本库使用的向量模型（模型中心里启用中的向量模型）；创建时必选，"
        "缺失会被服务层拦下（见 knowledge_service._validate_embedding_model）",
    )
    # 可见范围（可选，默认全校公开 = 升级前的行为）。旧客户端不传即兼容
    scope_type: Optional[str] = Field(
        default=None, max_length=32, description="范围类型：tenant/college/department/class/team"
    )
    scope_id: Optional[int] = Field(default=None, ge=1, description="范围组织 ID")
    visibility: Optional[str] = Field(
        default=None, max_length=16, description="PUBLIC_TENANT/SCOPE/PRIVATE"
    )

    _strip_name = field_validator("name", "description")(_strip_required)


class KnowledgeBaseUpdate(BaseModel):
    """编辑知识库请求：名称、描述必填，图标可选（传 null 表示回退到首字母）。

    embedding_model_id 传 null 表示清除本库配置、回退到模型中心的默认向量模型；
    不传表示不改动。
    """

    name: str = Field(..., min_length=1, max_length=128, description="知识库名称")
    description: str = Field(..., min_length=1, max_length=500, description="描述")
    icon: Optional[str] = Field(default=None, max_length=255, description="图标标识")
    embedding_model_id: Optional[int] = Field(
        default=None,
        ge=1,
        description="本库使用的向量模型；null 表示回退到默认",
    )

    _strip_name = field_validator("name", "description")(_strip_required)


class KnowledgeBase(BaseModel):
    """知识库响应体。"""

    id: int
    name: str
    description: str
    scene: str
    icon: Optional[str]
    embedding_model_id: Optional[int]
    doc_count: int
    is_deleted: bool
    deleted_at: Optional[datetime]
    created_at: datetime
    updated_at: datetime

    # ── 多租户权限元数据（读取侧可见；旧数据由回填补齐）
    tenant_id: Optional[int] = None
    scope_type: Optional[str] = None
    scope_id: Optional[int] = None
    owner_id: Optional[int] = None
    visibility: Optional[str] = None
    # 当前用户能否编辑/删除（owner 或管理员）；由接口层按钥匙包填充
    can_manage: bool = False

    model_config = ConfigDict(from_attributes=True)


class KnowledgeBaseListResponse(BaseModel):
    """知识库列表响应。"""

    items: list[KnowledgeBase]
    total: int


class DocTrendPoint(BaseModel):
    """趋势图上的一天。"""

    date: str = Field(..., description="日期，YYYY-MM-DD")
    count: int = Field(..., description="当天成功入库的文档数")


class KnowledgeBaseStats(BaseModel):
    """知识库概览统计。

    列表接口是分页的，这些数字必须覆盖全量数据，所以单独出一个聚合接口，
    而不是让前端拿当前页去算。
    """

    kb_total: int = Field(..., description="知识库总数")
    doc_total: int = Field(..., description="文档总数")
    doc_today: int = Field(..., description="今日新增文档数")
    last_updated_at: Optional[datetime] = Field(
        default=None,
        description="最近一次知识库变更时间（新建/编辑/删除都算）",
    )
    doc_trend: list[DocTrendPoint] = Field(
        default_factory=list, description="最近 N 天每天新增的文档数，按日期升序"
    )


class KnowledgeBaseDocStats(BaseModel):
    """单个知识库的文档统计汇总。

    已入库（doc_total）与在途（importing）、失败（failed）分开计数，
    避免用一个「文档数」把还没解析完的文件也算进去。
    """

    kb_id: int = Field(..., description="知识库 ID")
    doc_total: int = Field(..., description="已成功入库的文档数")
    doc_today: int = Field(..., description="今日成功入库的文档数")
    importing: int = Field(..., description="正在导入（pending/processing）的文档数")
    failed: int = Field(..., description="导入失败的文档数")
    total_size: int = Field(..., description="已入库文档的字节总大小")
    last_imported_at: Optional[datetime] = Field(
        default=None, description="最近一次成功入库的时间"
    )
    last_activity_at: Optional[datetime] = Field(
        default=None,
        description="该知识库最近一次变化：编辑知识库本身，或任意导入任务的状态变动",
    )
    created_at: datetime = Field(..., description="知识库创建时间")
    doc_trend: list[DocTrendPoint] = Field(
        default_factory=list, description="最近 N 天每天新增的文档数，按日期升序"
    )

