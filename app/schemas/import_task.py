"""
知识文档导入任务相关 Pydantic Schema。
"""
from datetime import datetime
from typing import Literal, Optional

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
    url_source_id: Optional[int]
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
    # 没能登记成任务的文件（格式不支持 / 落盘失败），全部合格时为空数组
    skipped: list[SkippedFile] = []
