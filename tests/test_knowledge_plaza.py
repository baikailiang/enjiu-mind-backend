"""知识广场服务：发布、下架、浏览、检索与收藏。

web 端广场接口已下线，这里只覆盖桌面端 /desktop-plaza 仍在使用的服务能力。
"""
from __future__ import annotations

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db.base_class import Base
from app.models.import_task import (
    IMPORT_STATUS_SUCCESS,
    TASK_TYPE_DOCUMENT,
    KnowledgeImportTask,
)
from app.models.knowledge import KnowledgeBase
from app.models.knowledge_chunk import KnowledgeChunk
from app.models.knowledge_plaza import PLAZA_STATUS_HIDDEN, PLAZA_STATUS_PUBLISHED
from app.models.tenant import VISIBILITY_PRIVATE
from app.models.user import User
from app.services import knowledge_plaza_service, permission_service


def _session_factory():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    import app.models.base as _models_base  # noqa: F401

    Base.metadata.create_all(bind=engine)
    return sessionmaker(
        bind=engine,
        autocommit=False,
        autoflush=False,
        expire_on_commit=False,
    )


def _ctx(user_id: int = 1, tenant_id: int = 1) -> permission_service.PermissionContext:
    return permission_service.PermissionContext(
        user_id=user_id, tenant_id=tenant_id
    )


def _kb(name: str, *, owner_id: int = 1, visibility=None) -> KnowledgeBase:
    return KnowledgeBase(
        name=name,
        description=f"{name} 的描述",
        tenant_id=1,
        owner_id=owner_id,
        visibility=visibility or "PUBLIC_TENANT",
        scope_type="tenant",
        doc_count=0,
    )


def _seed_users(db):
    db.add_all(
        [
            User(id=1, username="admin", hashed_password="x", tenant_id=1),
            User(id=2, username="member", hashed_password="x", tenant_id=1),
        ]
    )
    db.commit()


def _document(db, kb_id: int, task_id: str, text: str) -> None:
    db.add(
        KnowledgeImportTask(
            task_id=task_id,
            batch_id="demo",
            tenant_id=1,
            kb_id=kb_id,
            filename=f"{task_id}.md",
            source_path="",
            output_dir="",
            config="{}",
            image_paths_json="[]",
            file_size=10,
            status=IMPORT_STATUS_SUCCESS,
            task_type=TASK_TYPE_DOCUMENT,
            owner_id=1,
        )
    )
    db.add(
        KnowledgeChunk(
            task_id=task_id, kb_id=kb_id, tenant_id=1, chunk_index=0, content=text
        )
    )
    db.commit()


def test_publish_writes_summary_tags_and_desktop_metadata():
    Session = _session_factory()
    with Session() as db:
        _seed_users(db)
        kb = _kb("机械制造基础")
        db.add(kb)
        db.commit()
        db.refresh(kb)
        ctx = _ctx()

        entry = knowledge_plaza_service.publish(
            db,
            kb=kb,
            ctx=ctx,
            user_id=1,
            summary="制度与流程",
            tags=["教学", "流程"],
            desktop_metadata=("course", "机械设计", "王老师"),
        )
        assert entry.status == PLAZA_STATUS_PUBLISHED
        assert entry.summary == "制度与流程"
        assert entry.desktop_kind == "course"
        assert entry.desktop_course == "机械设计"
        assert entry.desktop_about == "王老师"
        assert knowledge_plaza_service._parse_tags(entry.tags_json) == ["教学", "流程"]
        assert entry.published_by == 1
        assert entry.publication_revision == 1

        again = knowledge_plaza_service.publish(db, kb=kb, ctx=ctx, user_id=1)
        assert again.publication_revision == 1  # 已发布态重复发布不增版本

        assert knowledge_plaza_service.status_map(db, [kb.id]) == {
            kb.id: PLAZA_STATUS_PUBLISHED
        }
        assert knowledge_plaza_service.status_map(db, []) == {}


def test_publish_requires_manage_permission():
    Session = _session_factory()
    with Session() as db:
        _seed_users(db)
        kb = _kb("他人知识库")
        db.add(kb)
        db.commit()
        db.refresh(kb)

        with pytest.raises(knowledge_plaza_service.PlazaError) as exc:
            knowledge_plaza_service.publish(
                db, kb=kb, ctx=_ctx(user_id=2), user_id=2
            )
        assert exc.value.status_code == 403


