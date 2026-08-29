"""
用户服务层：封装用户相关的数据库操作，供 API 层调用。
"""
from typing import Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.security import get_password_hash, verify_password
from app.models.user import User
from app.schemas.user import UserCreate, UserUpdate


def get_by_username(db: Session, username: str) -> Optional[User]:
    return db.scalar(select(User).where(User.username == username))


def get_by_id(db: Session, user_id: int) -> Optional[User]:
    return db.get(User, user_id)


def create(db: Session, user_in: UserCreate) -> User:
    user = User(
        username=user_in.username,
        hashed_password=get_password_hash(user_in.password),
        is_active=user_in.is_active,
        is_superuser=user_in.is_superuser,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


def update(db: Session, db_user: User, user_in: UserUpdate) -> User:
    data = user_in.model_dump(exclude_unset=True)
    if "password" in data and data["password"]:
        db_user.hashed_password = get_password_hash(data.pop("password"))
    else:
        data.pop("password", None)
    for field, value in data.items():
        setattr(db_user, field, value)
    db.add(db_user)
    db.commit()
    db.refresh(db_user)
    return db_user


def delete(db: Session, db_user: User) -> None:
    db.delete(db_user)
    db.commit()


def authenticate(db: Session, username: str, password: str) -> Optional[User]:
    """
    校验用户名和密码。返回 User 或 None。
    """
    user = get_by_username(db, username)
    if not user:
        return None
    if not verify_password(password, user.hashed_password):
        return None
    return user
