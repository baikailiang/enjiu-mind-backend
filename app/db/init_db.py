"""
数据库初始化脚本：建表 + 创建初始超级管理员。

使用方式：
    python -m app.db.init_db
"""
import logging

from sqlalchemy.exc import OperationalError

from app.core.config import settings
from app.core.security import get_password_hash
from app.db.base_class import Base
from app.db.session import SessionLocal, engine

# 导入模型，让 SQLAlchemy metadata 能发现所有表
from app.models import base  # noqa: F401
from app.models.user import User

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("init_db")


def init_db() -> None:
    log.info("开始创建数据库表 ...")
    try:
        Base.metadata.create_all(bind=engine)
    except OperationalError as e:
        log.error("无法连接数据库：%s", e)
        log.error("请检查 .env 中 MYSQL_* 配置，并确认已创建数据库 %s", settings.MYSQL_DB)
        raise

    db = SessionLocal()
    try:
        admin = db.query(User).filter(User.username == settings.FIRST_SUPERUSER_USERNAME).first()
        if admin:
            log.info("超级管理员 %s 已存在，跳过创建。", settings.FIRST_SUPERUSER_USERNAME)
            return

        log.info(
            "创建初始超级管理员：username=%s",
            settings.FIRST_SUPERUSER_USERNAME,
        )
        user = User(
            username=settings.FIRST_SUPERUSER_USERNAME,
            hashed_password=get_password_hash(settings.FIRST_SUPERUSER_PASSWORD),
            is_active=True,
            is_superuser=True,
        )
        db.add(user)
        db.commit()
        log.info("初始超级管理员创建完成。")
    finally:
        db.close()


if __name__ == "__main__":
    init_db()
