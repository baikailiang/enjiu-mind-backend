"""知识广场：发布、可见性、关注、搜索排序。"""
from __future__ import annotations

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db.base_class import Base
from app.models.knowledge import KnowledgeBase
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


def test_publish_list_follow_and_unpublish():
    Session = _session_factory()
    with Session() as db:
        public = _kb("公开制度库")
        hidden = _kb("未发布库")
        private = _kb("私有库", visibility=VISIBILITY_PRIVATE)
        db.add_all([public, hidden, private])
        db.commit()
        db.refresh(public)
        db.refresh(hidden)
        db.refresh(private)

        ctx = _ctx()
        knowledge_plaza_service.publish(
            db,
            kb=public,
            ctx=ctx,
            user_id=1,
            summary="制度与流程",
            tags=["制度", "流程"],
        )
        items, total = knowledge_plaza_service.list_plaza(db, ctx=ctx)
        assert total == 1
        assert items[0]["id"] == public.id
        assert items[0]["summary"] == "制度与流程"
        assert items[0]["tags"] == ["制度", "流程"]
        assert items[0]["is_following"] is False

        name_result, name_total = knowledge_plaza_service.list_plaza(
            db, ctx=ctx, keyword="制度"
        )
        assert name_total == 1 and name_result[0]["id"] == public.id

        follow = knowledge_plaza_service.follow(db, kb=public, ctx=ctx)
        assert follow.follow_count == 1
        following, following_total = knowledge_plaza_service.list_plaza(
            db, ctx=ctx, following_only=True
        )
        assert following_total == 1
        assert following[0]["is_following"] is True

        view = knowledge_plaza_service.record_view(db, kb=public, ctx=ctx)
        assert view.view_count == 1

        knowledge_plaza_service.unpublish(db, kb=public, ctx=ctx)
        after, after_total = knowledge_plaza_service.list_plaza(db, ctx=ctx)
        assert after_total == 0 and after == []


def test_only_public_kb_can_publish():
    Session = _session_factory()
    with Session() as db:
        private = _kb("私有库", visibility=VISIBILITY_PRIVATE)
        db.add(private)
        db.commit()
        db.refresh(private)
        ctx = _ctx()
        try:
            knowledge_plaza_service.publish(
                db, kb=private, ctx=ctx, user_id=1
            )
        except knowledge_plaza_service.PlazaError as exc:
            assert "组织内公开" in exc.message
        else:
            raise AssertionError("private kb should not be publishable")


def test_plaza_topics_only_from_published_kbs():
    Session = _session_factory()
    with Session() as db:
        from app.models.knowledge_topic import KnowledgeTopic

        public = _kb("公开专题库")
        private = _kb("私有专题库", visibility="PRIVATE")
        db.add_all([public, private])
        db.commit()
        db.refresh(public)
        db.refresh(private)
        public_topic = KnowledgeTopic(
            tenant_id=1,
            kb_id=public.id,
            name="制度专题",
            description="制度资料",
            doc_count=3,
            status="active",
            keywords_json="[]",
            centroid_json="[]",
        )
        private_topic = KnowledgeTopic(
            tenant_id=1,
            kb_id=private.id,
            name="私有专题",
            description="不应出现",
            doc_count=5,
            status="active",
            keywords_json="[]",
            centroid_json="[]",
        )
        db.add_all([public_topic, private_topic])
        db.commit()
        ctx = _ctx()
        knowledge_plaza_service.publish(
            db, kb=public, ctx=ctx, user_id=1
        )
        topics = knowledge_plaza_service.list_topics(db, ctx=ctx)
        assert [item["name"] for item in topics] == ["制度专题"]
        assert topics[0]["kb_name"] == "公开专题库"


class _FakeStorage:
    def __init__(self):
        self.saved: dict[str, tuple[bytes, str]] = {}

    def save_bytes(self, key: str, data: bytes, content_type: str = ""):
        from types import SimpleNamespace

        self.saved[key] = (data, content_type)
        return SimpleNamespace(key=key)

    def delete(self, key: str) -> bool:
        return self.saved.pop(key, None) is not None


