"""
知识文档导入任务相关 Pydantic Schema。
"""
from datetime import datetime
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict

ImportTaskStatus = Literal["pending", "processing", "success", "failed"]


class ImportTask(BaseModel):
    """导入任务响应体。"""

    id: int
    task_id: str
    batch_id: str
    kb_id: int
    filename: str
    file_size: int
    status: ImportTaskStatus
    error_message: Optional[str]
    attempt_count: int
    markdown_path: Optional[str]
    image_paths: list[str]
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


class ImportTaskCreateResponse(BaseModel):
    """提交导入后的响应：任务已创建，解析在后台进行。"""

    message: str
    batch_id: str
    tasks: list[ImportTask]
