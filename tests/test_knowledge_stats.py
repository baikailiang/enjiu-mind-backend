"""概览「最近更新」必须把文档导入活动算进去。"""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.models.import_task import KnowledgeImportTask
from app.models.knowledge import KnowledgeBase
from app.services import import_task_service, knowledge_service


def test_stats_last_updated_includes_document_activity():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    SessionFactory = sessionmaker(bind=engine, expire_on_commit=False)
    import app.models.base  # noqa: F401

    from app.db.base_class import Base

    Base.metadata.create_all(bind=engine)
    yesterday = datetime.now() - timedelta(days=1)
    today = datetime.now()
    with SessionFactory() as db:
        db.add(
            KnowledgeBase(
                id=1,
                name="最近更新测试库",
                description="",
                tenant_id=1,
                visibility="PUBLIC_TENANT",
                owner_id=1,
                created_at=yesterday,
                updated_at=yesterday,
            )
        )
        db.add(
            KnowledgeImportTask(
                task_id="t1",
                batch_id="b1",
                kb_id=1,
                filename="today.txt",
                file_size=10,
                config="{}",
                status="success",
                image_paths_json="[]",
                tenant_id=1,
                owner_id=1,
                source_path="/tmp/today.txt",
                output_dir="parsed/t1",
                created_at=today,
                updated_at=today,
            )
        )
        db.commit()

        stats = knowledge_service.get_stats(db)
        assert stats.last_updated_at is not None
        # 知识库行是昨天，但今天有文档导入，最近更新应取今天
        assert stats.last_updated_at.date() == today.date()


def test_create_task_touches_kb_updated_at():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    SessionFactory = sessionmaker(bind=engine, expire_on_commit=False)
    import app.models.base  # noqa: F401

    from app.db.base_class import Base

    Base.metadata.create_all(bind=engine)
    old = datetime.now() - timedelta(days=3)
    with SessionFactory() as db:
        db.add(
            KnowledgeBase(
                id=1,
                name="更新时间测试库",
                description="",
                tenant_id=1,
                visibility="PUBLIC_TENANT",
                owner_id=1,
                created_at=old,
                updated_at=old,
            )
        )
        db.commit()
        import_task_service.create_task(
            db,
            kb_id=1,
            batch_id="b1",
            task_id="t1",
            filename="new.txt",
            file_size=1,
            source_path="/tmp/new.txt",
            output_dir="parsed/t1",
            config="{}",
        )
        db.commit()
        kb = db.get(KnowledgeBase, 1)
        db.refresh(kb)
        assert kb.updated_at > old
