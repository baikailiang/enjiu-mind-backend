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
    category: Optional[str] = Field(default=None, max_length=64, description="知识库分类名称")
    category_id: Optional[int] = Field(default=None, ge=1, description="分类目录节点 id")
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

    ⚠️ **这里没有可见范围字段（`visibility` / `scope_type` / `scope_id`）**：
    可见范围**只在建库时可设，之后不可修改**。

    原因：向量与图谱的权限标签是**导入那一刻的快照**（见
    `import_task_service._task_chunk_permission`），而检索侧用的是这些标签 ——
    把库改窄**不会**收回已入库内容的可检索范围，表现是"我明明改成仅自己了，
    别人在智能问答里还搜得到"。要真正收回，得同时重写存量向量（动 Milvus），
    代价远大于收益。所以选择在入口上就不给改：少一个入口，就少一类
    "界面显示的可见范围和实际生效范围不一致"的问题。

    传了这三个字段也会被忽略（pydantic 默认忽略未声明字段），不会报错。
    """

    name: str = Field(..., min_length=1, max_length=128, description="知识库名称")
    description: str = Field(..., min_length=1, max_length=500, description="描述")
    category: Optional[str] = Field(default=None, max_length=64, description="知识库分类名称")
    category_id: Optional[int] = Field(default=None, ge=1, description="分类目录节点 id")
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
    category: Optional[str] = None
    category_id: Optional[int] = None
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
    # 知识广场发布状态：published / hidden；空表示尚未发布
    plaza_status: Optional[str] = None
    # 当前用户能否管理该知识库本身（改名 / 删除 / 成员管理）：owner 或超管。
    # 由接口层按钥匙包填充
    can_manage: bool = False
    # 当前用户能否往库里写内容（上传文档 / 触发 URL 抓取）。
    # **与 can_manage 是两回事**：editor 成员能写内容、但不能管库。
    # 前端据此决定「导入知识」这类内容写入口是否可见 —— 只看 can_manage 会把
    # editor 的入口一起藏掉，完全不看则会把无写权限成员的入口放出来（点进去才 403）。
    can_write: bool = False
    # 改绑向量模型后是否建议重建索引：库内已有已导入文档、且向量模型发生变化时为
    # True（同维度换模型同样为 True —— 那种情况下检索是**静默**失效的，最隐蔽）。
    # 只有编辑接口会填 True，其它读取场景恒为 False。
    needs_reindex: bool = False

    model_config = ConfigDict(from_attributes=True)


class ReindexResponse(BaseModel):
    """按知识库重建索引的受理结果（202）。"""

    batch_id: str = Field(description="本次重建批次标识，可用于轮询进度")
    total: int = Field(description="纳入重建的文档数（不含被跳过的音视频）")
    dispatched: int = Field(description="已成功投递给 worker 的任务数")
    skipped_media: int = Field(
        default=0,
        description="因音视频需重新解析而跳过的数量；一期不支持，前端需明示用户"
        "「音视频资料需重新上传或等待二期支持」",
    )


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
    total_size: int = Field(0, description="已入库文档占用的总字节数")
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