def test_cover_upload_and_delete(monkeypatch):
    Session = _session_factory()
    storage = _FakeStorage()
    monkeypatch.setattr(
        knowledge_plaza_service, "get_storage", lambda: storage
    )
    with Session() as db:
        kb = _kb("封面库")
        db.add(kb)
        db.commit()
        db.refresh(kb)
        ctx = _ctx()
        knowledge_plaza_service.publish(db, kb=kb, ctx=ctx, user_id=1)

        entry = knowledge_plaza_service.store_cover(
            db,
            kb=kb,
            ctx=ctx,
            data=b"\x89PNG\r\n\x1a\n" + b"0" * 64,
            mime="image/png",
            extension="png",
            actor_id=1,
        )
        assert entry.cover_storage_key
        assert entry.cover_mime == "image/png"
        key = entry.cover_storage_key
        assert key in storage.saved

        items, _ = knowledge_plaza_service.list_plaza(db, ctx=ctx)
        assert items[0]["cover_url"] == f"/api/v1/knowledge/{kb.id}/plaza/cover"
        assert (
            knowledge_plaza_service.cover_key_for(db, kb=kb, ctx=ctx) == key
        )

        knowledge_plaza_service.delete_cover(
            db, kb=kb, ctx=ctx, actor_id=1
        )
        assert key not in storage.saved
        assert (
            knowledge_plaza_service.cover_key_for(db, kb=kb, ctx=ctx) is None
        )


def test_admin_unpublish_and_audit():
    Session = _session_factory()
    with Session() as db:
        kb = _kb("待治理库")
        db.add(kb)
        db.commit()
        db.refresh(kb)
        owner_ctx = _ctx()
        knowledge_plaza_service.publish(
            db, kb=kb, ctx=owner_ctx, user_id=1
        )

        member_ctx = _ctx(user_id=2)
        try:
            knowledge_plaza_service.admin_unpublish(
                db,
                kb=kb,
                ctx=member_ctx,
                actor_id=2,
                reason="无权限",
            )
        except knowledge_plaza_service.PlazaError as exc:
            assert exc.status_code == 403
        else:
            raise AssertionError("member should not moderate plaza")

        try:
            knowledge_plaza_service.list_audit(db, ctx=member_ctx)
        except knowledge_plaza_service.PlazaError as exc:
            assert exc.status_code == 403
        else:
            raise AssertionError("member should not read plaza audit")

        admin_ctx = permission_service.PermissionContext(
            user_id=9, tenant_id=1, tenant_role="admin"
        )
        entry = knowledge_plaza_service.admin_unpublish(
            db,
            kb=kb,
            ctx=admin_ctx,
            actor_id=9,
            reason="内容不适宜公开展示",
        )
        assert entry.status == "hidden"
        items, total = knowledge_plaza_service.list_plaza(db, ctx=owner_ctx)
        assert total == 0 and items == []

        rows = knowledge_plaza_service.list_audit(db, ctx=admin_ctx)
        actions = [row["action"] for row in rows]
        assert actions[:2] == ["admin_unpublish", "publish"]
        assert rows[0]["reason"] == "内容不适宜公开展示"


