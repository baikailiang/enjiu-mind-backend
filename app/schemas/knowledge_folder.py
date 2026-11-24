"""知识库目录文件夹与移动文档的请求/响应模型。"""
from datetime import datetime
from typing import Optional

from pydantic import BaseModel, ConfigDict, Field


class KnowledgeFolderOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    kb_id: int
    parent_id: Optional[int] = None
    name: str
    sort_order: int = 0
    created_at: datetime
    updated_at: datetime


class KnowledgeFolderCreate(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    parent_id: Optional[int] = None


class KnowledgeFolderUpdate(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=128)
    parent_id: Optional[int] = None
    sort_order: Optional[int] = None


class MoveImportTaskIn(BaseModel):
    folder_id: Optional[int] = None
    sort_order: Optional[int] = None
