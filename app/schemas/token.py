"""
Token 相关 Schema。
"""
from typing import Optional

from pydantic import BaseModel, ConfigDict


class Token(BaseModel):
    """登录成功返回的访问令牌。"""
    access_token: str
    token_type: str = "bearer"


class TokenPayload(BaseModel):
    """JWT 载荷。"""
    sub: Optional[str] = None
    exp: Optional[int] = None
    type: Optional[str] = None

    model_config = ConfigDict(from_attributes=True)
