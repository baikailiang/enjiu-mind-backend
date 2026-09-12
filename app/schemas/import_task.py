"""
知识文档导入任务相关 Pydantic Schema。
"""
from datetime import datetime
from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict

ImportTaskStatus = Literal["pending", "processing", "success", "failed"]
ImportTaskStage = Literal[
    "queued",
    "parsing",
    "ocr",
    "transcribing",
    "extracting_frames",
    "understanding_images",
    "chunking",
    "embedding",
    "indexing",
    "success",
    "failed",
]


class ImportTask(BaseModel):
    """导入任务响应体。"""

    id: int
    task_id: str
    batch_id: str
    kb_id: int
    filename: str
    file_size: int
    status: ImportTaskStatus
    current_stage: ImportTaskStage
    progress: int
    stage_message: Optional[str]
    error_message: Optional[str]
    attempt_count: int
    markdown_path: Optional[str]
    image_paths: list[str]
    # 任务结果详情（分块/向量数量、使用的模型）；未跑完或旧数据为 None
    result: Optional[dict]
    url_source_id: Optional[int]
    source_url: Optional[str]
    canonical_url: Optional[str]
    parent_task_id: Optional[str]
    task_type: str
    started_at: Optional[datetime]
    finished_at: Optional[datetime]
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class ImportTaskListResponse(BaseModel):
    """导入任务分页列表响应。"""

    items: list[ImportTask]
    total: int
    page: int
    page_size: int


class SkippedFile(BaseModel):
    """一批上传里被跳过的文件：格式不支持或落盘失败。

    多文件导入时不因为一个文件不合格就让整批失败，被跳过的逐个列在这里，
    前端可以据此提示用户「哪几个没进来、为什么」。
    """

    filename: str
    reason: str


class ImportTaskCreateResponse(BaseModel):
    """提交导入后的响应：任务已创建，解析在后台进行。"""

    message: str
    batch_id: str
    tasks: list[ImportTask]
    url_source_id: Optional[int] = None
    parent_task_id: Optional[str] = None
    progress_url: Optional[str] = None
    # 没能登记成任务的文件（格式不支持 / 落盘失败），全部合格时为空数组
    skipped: list[SkippedFile] = []


class UrlConfigOption(BaseModel):
    """URL 抓取配置项及其真实支持状态。"""

    key: str
    status: Literal["implemented", "partial", "unsupported"]
    value_type: str
    default: Any
    description: str


class UrlConfigOptionsResponse(BaseModel):
    """前端可展示的 URL 高级配置清单。"""

    items: list[UrlConfigOption]


ImportCapabilityStatus = Literal["implemented", "partial", "unimplemented", "unsupported"]


class ImportCapability(BaseModel):
    """知识导入向导可用配置及其适用范围。"""

    key: str
    status: ImportCapabilityStatus
    value_type: str
    default: Any
    applies_to: list[str]
    description: str
    limitations: Optional[str] = None


class ImportCapabilitiesResponse(BaseModel):
    """前端可展示的知识导入能力清单。"""

    items: list[ImportCapability]


class UrlSourceResponse(BaseModel):
    """持久化 URL 来源及最近同步状态。"""

    id: int
    kb_id: int
    root_url: str
    batch_id: Optional[str]
    active_batch_id: Optional[str]
    last_batch_id: Optional[str]
    config: str
    sync_frequency: str
    enabled: bool
    sync_status: str
    last_sync_status: Optional[str]
    last_sync_pages: int
    last_sync_imported: int
    last_sync_failed: int
    last_sync_at: Optional[datetime]
    next_sync_at: Optional[datetime]
    last_error: Optional[str]
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class UrlSourceUpdate(BaseModel):
    """更新 URL 来源配置；未传字段保持不变。"""

    config: Optional[str] = None
    sync_frequency: Optional[Literal["manual", "daily", "weekly", "monthly"]] = None
    root_url: Optional[str] = None


class UrlPageResponse(BaseModel):
    """URL 来源发现的页面及其当前导入任务。"""

    id: int
    source_id: int
    canonical_url: str
    original_url: Optional[str]
    depth: int
    title: Optional[str]
    content_hash: Optional[str]
    status: str
    task_id: Optional[str]
    previous_task_id: Optional[str]
    last_seen_batch_id: Optional[str]
    last_error: Optional[str]
    # 服务端是否还存有该页面当前这份内容的原始 HTML 快照（溯源下载用）。
    # 不在模型上，由页面列表接口按文件是否落盘逐条计算
    has_snapshot: bool = False
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class UrlPageListResponse(BaseModel):
    items: list[UrlPageResponse]
    total: int
    page: int
    page_size: int


class ImportTaskModelUsage(BaseModel):
    """一个处理阶段使用的模型。"""

    purpose: str
    model: str


class ImportTaskPictureText(BaseModel):
    """从解析产物中抽取的配图 OCR / 深度理解内容。"""

    image: Optional[str] = None
    label: str
    text: str


class ImportTaskResultDetail(BaseModel):
    """导入任务的结果详情，任务结束后供前端展示。"""

    task_id: str
    task_type: str
    chunk_count: Optional[int] = None
    vector_count: Optional[int] = None
    models: list[ImportTaskModelUsage] = []
    # 图片产物文件名列表，按序号可通过 images/{index} 接口取内容
    images: list[str] = []
    has_markdown: bool = False
    # 原始文件还在盘上时前端才展示下载入口
    has_source: bool = False
    # 音视频任务的 Markdown 就是转写文本，前端据此选择展示标题
    is_transcript: bool = False
    ocr_items: list[ImportTaskPictureText] = []


class ImportBatchSummary(BaseModel):
    """批次实时进度汇总。"""

    batch_id: str
    kb_id: int
    status: str
    progress: int
    total_tasks: int
    pending_tasks: int
    processing_tasks: int
    success_tasks: int
    failed_tasks: int
    parent_task: Optional[ImportTask]
    error_message: Optional[str]
    created_at: Optional[datetime]
    updated_at: Optional[datetime]