def test_reactions_and_comments():
    Session = _session_factory()
    with Session() as db:
        _seed_users(db)
        kb = _kb("互动库")
        db.add(kb)
        db.commit()
        db.refresh(kb)
        ctx = _ctx()
        other = _ctx(user_id=2)
        knowledge_plaza_service.publish(db, kb=kb, ctx=ctx, user_id=1)

        first = knowledge_plaza_service.toggle_reaction(
            db, kb=kb, ctx=ctx, kind="like"
        )
        assert first["active"] is True and first["like_count"] == 1
        second = knowledge_plaza_service.toggle_reaction(
            db, kb=kb, ctx=ctx, kind="like"
        )
        assert second["active"] is False and second["like_count"] == 0
        favorite = knowledge_plaza_service.toggle_reaction(
            db, kb=kb, ctx=ctx, kind="favorite"
        )
        assert favorite["active"] is True and favorite["favorite_count"] == 1

        comment = knowledge_plaza_service.add_comment(
            db, kb=kb, ctx=ctx, content="这个库很有用"
        )
        assert comment["username"] == "admin"
        items, total = knowledge_plaza_service.list_comments(
            db, kb=kb, ctx=ctx
        )
        assert total == 1 and items[0]["content"] == "这个库很有用"

        listed, _ = knowledge_plaza_service.list_plaza(db, ctx=ctx)
        assert listed[0]["liked"] is False
        assert listed[0]["favorited"] is True
        assert listed[0]["comment_count"] == 1

        try:
            knowledge_plaza_service.delete_comment(
                db, kb=kb, ctx=other, comment_id=comment["id"]
            )
        except knowledge_plaza_service.PlazaError as exc:
            assert exc.status_code == 403
        else:
            raise AssertionError("other user should not delete comment")

        knowledge_plaza_service.delete_comment(
            db, kb=kb, ctx=ctx, comment_id=comment["id"]
        )
        _, total_after = knowledge_plaza_service.list_comments(
            db, kb=kb, ctx=ctx
        )
        assert total_after == 0
        entry = knowledge_plaza_service.get_entry(db, kb.id)
        assert entry is not None and entry.comment_count == 0


def test_review_queue_flow():
    Session = _session_factory()
    with Session() as db:
        _seed_users(db)
        kb = _kb("待审核库")
        db.add(kb)
        db.commit()
        db.refresh(kb)
        owner = _ctx()
        knowledge_plaza_service.submit_review(
            db,
            kb=kb,
            ctx=owner,
            user_id=1,
            summary="等待审核",
            tags=["审核"],
            note="请管理员审核",
        )
        entry = knowledge_plaza_service.get_entry(db, kb.id)
        assert entry is not None and entry.status == "pending"
        items, total = knowledge_plaza_service.list_plaza(db, ctx=owner)
        assert total == 0 and items == []

        admin_ctx = permission_service.PermissionContext(
            user_id=9, tenant_id=1, tenant_role="admin"
        )
        queue = knowledge_plaza_service.review_queue(db, ctx=admin_ctx)
        assert len(queue) == 1
        assert queue[0]["summary"] == "等待审核"
        assert queue[0]["submitted_by_name"] == "admin"

        knowledge_plaza_service.review_approve(
            db, kb=kb, ctx=admin_ctx, actor_id=9, note="通过"
        )
        items, total = knowledge_plaza_service.list_plaza(db, ctx=owner)
        assert total == 1 and items[0]["id"] == kb.id

        reject_kb = _kb("待驳回库")
        db.add(reject_kb)
        db.commit()
        db.refresh(reject_kb)
        knowledge_plaza_service.submit_review(
            db, kb=reject_kb, ctx=owner, user_id=1, summary="驳回测试"
        )
        knowledge_plaza_service.review_reject(
            db,
            kb=reject_kb,
            ctx=admin_ctx,
            actor_id=9,
            reason="内容不完整",
        )
        assert (
            knowledge_plaza_service.get_entry(db, reject_kb.id).status
            == "hidden"
        )
        rows = knowledge_plaza_service.list_audit(db, ctx=admin_ctx)
        actions = {row["action"] for row in rows}
        assert {"submit_review", "review_approve", "review_reject"} <= actions


