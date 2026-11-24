"""按知识库重建索引（重新向量化）的测试。

最关键的断言是**顺序**：`delete_by_task` 必须在写入之前被调用 ——
它不传 dim 时会遍历所有候选集合，先写后删会把刚写进去的新向量一起删掉；
而这种错在功能测试里几乎看不出来（数据最终「看起来」是写进去了）。
"""
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.config import settings
from app.db.base_class import Base
from app.models.import_task import (
    IMPORT_STATUS_SUCCESS,
    KnowledgeImportTask,
    TASK_TYPE_REINDEX,
)
from app.models.knowledge import KnowledgeBase
from app.services import document_indexer, import_task_service as its


@pytest.fixture
def env(tmp_path, monkeypatch):
    """内存库 + 临时产物目录。"""
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    SessionFactory = sessionmaker(bind=engine, expire_on_commit=False)
    import app.models.base  # noqa: F401
    Base.metadata.create_all(bind=engine)
    monkeypatch.setattr(settings, "PARSED_DIR", str(tmp_path / "parsed"))
    monkeypatch.setattr(settings, "MILVUS_URI", "http://milvus.test:19530")
    with SessionFactory() as db:
        db.add(
            KnowledgeBase(
                id=7, name="库", description="d", tenant_id=1,
                visibility="PUBLIC_TENANT", owner_id=1,
            )
        )
        db.commit()
    yield SimpleNamespace(session_factory=SessionFactory, tmp_path=tmp_path)


def _add_task(
    db,
    *,
    task_id,
    filename="a.md",
    kb_id=7,
    status=IMPORT_STATUS_SUCCESS,
    task_type="document",
    parent_task_id=None,
    batch_id="b0",
):
    db.add(
        KnowledgeImportTask(
            task_id=task_id, batch_id=batch_id, kb_id=kb_id, filename=filename,
            file_size=10, source_path="", output_dir="", config="{}",
            task_type=task_type, parent_task_id=parent_task_id,
            status=status, current_stage="success", progress=100,
            image_paths_json="[]", tenant_id=1, owner_id=1,
        )
    )


def _write_artifact(tmp_path, kb_id, task_id, text="# 正文\nJava 程序设计"):
    """造一份已落盘的解析产物，返回它的绝对路径。"""
    d = tmp_path / "parsed" / f"kb_{kb_id}" / task_id
    d.mkdir(parents=True, exist_ok=True)
    p = d / "content.md"
    p.write_text(text, encoding="utf-8")
    return str(p)


# ── 登记任务行 ────────────────────────────────────────────────────────────


class TestReindexPlan:
    def test_creates_reindex_rows_pointing_at_source(self, env):
        with env.session_factory() as db:
            _add_task(db, task_id="src1", filename="a.md")
            _add_task(db, task_id="src2", filename="b.pdf")
            db.commit()

            plan = its.reindex_knowledge_base(db, 7)

            assert plan.total == 2
            assert plan.skipped_media == 0
            assert len(plan.task_ids) == 2

            rows = list(
                db.scalars(
                    select(KnowledgeImportTask).where(
                        KnowledgeImportTask.task_type == TASK_TYPE_REINDEX
                    )
                )
            )
            assert len(rows) == 2
            # 每个重建任务都指向自己的原任务，且共享同一个新批次
            assert {r.parent_task_id for r in rows} == {"src1", "src2"}
            assert {r.batch_id for r in rows} == {plan.batch_id}
            # 重建任务不复用原 task_id（Milvus 按 task_id 删，复用会纠缠不清）
            assert {r.task_id for r in rows}.isdisjoint({"src1", "src2"})
            # 配置与权限标签从原任务复制
            assert all(r.config == "{}" and r.tenant_id == 1 for r in rows)

    def test_skips_media_and_counts_them(self, env):
        """音视频无法轻量重建（segments 不落库）→ 跳过并计数，供前端明示。"""
        with env.session_factory() as db:
            _add_task(db, task_id="doc1", filename="a.md")
            _add_task(db, task_id="aud1", filename="lecture.mp3")
            _add_task(db, task_id="vid1", filename="class.mp4")
            db.commit()

            plan = its.reindex_knowledge_base(db, 7)

            assert plan.total == 3          # 纳入统计的总数
            assert plan.skipped_media == 2  # 其中音视频 2 个被跳过
            assert len(plan.task_ids) == 1

    def test_ignores_failed_and_existing_reindex_rows(self, env):
        with env.session_factory() as db:
            _add_task(db, task_id="ok", filename="a.md")
            _add_task(db, task_id="bad", filename="b.md", status="failed")
            _add_task(db, task_id="prev", filename="c.md",
                      task_type=TASK_TYPE_REINDEX)
            db.commit()

            plan = its.reindex_knowledge_base(db, 7)

            assert plan.total == 1
            assert len(plan.task_ids) == 1

    def test_no_documents_raises(self, env):
        with env.session_factory() as db:
            with pytest.raises(its.ReindexError):
                its.reindex_knowledge_base(db, 7)


