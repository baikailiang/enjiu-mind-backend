"""
SQLAlchemy 声明基类。

所有 ORM 模型继承自本模块的 Base。
"""
from sqlalchemy.orm import DeclarativeBase


class Base(DeclarativeBase):
    """所有 ORM 模型的统一基类。"""
    pass
