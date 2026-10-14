"""删除知识库时要**连带清理它的文档产物**（向量 / 解析文件 / 图谱）。

起因（只读审计）：`DELETE /knowledge/{kb_id}` 只做软删（`is_deleted=True`），
而向量只按 task 删（全仓没有 `delete_by_kb`）—— 于是库在界面上已经消失、点进去
也 404，但它的 chunk 仍带着原权限标签留在 Milvus 里，「智能问答」照样能把一个
**已删除知识库**的内容召回并当作引用答出来。

本文件钉住四件事：

1. 删库会把该库**非解析中**任务的产物清理投递到后台（一条任务一条 payload）；
2. **解析中**的任务跳过（worker 正在读文件，清掉可能让它失败、之后还会写回新向量），
   但请求本身照常成功；
3. 队列不可用时**不能让删除失败**（删除按钮不能卡住，也不能因为清理失败而失败）；
4. 非管理者删不了，也就不会投递任何清理。
"""
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.deps import get_current_active_user, get_db, get_permission_context
from app.api.v1.endpoints import knowledge as knowledge_router
from app.core.config import settings
from app.db.base_class import Base
from app.models.import_task import IMPORT_STATUS_PROCESSING, KnowledgeImportTask
from app.models.knowledge import KnowledgeBase
from app.models.user import User
from app.services import permission_service

OWNER = 1
OTHER = 2
KB_ID = 21
TASK_OK_1 = "t-ok-1"
TASK_OK_2 = "t-ok-2"
TASK_RUNNING = "t-running"


@pytest.fixture()
def env(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "UPLOAD_DIR", str(tmp_path))
    monkeypatch.setattr(settings, "PARSED_DIR", str(tmp_path / "parsed"))
    monkeypatch.setattr(settings, "STORAGE_TYPE", "local")

    engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    SessionFactory = sessionmaker(bind=engine, expire_on_commit=False)
    import app.models.base  # noqa: F401

    Base.metadata.create_all(bind=engine)

    with SessionFactory() as db:
        for uid in (OWNER, OTHER):
            db.add(User(id=uid, username=f"u{uid}", hashed_password="x", tenant_id=1))
        db.add(KnowledgeBase(id=KB_ID, name="待删库", description="d", tenant_id=1,
                             visibility="PUBLIC_TENANT", owner_id=OWNER))
        for task_id, status in ((TASK_OK_1, "success"), (TASK_OK_2, "failed"),
                                (TASK_RUNNING, IMPORT_STATUS_PROCESSING)):
            db.add(KnowledgeImportTask(
                task_id=task_id, batch_id="b1", kb_id=KB_ID,
                filename=f"{task_id}.pdf", config="{}", status=status,
                image_paths_json="[]", tenant_id=1, owner_id=OWNER,
                source_path=f"/tmp/{task_id}.pdf", output_dir=f"parsed/kb_{KB_ID}/{task_id}",
            ))
        db.commit()

    state = {"user_id": OWNER}

    def override_db():
        d = SessionFactory()
        try:
            yield d
        finally:
            d.close()

    def override_user():
        return SimpleNamespace(id=state["user_id"], is_active=True, is_superuser=False,
                               tenant_id=None, username="x")

    def override_ctx():
        with SessionFactory() as d:
            return permission_service.resolve_permission_context(
                d, d.get(User, state["user_id"]))

    app = FastAPI()
    app.include_router(knowledge_router.router)
    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_current_active_user] = override_user
    app.dependency_overrides[get_permission_context] = override_ctx

    return SimpleNamespace(client=TestClient(app), state=state,
                           session_factory=SessionFactory)


def _stub_cleanup(monkeypatch, *, raise_on_delay: bool = False):
    """把投递口换成记录器，返回记录下来的 payload 列表。"""
    seen: list[dict] = []

    def fake_delay(payload):
        if raise_on_delay:
            raise RuntimeError("broker 不可用")
        seen.append(payload)
        return SimpleNamespace(id="fake-task")

    monkeypatch.setattr(
        knowledge_router, "cleanup_deleted_task",
        SimpleNamespace(delay=fake_delay))
    return seen


def test_delete_dispatches_cleanup_for_each_task(env, monkeypatch):
    """删库把库里每个**非解析中**任务的产物清理都投递出去。"""
    seen = _stub_cleanup(monkeypatch)
    assert env.client.delete(f"/knowledge/{KB_ID}").status_code == 204

    queued = {p["task_id"] for p in seen}
    assert queued == {TASK_OK_1, TASK_OK_2}, "成功/失败的任务都要清，解析中的要跳过"
    assert TASK_RUNNING not in queued
    # payload 要带够清理所需的路径信息（行不删，靠这几项定位产物）
    by_id = {p["task_id"]: p for p in seen}
    assert by_id[TASK_OK_1]["source_path"] == f"/tmp/{TASK_OK_1}.pdf"
    assert by_id[TASK_OK_1]["output_dir"] == f"parsed/kb_{KB_ID}/{TASK_OK_1}"

    with env.session_factory() as db:
        assert db.get(KnowledgeBase, KB_ID).is_deleted is True
        # 任务行**保留**：库是软删，行留着才能反查"删了哪些东西"
        assert db.query(KnowledgeImportTask).count() == 3


def test_delete_succeeds_even_if_broker_is_down(env, monkeypatch):
    """队列不可用不能让删除失败（删除按钮不能卡住，也不能因清理失败而失败）。"""
    _stub_cleanup(monkeypatch, raise_on_delay=True)
    assert env.client.delete(f"/knowledge/{KB_ID}").status_code == 204
    with env.session_factory() as db:
        assert db.get(KnowledgeBase, KB_ID).is_deleted is True


def test_non_manager_cannot_delete_and_dispatches_nothing(env, monkeypatch):
    seen = _stub_cleanup(monkeypatch)
    env.state["user_id"] = OTHER
    assert env.client.delete(f"/knowledge/{KB_ID}").status_code == 403
    assert seen == []
    with env.session_factory() as db:
        assert db.get(KnowledgeBase, KB_ID).is_deleted is False