class TestRunningGuard:
    def test_detects_unfinished_reindex(self, env):
        with env.session_factory() as db:
            _add_task(db, task_id="ok", filename="a.md")
            db.commit()
            assert its.has_running_reindex(db, 7) is False

            its.reindex_knowledge_base(db, 7)  # 新登记的都是 pending
            assert its.has_running_reindex(db, 7) is True

    def test_finished_batch_is_not_running(self, env):
        with env.session_factory() as db:
            _add_task(db, task_id="r1", filename="a.md",
                      task_type=TASK_TYPE_REINDEX, status=IMPORT_STATUS_SUCCESS)
            db.commit()
            assert its.has_running_reindex(db, 7) is False


# ── 执行：先删后写 ────────────────────────────────────────────────────────


class TestReindexExecution:
    def test_delete_by_task_runs_before_write(self, env, monkeypatch):
        """顺序断言：先清旧向量，再写新的。

        反过来写的话，`delete_by_task` 会把刚写进去的新向量一起删掉，
        而数据「看起来」是成功的 —— 这是最容易写错、也最难发现的地方。
        """
        calls: list[tuple[str, str]] = []

        monkeypatch.setattr(
            its.milvus_client, "delete_by_task",
            lambda task_id, **kw: calls.append(("delete", task_id)),
        )

        def fake_index(**kwargs):
            calls.append(("write", kwargs["task_id"]))
            return SimpleNamespace(
                chunk_count=3,
                collection="test_collection",
                strategy="structure",
                rows=[],
                vector_ids=[],
            )

        monkeypatch.setattr(document_indexer, "index_markdown", fake_index)

        with env.session_factory() as db:
            _add_task(db, task_id="src1", filename="a.md")
            db.commit()
            _add_task(db, task_id="re1", filename="a.md",
                      task_type=TASK_TYPE_REINDEX, parent_task_id="src1")
            db.commit()

            task = its.get_by_task_id(db, "re1")
            source = its.get_by_task_id(db, "src1")
            source.markdown_path = _write_artifact(env.tmp_path, 7, "src1")
            db.commit()

            chunks = its._reindex_one_document(db, task, source, None)

            assert chunks == 3
            assert [c[0] for c in calls] == ["delete", "write"], (
                "必须先删后写；顺序反了会把新向量一起删掉"
            )
            # 删与写都用**原任务**的 task_id（向量是按它写的）
            assert calls[0][1] == "src1"
            assert calls[1][1] == "src1"

    def test_missing_artifact_fails_with_actionable_message(self, env, monkeypatch):
        monkeypatch.setattr(
            its.milvus_client, "delete_by_task", lambda *a, **kw: None
        )
        monkeypatch.setattr(
            document_indexer, "index_markdown",
            lambda **kw: pytest.fail("正文都读不到，不该走到写入"),
        )
        with env.session_factory() as db:
            _add_task(db, task_id="src1", filename="a.md")
            _add_task(db, task_id="re1", filename="a.md",
                      task_type=TASK_TYPE_REINDEX, parent_task_id="src1")
            db.commit()
            task = its.get_by_task_id(db, "re1")
            source = its.get_by_task_id(db, "src1")  # markdown_path 为空且无产物

            with pytest.raises(RuntimeError, match="重新上传"):
                its._reindex_one_document(db, task, source, None)


# ── 接口层：受理与拒绝 ────────────────────────────────────────────────────


