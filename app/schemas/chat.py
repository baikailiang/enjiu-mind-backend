"""智能问答（多模态 RAG）相关 Schema。"""
from datetime import datetime
from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

_CLIENT_ID_PATTERN = r"^[A-Za-z0-9_-]{8,64}$"


class RagConversationOut(BaseModel):
    """会话列表/详情的一条记录。"""

    id: int
    title: str
    kb_id: Optional[int] = None
    kb_name: str = ""
    turn_count: int = 0
    last_message_at: Optional[datetime] = None
    created_at: datetime
    updated_at: datetime


class RagConversationUpdate(BaseModel):
    """会话重命名。"""

    title: str = Field(min_length=1, max_length=100)

    @field_validator("title")
    @classmethod
    def _title_not_blank(cls, v: str) -> str:
        stripped = v.strip()
        if not stripped:
            raise ValueError("会话标题不能为空")
        return stripped


class RagMessageOut(BaseModel):
    """消息列表中的一条消息。"""

    id: int
    role: Literal["user", "assistant"]
    content: str
    status: str
    sources: list[dict[str, Any]] = Field(default_factory=list)
    error: Optional[str] = None
    elapsed_ms: Optional[int] = None
    created_at: datetime


class RagMessagePage(BaseModel):
    """历史消息游标分页：按 id 升序返回，向上翻页用 next_before_id。"""

    items: list[RagMessageOut]
    has_more: bool
    next_before_id: Optional[int] = None


class RagStreamRequest(BaseModel):
    """发送一条 RAG 消息。conversation_id 为空时按 client_conversation_id 创建会话。"""

    model_config = ConfigDict(protected_namespaces=())

    conversation_id: Optional[int] = Field(default=None, ge=1)
    client_conversation_id: Optional[str] = Field(
        default=None,
        pattern=_CLIENT_ID_PATTERN,
        description="新会话的首条消息幂等键，由前端生成",
    )
    kb_id: Optional[int] = Field(
        default=None, ge=1, description="仅新会话使用：固定检索的知识库"
    )
    doc_ids: Optional[list[str]] = Field(
        default=None, max_length=50, description="仅新会话使用：固定检索的文档列表"
    )
    query: str = Field(min_length=1, max_length=2000, description="用户问题")
    client_message_id: str = Field(
        pattern=_CLIENT_ID_PATTERN, description="用户消息幂等键，由前端生成"
    )
    top_k: Optional[int] = Field(default=None, ge=1, le=20, description="检索条数")
    model_id: Optional[int] = Field(
        default=None, ge=1, description="指定模型中心的大语言模型；为空用默认记录"
    )

    @field_validator("query")
    @classmethod
    def _query_not_blank(cls, v: str) -> str:
        stripped = v.strip()
        if not stripped:
            raise ValueError("问题不能为空或纯空白")
        return stripped

    @model_validator(mode="after")
    def _new_conversation_needs_client_id(self):
        if self.conversation_id is None and not self.client_conversation_id:
            raise ValueError("新会话缺少 client_conversation_id")
        return self


class RagSourceOut(BaseModel):
    """一条引用源（SSE sources 事件里的元素）。"""

    chunk_id: str
    doc_id: str
    doc_name: str
    doc_type: Literal["text", "pdf", "audio", "video"]
    score: float
    snippet: str
    # 文本/文档特有：现有分块没有页码，page_number 恒为 None（前端降级展示章节）
    page_number: Optional[int] = None
    paragraph_index: Optional[int] = None
    section: str = ""
    # 音视频特有：media_url 是相对路径，前端拼站点地址与鉴权 token
    media_url: Optional[str] = None
    start_time: Optional[float] = None
    end_time: Optional[float] = None
    formatted_time: Optional[str] = None
    # 补充信息
    content_kind: str = ""
    speakers: str = ""
    kb_id: Optional[int] = None


class MediaTokenCheck(BaseModel):
    """媒体端点的鉴权结果（内部用）。"""

    user_id: Any
