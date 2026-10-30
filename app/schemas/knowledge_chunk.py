"""知识分块管理 API 的请求/响应模型。"""
from datetime import datetime
from typing import Optional

from pydantic import BaseModel, ConfigDict, Field


class ChunkOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    chunk_index: int
    media_type: str
    content_kind: str
    section: Optional[str] = None
    content: str
    start_ms: int = 0
    end_ms: int = 0
    speakers: str = ""
    enabled: bool
    source: str
    version: int
    updated_at: datetime


class ChunkListOut(BaseModel):
    items: list[ChunkOut]
    total: int
    page: int
    page_size: int
    editable: bool
    read_only_reason: Optional[str] = None


class ChunkCreateIn(BaseModel):
    content: str = Field(min_length=1, max_length=20000)
    section: Optional[str] = Field(default=None, max_length=512)


class ChunkUpdateIn(BaseModel):
    content: Optional[str] = Field(default=None, min_length=1, max_length=20000)
    enabled: Optional[bool] = None
    version: Optional[int] = None