def test_aggregate_topics_across_kbs():
    Session = _session_factory()
    with Session() as db:
        from app.models.knowledge_topic import KnowledgeTopic

        first = _kb("制度一库")
        second = _kb("制度二库")
        hidden = _kb("隐藏库")
        db.add_all([first, second, hidden])
        db.commit()
        for kb in (first, second, hidden):
            db.refresh(kb)
        ctx = _ctx()
        knowledge_plaza_service.publish(db, kb=first, ctx=ctx, user_id=1)
        knowledge_plaza_service.publish(db, kb=second, ctx=ctx, user_id=1)
        db.add_all(
            [
                KnowledgeTopic(
                    tenant_id=1,
                    kb_id=first.id,
                    name="制度专题",
                    description="",
                    doc_count=3,
                    status="active",
                    keywords_json="[]",
                    centroid_json="[]",
                ),
                KnowledgeTopic(
                    tenant_id=1,
                    kb_id=second.id,
                    name=" 制度专题 ",
                    description="",
                    doc_count=2,
                    status="active",
                    keywords_json="[]",
                    centroid_json="[]",
                ),
                KnowledgeTopic(
                    tenant_id=1,
                    kb_id=hidden.id,
                    name="制度专题",
                    description="",
                    doc_count=9,
                    status="active",
                    keywords_json="[]",
                    centroid_json="[]",
                ),
            ]
        )
        db.commit()
        groups = knowledge_plaza_service.aggregate_topics(db, ctx=ctx)
        assert len(groups) == 1
        assert groups[0]["name"] == "制度专题"
        assert groups[0]["doc_count"] == 5
        assert groups[0]["kb_count"] == 2


def test_hot_documents_and_full_text_search():
    Session = _session_factory()
    with Session() as db:
        from app.models.import_task import KnowledgeImportTask
        from app.models.knowledge_chunk import KnowledgeChunk

        public = _kb("文档库")
        hidden = _kb("未发布库")
        db.add_all([public, hidden])
        db.commit()
        for kb in (public, hidden):
            db.refresh(kb)
        ctx = _ctx()
        knowledge_plaza_service.publish(db, kb=public, ctx=ctx, user_id=1)

        def task(kb, task_id, filename):
            return KnowledgeImportTask(
                task_id=task_id,
                batch_id="batch",
                kb_id=kb.id,
                filename=filename,
                file_size=1024,
                config="{}",
                image_paths_json="[]",
                task_type="document",
                status="success",
                tenant_id=1,
                owner_id=1,
            )

        visible = task(public, "task-visible", "员工手册.pdf")
        invisible = task(hidden, "task-hidden", "员工手册-内部.pdf")
        db.add_all([visible, invisible])
        db.commit()
        db.add_all(
            [
                KnowledgeChunk(
                    tenant_id=1,
                    kb_id=public.id,
                    task_id=visible.task_id,
                    chunk_index=0,
                    media_type="document",
                    content_kind="text",
                    content="员工手册规定年假为十天，需提前申请。",
                ),
                KnowledgeChunk(
                    tenant_id=1,
                    kb_id=hidden.id,
                    task_id=invisible.task_id,
                    chunk_index=0,
                    media_type="document",
                    content_kind="text",
                    content="员工手册内部版本，年假为十五天。",
                ),
            ]
        )
        db.commit()

        docs = knowledge_plaza_service.list_hot_documents(db, ctx=ctx)
        assert [item["task_id"] for item in docs] == ["task-visible"]

        found = knowledge_plaza_service.search_documents(
            db, ctx=ctx, keyword="年假"
        )
        assert [item["task_id"] for item in found] == ["task-visible"]
        assert "十天" in found[0]["snippet"]

        count = knowledge_plaza_service.record_doc_view(
            db, kb=public, ctx=ctx, task_id="task-visible"
        )
        assert count == 1
        docs = knowledge_plaza_service.list_hot_documents(db, ctx=ctx)
        assert docs[0]["view_count"] == 1


def test_recommendations_prefer_matching_category():
    Session = _session_factory()
    with Session() as db:
        followed = _kb("已关注库")
        followed.category_id = 10
        similar = _kb("同类目库")
        similar.category_id = 10
        other = _kb("其他类目库")
        other.category_id = 20
        db.add_all([followed, similar, other])
        db.commit()
        for kb in (followed, similar, other):
            db.refresh(kb)
        ctx = _ctx()
        for kb in (followed, similar, other):
            knowledge_plaza_service.publish(db, kb=kb, ctx=ctx, user_id=1)
        knowledge_plaza_service.follow(db, kb=followed, ctx=ctx)

        items = knowledge_plaza_service.recommendations(db, ctx=ctx)
        assert items
        assert items[0]["id"] == similar.id
        assert all(item["id"] != followed.id for item in items)
