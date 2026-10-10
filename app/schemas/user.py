"""
User 相关 Pydantic Schema。
"""
from datetime import datetime
from typing import Literal, Optional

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

    `tenant_id` 与 `tenant_role` 是给「用户管理」界面用的：建人的同时
    把他落到某个租户里，省得建完还要再走一遍「加租户成员」。

    为什么一次要写两处：本项目里「一个人属于哪个租户」有**两套记录** ——
    `users.tenant_id`（后端权限判定读它，比如 add_kb_member 的跨租户防线）
    和 `wf_tenant_members`（界面选人下拉读它）。只写一边就会出现
    「界面上选不到人」或「选到了却被后端拒绝」。两个都写，保持一致。
    """
    password: str = Field(..., min_length=PASSWORD_MIN_LEN, max_length=PASSWORD_MAX_LEN)
    is_active: bool = True
    is_superuser: bool = False
    #: 归属租户。留空表示暂不归属，之后再在用户管理里补
    tenant_id: Optional[int] = None
    #: 写 wf_tenant_members 时用的租户内角色，只在给了 tenant_id 时有意义
    tenant_role: Literal["admin", "member"] = "member"


class UserUpdate(BaseModel):
    """更新用户请求。

    同一个模型被两处复用：`PATCH /users/me`（改自己）和
    `PATCH /users/{id}`（管理员改别人）。`tenant_id` 只有管理员那条路能用，
    `update_me` 会显式拒绝 —— 否则任何人都能把自己搬到别的租户去。
    """
    password: Optional[str] = Field(default=None, min_length=PASSWORD_MIN_LEN, max_length=PASSWORD_MAX_LEN)
    is_active: Optional[bool] = None
    is_superuser: Optional[bool] = None
    tenant_id: Optional[int] = None


class UserLogin(BaseModel):
    """JSON 方式登录请求（备用，推荐使用 OAuth2 表单登录）。"""
    username: str
    password: str


class User(UserBase):
    """对外暴露的用户信息。"""
    id: int
    is_active: bool
    is_superuser: bool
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
    #: 在 wf_tenant_members 里的角色；None 表示不在租户成员表里
    tenant_role: Optional[str] = None
    #: 显式指定的「模型角色」（org 域角色 code）；None = 未指定，模型权限回落 tenant_role
    org_role_code: Optional[str] = None


class UserInDB(User):
    """内部使用的用户（含 hashed_password）。"""
    hashed_password: str
