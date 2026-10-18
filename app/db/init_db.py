"""
数据库初始化脚本：建表 + 创建初始超级管理员 + 超管绑定默认组织 owner。

使用方式：
    python -m app.db.init_db
"""
import logging

from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.security import get_password_hash
from app.db.base_class import Base
from app.db.session import SessionLocal, engine

# 导入模型，让 SQLAlchemy metadata 能发现所有表
from app.models import base  # noqa: F401
from app.models.tenant import Tenant, TenantMember
from app.models.user import User

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("init_db")


def _ensure_superuser_tenant_binding(db: Session, user: User) -> None:
    """把初始超管绑定为默认组织的 owner（幂等）。

    为什么需要：迁移 0021 只在**存量库**上回填 users.tenant_id；全新安装时超管是
    init_db 在迁移之后才创建的——users.tenant_id 留空、tenant_members 没有记录，
    租户角色会兜底成 member，删除 / 发布工作流这类要求「组织管理员权限」的操作
    全部被 403 拦下（真机测试实测）。这里补齐两件事：
      1. users.tenant_id 指向默认组织（已指向则不动）；
      2. tenant_members 里有一条 owner 记录（已有记录则不动，不覆盖手工调整过的角色）。
    """
    tenant = (
        db.query(Tenant).filter(Tenant.is_default.is_(True)).first()
        or db.query(Tenant).order_by(Tenant.id).first()
    )
    if tenant is None:
        tenant = Tenant(name="默认租户", is_default=True)
        db.add(tenant)
        db.flush()
        log.info("默认组织不存在，已创建：id=%s name=%s", tenant.id, tenant.name)

    changed: list[str] = []
    if user.tenant_id is None:
        user.tenant_id = tenant.id
        changed.append(f"users.tenant_id -> {tenant.id}")

    member = (
        db.query(TenantMember)
        .filter(TenantMember.tenant_id == tenant.id, TenantMember.user_id == user.id)
        .first()
    )
    if member is None:
        db.add(TenantMember(tenant_id=tenant.id, user_id=user.id, role="owner"))
        changed.append(f"tenant_members 增加 owner 记录 (tenant={tenant.id}, user={user.id})")

    if changed:
        db.commit()
        log.info("超管组织绑定完成：%s", "；".join(changed))
    else:
        log.info("超管组织绑定已就绪，跳过。")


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
            log.info("超级管理员 %s 已存在。", settings.FIRST_SUPERUSER_USERNAME)
        else:
            log.info(
                "创建初始超级管理员：username=%s",
                settings.FIRST_SUPERUSER_USERNAME,
            )
            admin = User(
                username=settings.FIRST_SUPERUSER_USERNAME,
                hashed_password=get_password_hash(settings.FIRST_SUPERUSER_PASSWORD),
                is_active=True,
                is_superuser=True,
            )
            db.add(admin)
            db.commit()
            log.info("初始超级管理员创建完成。")

        # 无论超管是新建的还是已存在的，都要确保组织绑定齐了——
        # 老库升级到加了这一步的版本后重跑 init_db 也能补上缺口。
        _ensure_superuser_tenant_binding(db, admin)
    finally:
        db.close()


if __name__ == "__main__":
    init_db()
