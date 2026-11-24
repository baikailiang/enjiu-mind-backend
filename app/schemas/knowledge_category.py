"""知识库分类目录的请求/响应模型。"""
from datetime import datetime
from typing import Optional

from pydantic import BaseModel, ConfigDict, Field


class KnowledgeCategoryOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    parent_id: Optional[int] = None
    name: str
    sort_order: int = 0
    kb_count: int = 0
    created_at: datetime
    updated_at: datetime


class KnowledgeCategoryCreate(BaseModel):
    name: str = Field(min_length=1, max_length=64)
    parent_id: Optional[int] = None


class KnowledgeCategoryUpdate(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=64)
    parent_id: Optional[int] = None
    sort_order: Optional[int] = None