def test_only_public_kb_can_publish():
    Session = _session_factory()
    with Session() as db:
        _seed_users(db)
        private = _kb("私有库", visibility=VISIBILITY_PRIVATE)
        db.add(private)
        db.commit()
        db.refresh(private)
        with pytest.raises(knowledge_plaza_service.PlazaError) as exc:
            knowledge_plaza_service.publish(
                db, kb=private, ctx=_ctx(), user_id=1
            )
        assert "组织内公开" in exc.value.message


def test_record_view_requires_published_and_counts():
    Session = _session_factory()
    with Session() as db:
        _seed_users(db)
        kb = _kb("公开制度库")
        db.add(kb)
        db.commit()
        db.refresh(kb)
        ctx = _ctx()

        with pytest.raises(knowledge_plaza_service.PlazaError) as exc:
            knowledge_plaza_service.record_view(db, kb=kb, ctx=ctx)
        assert exc.value.status_code == 404

        knowledge_plaza_service.publish(db, kb=kb, ctx=ctx, user_id=1)
        assert knowledge_plaza_service.record_view(db, kb=kb, ctx=ctx).view_count == 1
        assert knowledge_plaza_service.record_view(db, kb=kb, ctx=ctx).view_count == 2


def test_unpublish_hides_entry_but_keeps_kb():
    Session = _session_factory()
    with Session() as db:
        _seed_users(db)
        kb = _kb("公开制度库")
        db.add(kb)
        db.commit()
        db.refresh(kb)
        ctx = _ctx()

        knowledge_plaza_service.publish(db, kb=kb, ctx=ctx, user_id=1)
        entry = knowledge_plaza_service.unpublish(db, kb=kb, ctx=ctx, actor_id=1)
        assert entry.status == PLAZA_STATUS_HIDDEN
        assert db.get(KnowledgeBase, kb.id).is_deleted is False
        assert knowledge_plaza_service.status_map(db, [kb.id]) == {
            kb.id: PLAZA_STATUS_HIDDEN
        }


def test_search_documents_only_covers_published_kbs():
    Session = _session_factory()
    with Session() as db:
        _seed_users(db)
        public = _kb("公开库")
        hidden = _kb("未发布库")
        db.add_all([public, hidden])
        db.commit()
        db.refresh(public)
        db.refresh(hidden)
        _document(db, public.id, "handout", "课程要求：按期提交实验报告")
        _document(db, public.id, "guide", "课程要求：实验前完成预习")
        _document(db, hidden.id, "secret", "课程要求：内部草稿")
        ctx = _ctx()

        knowledge_plaza_service.publish(db, kb=public, ctx=ctx, user_id=1)
        found = knowledge_plaza_service.search_documents(
            db, ctx=ctx, keyword="课程要求"
        )
        assert {item["task_id"] for item in found} == {"handout", "guide"}
        assert {item["kb_id"] for item in found} == {public.id}
        assert all("课程要求" in item["snippet"] for item in found)
        assert len(
            knowledge_plaza_service.search_documents(
                db, ctx=ctx, keyword="课程要求", limit=1
            )
        ) == 1

        assert knowledge_plaza_service.search_documents(
            db, ctx=_ctx(tenant_id=2), keyword="课程要求"
        ) == []

        knowledge_plaza_service.unpublish(db, kb=public, ctx=ctx, actor_id=1)
        assert (
            knowledge_plaza_service.search_documents(db, ctx=ctx, keyword="课程要求")
            == []
        )


def test_toggle_favorite_reaction():
    Session = _session_factory()
    with Session() as db:
        _seed_users(db)
        kb = _kb("公开制度库")
        db.add(kb)
        db.commit()
        db.refresh(kb)
        ctx = _ctx()

        knowledge_plaza_service.publish(db, kb=kb, ctx=ctx, user_id=1)
        first = knowledge_plaza_service.toggle_reaction(
            db, kb=kb, ctx=_ctx(user_id=2), kind="favorite"
        )
        assert first == {
            "kind": "favorite",
            "active": True,
            "like_count": 0,
            "favorite_count": 1,
        }
        second = knowledge_plaza_service.toggle_reaction(
            db, kb=kb, ctx=_ctx(user_id=2), kind="favorite"
        )
        assert second == {
            "kind": "favorite",
            "active": False,
            "like_count": 0,
            "favorite_count": 0,
        }
        with pytest.raises(knowledge_plaza_service.PlazaError):
            knowledge_plaza_service.toggle_reaction(
                db, kb=kb, ctx=ctx, kind="share"
            )
