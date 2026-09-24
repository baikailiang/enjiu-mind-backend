"""智能问答（多模态 RAG）相关 Schema。"""
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field


class ChatHistoryItem(BaseModel):
    """一轮对话历史（前端本地会话里带上，做多轮上下文）。"""

    role: Literal["user", "assistant"]
    content: str = Field(min_length=1, max_length=4000)


class RagChatStreamRequest(BaseModel):
    """POST /chat/rag/stream 的请求体。"""

    query: str = Field(min_length=1, max_length=2000, description="用户问题")
    kb_id: Optional[int] = Field(default=None, ge=1, description="限定检索的知识库")
    doc_ids: Optional[list[str]] = Field(
        default=None, max_length=50, description="限定检索的文档（导入任务 task_id）列表"
    )
    history: Optional[list[ChatHistoryItem]] = Field(
        default=None, description="最近的对话历史，服务端按窗口截断"
    )
    top_k: Optional[int] = Field(default=None, ge=1, le=20, description="检索条数")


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
