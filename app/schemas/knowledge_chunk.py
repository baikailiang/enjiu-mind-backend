"""知识分块管理 API 的请求/响应模型。"""
import re
from datetime import datetime
from typing import Optional

from pydantic import BaseModel, ConfigDict, Field, computed_field


_TABLE_SEPARATOR_RE = re.compile(r"^\s*\|[\s:|-]+\|\s*$")
_KV_LINE_RE = re.compile(r"^[^：|]{1,40}：")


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

    def _table_start(self, lines: list[str]) -> Optional[int]:
        """表格在块内的起始行；允许表格前带标题 / 说明文字。"""
        for index, line in enumerate(lines):
            if not line.lstrip().startswith("|"):
                continue
            if index + 1 < len(lines) and _TABLE_SEPARATOR_RE.match(lines[index + 1]):
                return index
        return None

    @computed_field
    @property
    def chunk_type(self) -> str:
        """text / table。表格行自描述片段按「列名：值」开头识别。"""
        if self.media_type not in ("document", "image"):
            return "text"
        lines = [line for line in self.content.splitlines() if line.strip()]
        if not lines:
            return "text"
        if self._table_start(lines) is not None:
            return "table"
        if sum(1 for line in lines if _KV_LINE_RE.match(line)) >= max(2, len(lines) // 2):
            return "table"
        return "text"

    @computed_field
    @property
    def token_count(self) -> int:
        """按字符数近似；用于前端展示块大小，不依赖具体模型分词器。"""
        return len(self.content)

    @computed_field
    @property
    def header_complete(self) -> bool:
        """表格块是否带完整表头；自描述行天然可读，按 true 处理。"""
        if self.chunk_type != "table":
            return True
        lines = [line for line in self.content.splitlines() if line.strip()]
        if not lines:
            return True
        start = self._table_start(lines)
        if start is None:
            # 行自描述（列名：值）不依赖 Markdown 表头
            return True
        return start + 1 < len(lines) and bool(_TABLE_SEPARATOR_RE.match(lines[start + 1]))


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
