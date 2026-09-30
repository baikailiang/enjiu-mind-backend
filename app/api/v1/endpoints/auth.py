"""
鉴权相关接口：登录、获取当前用户信息、注册（受超级管理员保护）。
"""
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.security import OAuth2PasswordRequestForm
from sqlalchemy.orm import Session

from app.api.deps import get_current_active_user, get_current_superuser, get_db
from app.models.user import User
from app.schemas.common import Msg
from app.schemas.token import Token
from app.schemas.user import User as UserSchema
from app.schemas.user import UserCreate
from app.services import user_service
from app.core.security import create_access_token

router = APIRouter(prefix="/auth", tags=["鉴权"])


@router.post(
    "/login",
    response_model=Token,
    summary="用户登录",
    description="使用 OAuth2 密码模式登录；表单字段：username、password。",
)
def login(
    db: Annotated[Session, Depends(get_db)],
    form_data: Annotated[OAuth2PasswordRequestForm, Depends()],
) -> Token:
    """
    用户登录。

    - **username**: 用户名
    - **password**: 明文密码
    """
    user = user_service.authenticate(db, username=form_data.username, password=form_data.password)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="用户名或密码错误",
            headers={"WWW-Authenticate": "Bearer"},
        )
    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="用户已停用，请联系管理员",
        )

    access_token = create_access_token(subject=user.id)
    return Token(access_token=access_token, token_type="bearer")


@router.post(
    "/register",
    response_model=UserSchema,
    status_code=status.HTTP_201_CREATED,
    summary="注册新用户（仅超级管理员）",
)
def register(
    db: Annotated[Session, Depends(get_db)],
    user_in: UserCreate,
    _: Annotated[User, Depends(get_current_superuser)],
) -> UserSchema:
    """
    创建新用户。仅超级管理员可调用。

    保留这个路径是为了兼容既有调用方（Swagger 脚本、外部集成）。
    **界面走的是 `POST /users`** —— 那里除了建人还会写审计、返回租户信息，
    能力是这里的超集。两处最终都落到 `user_service.create`，
    所以租户归属的维护逻辑只有一份。
    """
    if user_service.get_by_username(db, user_in.username):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="用户名已存在",
        )
    user = user_service.create(db, user_in=user_in)
    return UserSchema.model_validate(user)


@router.get(
    "/me",
    response_model=UserSchema,
    summary="获取当前登录用户信息",
)
def read_me(
    current_user: Annotated[User, Depends(get_current_active_user)],
) -> UserSchema:
    return UserSchema.model_validate(current_user)


@router.post(
    "/logout",
    response_model=Msg,
    summary="用户登出",
    description="JWT 无状态，客户端清除 Token 即可；服务端可在此扩展黑名单逻辑。",
)
def logout(_: Annotated[User, Depends(get_current_active_user)]) -> Msg:
    return Msg(msg="已登出")
