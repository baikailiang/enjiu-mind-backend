"""
通用响应模型。
"""
from typing import Generic, List, Optional, TypeVar

from pydantic import BaseModel, ConfigDict, Field

T = TypeVar("T")


class Msg(BaseModel):
    """简单消息响应。"""
    msg: str


class Page(BaseModel, Generic[T]):
    """分页响应包装。"""
    items: List[T]
    total: int = Field(..., ge=0)
    page: int = Field(..., ge=1)
    size: int = Field(..., ge=1)

    model_config = ConfigDict(from_attributes=True)

    @property
    def pages(self) -> int:
        if self.size == 0:
            return 0
        return (self.total + self.size - 1) // self.size


class DataResponse(BaseModel, Generic[T]):
    """统一数据响应。"""
    code: int = 0
    msg: str = "ok"
    data: Optional[T] = None

    model_config = ConfigDict(from_attributes=True)
