"""
User 相关 Pydantic Schema。
"""
from datetime import datetime
from typing import Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator

USERNAME_MIN_LEN = 3
USERNAME_MAX_LEN = 64
PASSWORD_MIN_LEN = 6
PASSWORD_MAX_LEN = 64


class UserBase(BaseModel):
    """用户基础字段。"""
    username: str = Field(..., min_length=USERNAME_MIN_LEN, max_length=USERNAME_MAX_LEN)

    @field_validator("username")
    @classmethod
    def _validate_username(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("用户名不能为空")
        if not all(ch.isalnum() or ch in ("_", "-", ".", "@") for ch in v):
            raise ValueError("用户名仅允许字母、数字、下划线、点、@、中划线")
        return v


class UserCreate(UserBase):
    """创建用户（注册）请求。"""
    password: str = Field(..., min_length=PASSWORD_MIN_LEN, max_length=PASSWORD_MAX_LEN)
    is_active: bool = True
    is_superuser: bool = False


class UserUpdate(BaseModel):
    """更新用户请求。"""
    password: Optional[str] = Field(default=None, min_length=PASSWORD_MIN_LEN, max_length=PASSWORD_MAX_LEN)
    is_active: Optional[bool] = None
    is_superuser: Optional[bool] = None


class UserLogin(BaseModel):
    """JSON 方式登录请求（备用，推荐使用 OAuth2 表单登录）。"""
    username: str
    password: str


class User(UserBase):
    """对外暴露的用户信息。"""
    id: int
    is_active: bool
    is_superuser: bool
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class UserInDB(User):
    """内部使用的用户（含 hashed_password）。"""
    hashed_password: str
