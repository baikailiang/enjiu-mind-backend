"""
用户管理接口。
"""
from typing import Annotated, List

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session

from app.api.deps import get_current_active_user, get_current_superuser, get_db
from app.models.user import User
from app.schemas.user import User as UserSchema
from app.schemas.user import UserUpdate
from app.services import user_service

router = APIRouter(prefix="/users", tags=["用户管理"])


@router.get(
    "/",
    response_model=List[UserSchema],
    summary="获取用户列表（仅超级管理员）",
)
def list_users(
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_superuser)],
    skip: int = 0,
    limit: int = 50,
) -> List[UserSchema]:
    from sqlalchemy import select

    stmt = select(User).offset(skip).limit(limit)
    users = db.scalars(stmt).all()
    return [UserSchema.model_validate(u) for u in users]


@router.get(
    "/{user_id}",
    response_model=UserSchema,
    summary="按 ID 获取用户（仅超级管理员）",
)
def get_user(
    user_id: int,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_superuser)],
) -> UserSchema:
    user = user_service.get_by_id(db, user_id)
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="用户不存在")
    return UserSchema.model_validate(user)


@router.patch(
    "/me",
    response_model=UserSchema,
    summary="修改自己的基础信息",
)
def update_me(
    user_in: UserUpdate,
    db: Annotated[Session, Depends(get_db)],
    current_user: Annotated[User, Depends(get_current_active_user)],
) -> UserSchema:
    # 普通用户不能修改自身的 is_active / is_superuser
    if user_in.is_active is not None or user_in.is_superuser is not None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="无权修改自身状态字段",
        )
    user = user_service.update(db, db_user=current_user, user_in=user_in)
    return UserSchema.model_validate(user)
