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
    """创建用户（注册）请求。

    归属由服务端按当前组织决定（这个项目只有学校端），不接受请求体指定。
    """
    password: str = Field(..., min_length=PASSWORD_MIN_LEN, max_length=PASSWORD_MAX_LEN)
    is_active: bool = True


class UserUpdate(BaseModel):
    """更新用户请求。

    同一个模型被两处复用：`PATCH /users/me`（改自己）和
    `PATCH /users/{id}`（管理员改别人）。归属组织不可通过接口变更。
    """
    password: Optional[str] = Field(default=None, min_length=PASSWORD_MIN_LEN, max_length=PASSWORD_MAX_LEN)
    is_active: Optional[bool] = None


class UserLogin(BaseModel):
    """JSON 方式登录请求（备用，推荐使用 OAuth2 表单登录）。"""
    username: str
    password: str


class User(UserBase):
    """对外暴露的用户信息。"""
    id: int
    is_active: bool
    #: 可空：存量用户与未分配用户为 None，读取侧兜底为默认租户（id=1）
    tenant_id: Optional[int] = None
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class UserAdminOut(User):
    """用户管理列表用：在 User 之上多带两项**查出来的**信息。

    这两项不是 `users` 表的列，但对界面很关键 —— 只有同时看到
    「users.tenant_id」和「wf_tenant_members 里有没有他」，才能解释
    为什么组织管理/知识库成员的选人下拉里有时看不到某个人。
    """
    #: 租户名（按 users.tenant_id 查 tenants 得到）
    tenant_name: Optional[str] = None
    #: 在 tenant_members 里的角色；None 表示不在租户成员表里
    tenant_role: Optional[str] = None


class UserInDB(User):
    """内部使用的用户（含 hashed_password）。"""
    hashed_password: str
