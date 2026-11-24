"""智能专题：聚类、人工归属与合并的纯服务测试（不依赖外部向量/LLM）。"""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.models.import_task import KnowledgeImportTask
from app.models.knowledge import KnowledgeBase
from app.models.knowledge_topic import (
    TOPIC_SOURCE_MANUAL,
    KnowledgeTopic,
    KnowledgeTopicDocument,
)
from app.services import knowledge_topic_service as service


def _vectors():
    # 两组相近向量 + 一个离群点
    return {
        "t1": [1.0, 0.0, 0.0],
        "t2": [0.99, 0.1, 0.0],
        "t3": [0.0, 1.0, 0.0],
        "t4": [0.0, 0.98, 0.1],
        "t5": [0.0, 0.0, 1.0],
    }


@pytest.fixture()
def env(monkeypatch):
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    SessionFactory = sessionmaker(bind=engine, expire_on_commit=False)
    import app.models.base  # noqa: F401

    from app.db.base_class import Base

    Base.metadata.create_all(bind=engine)
    with SessionFactory() as db:
        db.add(
            KnowledgeBase(
                id=1,
                name="专题测试库",
                description="",
                tenant_id=1,
                visibility="PUBLIC_TENANT",
                owner_id=1,
            )
        )
        for index, task_id in enumerate(_vectors(), start=1):
            db.add(
                KnowledgeImportTask(
                    task_id=task_id,
                    batch_id="b1",
                    kb_id=1,
                    filename=f"{task_id}.txt",
                    config="{}",
                    status="success",
                    image_paths_json="[]",
                    tenant_id=1,
                    owner_id=1,
                    source_path=f"/tmp/{task_id}.txt",
                    output_dir=f"parsed/{task_id}",
                    summary=f"文档 {task_id} 的内容",
                )
            )
        db.commit()

    monkeypatch.setattr(
        service, "embed_tasks", lambda _db, _kb, tasks: {
            task.task_id: service._normalize(_vectors()[task.task_id])
            for task in tasks
        }
    )
    monkeypatch.setattr(
        service, "name_topic", lambda *_a, **_k: ("测试专题", ["关键词"])
    )
    monkeypatch.setattr("app.core.config.settings.TOPIC_MIN_DOCS", 2)
    monkeypatch.setattr("app.core.config.settings.TOPIC_SIMILARITY_THRESHOLD", 0.7)
    monkeypatch.setattr("app.core.config.settings.TOPIC_MAX_TOPICS", 10)
    return SessionFactory


def test_cluster_vectors_groups_similar_documents():
    vectors = [
        service._normalize([1.0, 0.0, 0.0]),
        service._normalize([0.99, 0.1, 0.0]),
        service._normalize([0.0, 1.0, 0.0]),
    ]
    groups = service.cluster_vectors(vectors, threshold=0.7)
    sizes = sorted(len(group) for group in groups)
    assert sizes == [1, 2]


def test_organize_creates_topic_and_keeps_manual_assignment(env):
    SessionFactory = env
    with SessionFactory() as db:
        result = service.run_organize(db, kb_id=1, mode="rebuild")
        assert result["topics"] == 2
        assert result["assigned"] == 4
        assert result["unassigned"] == 1
        topics = list(db.scalars(select(KnowledgeTopic)).all())
        assert len(topics) == 2

        # 人工把离群文档 t5 移到第一个专题
        service.assign_document(db, kb_id=1, task_id="t5", topic_id=topics[0].id)
        db.commit()
        mapping = db.scalar(
            select(KnowledgeTopicDocument).where(
                KnowledgeTopicDocument.task_id == "t5"
            )
        )
        assert mapping is not None and mapping.source == TOPIC_SOURCE_MANUAL

        # 重建不应该把人工移动覆盖掉
        service.run_organize(db, kb_id=1, mode="rebuild")
        mapping = db.scalar(
            select(KnowledgeTopicDocument).where(
                KnowledgeTopicDocument.task_id == "t5"
            )
        )
        assert mapping is not None and mapping.topic_id == topics[0].id


def test_merge_and_assign_helpers(env):
    SessionFactory = env
    with SessionFactory() as db:
        service.run_organize(db, kb_id=1, mode="rebuild")
        topics = list(db.scalars(select(KnowledgeTopic).order_by(KnowledgeTopic.id)).all())
        assert len(topics) == 2
        remaining = service.merge_topics(
            db, kb_id=1, topic_ids=[topics[0].id, topics[1].id], name="合并专题"
        )
        db.commit()
        assert remaining.name == "合并专题"
        assert remaining.name_locked is True
        assert db.get(KnowledgeTopic, topics[1].id) is None
        assert (
            db.scalar(
                select(KnowledgeTopicDocument).where(
                    KnowledgeTopicDocument.topic_id == remaining.id
                )
            )
            is not None
        )