@pytest.fixture
def api_env(tmp_path, monkeypatch):
    """TestClient + 内存库。

    端点只做「权限 -> 校验 -> 登记 -> 投递」，所以不需要真实 Milvus 与 Celery：
    就绪检查与投递都打桩，验的是端点自己的判断与返回体。
    """
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.api.deps import get_current_active_user, get_db, get_permission_context
    from app.api.v1.endpoints import knowledge as knowledge_router
    from app.models.ai_model import AiModel
    from app.models.user import User
    from app.services import permission_service

    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    SessionFactory = sessionmaker(bind=engine, expire_on_commit=False)
    import app.models.base  # noqa: F401
    Base.metadata.create_all(bind=engine)

    monkeypatch.setattr(settings, "MILVUS_URI", "http://milvus.test:19530")
    monkeypatch.setattr(settings, "PARSED_DIR", str(tmp_path / "parsed"))
    monkeypatch.setattr(
        knowledge_router.document_indexer, "is_configured", lambda *a, **kw: True
    )
    monkeypatch.setattr(
        knowledge_router.milvus_client, "is_configured", lambda *a, **kw: True
    )
    dispatched: list[str] = []
    monkeypatch.setattr(
        knowledge_router,
        "run_reindex_task",
        SimpleNamespace(delay=lambda tid: dispatched.append(tid)),
    )

    with SessionFactory() as db:
        db.add(User(id=1, username="alice", hashed_password="x", tenant_id=1))
        db.add(
            KnowledgeBase(
                id=7, name="库", description="d", tenant_id=1,
                visibility="PUBLIC_TENANT", owner_id=1,
            )
        )
        db.add(
            AiModel(
                name="测试向量模型", model_type="embedding", deploy_type="cloud",
                vendor="qwen", model_name="text-embedding-v3",
                api_base="https://example.com/v1", api_key="sk-test",
                dimension=1024, is_default=True, enabled=True, remark="",
            )
        )
        db.commit()

    def override_db():
        db = SessionFactory()
        try:
            yield db
        finally:
            db.close()

    def override_user():
        return SimpleNamespace(
            id=1, is_active=True, is_superuser=False, tenant_id=1, username="alice"
        )

    def override_ctx():
        with SessionFactory() as db:
            return permission_service.resolve_permission_context(db, db.get(User, 1))

    app = FastAPI()
    app.include_router(knowledge_router.router)
    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_current_active_user] = override_user
    app.dependency_overrides[get_permission_context] = override_ctx
    yield SimpleNamespace(
        client=TestClient(app), session_factory=SessionFactory, dispatched=dispatched
    )


class TestReindexEndpoint:
    def test_accepts_and_dispatches(self, api_env):
        with api_env.session_factory() as db:
            _add_task(db, task_id="s1", filename="a.md")
            _add_task(db, task_id="s2", filename="b.md")
            db.commit()

        resp = api_env.client.post("/knowledge/7/reindex")

        assert resp.status_code == 202, resp.text
        body = resp.json()
        assert body["total"] == 2
        assert body["dispatched"] == 2
        assert body["skipped_media"] == 0
        assert len(api_env.dispatched) == 2

    def test_skipped_media_is_reported_to_client(self, api_env):
        """音视频被跳过时数量必须回给前端 —— 它要据此明示「需重新上传」。"""
        with api_env.session_factory() as db:
            _add_task(db, task_id="s1", filename="a.md")
            _add_task(db, task_id="m1", filename="lecture.mp3")
            db.commit()

        body = api_env.client.post("/knowledge/7/reindex").json()

        assert body["total"] == 1
        assert body["skipped_media"] == 1

    def test_conflicts_when_a_batch_is_already_running(self, api_env):
        """两个批次并行会互相删写同一批 task_id 的向量 —— 必须挡住。"""
        with api_env.session_factory() as db:
            _add_task(db, task_id="s1", filename="a.md")
            db.commit()
        assert api_env.client.post("/knowledge/7/reindex").status_code == 202

        again = api_env.client.post("/knowledge/7/reindex")

        assert again.status_code == 409

    def test_rejects_when_no_documents(self, api_env):
        resp = api_env.client.post("/knowledge/7/reindex")

        assert resp.status_code == 400
        assert "还没有可重建" in resp.json()["detail"]
