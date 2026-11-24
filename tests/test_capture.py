"""浏览器采集：HTML 清洗、文件名与保存/去重口径。"""
from __future__ import annotations

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.models.capture import (
    CAPTURE_STATUS_DUPLICATE,
    KbCapture,
    UserCaptureSettings,
)
from app.models.import_task import KnowledgeImportTask
from app.models.knowledge import KnowledgeBase
from app.models.user import User
from app.services import capture_service
from app.services.permission_service import PermissionContext
from app.services.storage.local import LocalStorage


def test_html_to_markdown_keeps_blocks_and_strips_scripts():
    html = """
    <html><body>
      <nav>导航</nav>
      <article>
        <h1>标题</h1>
        <p>第一段 <a href="https://example.com/a">链接</a></p>
        <ul><li>要点一</li><li>要点二</li></ul>
        <script>alert(1)</script>
      </article>
    </body></html>
    """
    markdown = capture_service.html_to_markdown(html)
    assert "# 标题" in markdown
    assert "第一段" in markdown
    assert "https://example.com/a" in markdown
    assert "- 要点一" in markdown
    assert "导航" not in markdown
    assert "alert(1)" not in markdown


def test_safe_link_rejects_javascript_and_filename_is_sanitized():
    assert capture_service._safe_link("javascript:alert(1)") == ""
    assert capture_service._safe_link("https://example.com") == "https://example.com"
    assert "/" not in capture_service._safe_filename("a/b:c", ".md")
    assert capture_service._safe_filename("", ".md") == "网页收藏.md"


@pytest.fixture()
def capture_env(monkeypatch, tmp_path):
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    SessionFactory = sessionmaker(bind=engine, expire_on_commit=False)
    import app.models.base  # noqa: F401

    from app.db.base_class import Base

    Base.metadata.create_all(bind=engine)
    with SessionFactory() as db:
        db.add(User(id=1, username="capture", hashed_password="x", tenant_id=1))
        db.add(
            KnowledgeBase(
                id=1,
                name="采集测试库",
                description="",
                tenant_id=1,
                visibility="PUBLIC_TENANT",
                owner_id=1,
            )
        )
        db.commit()
    monkeypatch.setattr(capture_service, "get_storage", lambda: LocalStorage(tmp_path))
    monkeypatch.setattr(
        capture_service.permission_service, "can_write_kb", lambda *_a, **_k: True
    )
    monkeypatch.setattr(
        "app.tasks.import_tasks.run_import_task.delay", lambda *_a, **_k: None
    )
    return SessionFactory


def test_capture_is_idempotent_and_content_duplicate_is_skipped(capture_env):
    SessionFactory = capture_env
    ctx = PermissionContext(user_id=1, tenant_id=1, is_superuser=True)
    with SessionFactory() as db:
        first = capture_service.create_capture(
            db,
            ctx,
            user_id=1,
            client_capture_id="c1",
            capture_type="page",
            kb_id=1,
            folder_id=None,
            visibility="private",
            source_url="https://example.com/a",
            canonical_url=None,
            title="采集测试标题",
            content_html="<article><h1>标题</h1><p>正文内容</p></article>",
        )
        assert first["status"] == "queued"
        assert first["duplicate"] is False
        task = db.scalar(select(KnowledgeImportTask))
        assert task is not None and task.filename.endswith(".md")

        again = capture_service.create_capture(
            db,
            ctx,
            user_id=1,
            client_capture_id="c1",
            capture_type="page",
            kb_id=1,
            folder_id=None,
            visibility="private",
            source_url="https://example.com/a",
            canonical_url=None,
            title="采集测试标题",
            content_html="<article><h1>标题</h1><p>正文内容</p></article>",
        )
        assert again["capture_id"] == first["capture_id"]
        assert len(db.scalars(select(KbCapture)).all()) == 1

        duplicate = capture_service.create_capture(
            db,
            ctx,
            user_id=1,
            client_capture_id="c2",
            capture_type="page",
            kb_id=1,
            folder_id=None,
            visibility="private",
            source_url="https://example.com/b",
            canonical_url=None,
            title="另一篇",
            content_html="<article><h1>标题</h1><p>正文内容</p></article>",
        )
        assert duplicate["status"] == CAPTURE_STATUS_DUPLICATE
        assert duplicate["task_id"] == first["task_id"]
        assert db.scalar(select(UserCaptureSettings)) is None


def test_settings_default_target_is_persisted(capture_env):
    SessionFactory = capture_env
    ctx = PermissionContext(user_id=1, tenant_id=1, is_superuser=True)
    with SessionFactory() as db:
        result = capture_service.save_settings(
            db,
            ctx,
            default_kb_id=1,
            default_folder_id=None,
            default_visibility="kb",
        )
        assert result["kb_id"] == 1
        assert result["visibility"] == "kb"
        row = db.scalar(select(UserCaptureSettings))
        assert row is not None and row.default_kb_id == 1
