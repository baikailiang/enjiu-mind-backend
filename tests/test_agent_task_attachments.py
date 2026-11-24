"""任务附件持久化：MinIO(测试用本地存储)、任务绑定、历史详情与多轮复用。"""
from __future__ import annotations

import json
from types import SimpleNamespace

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.deps import get_current_active_user, get_db, get_permission_context
from app.api.v1.endpoints import agent_tasks
from app.core.config import settings
from app.db.base_class import Base
from app.models.agent_task import AgentTask
from app.services import agent_engine_registry, agent_task_service
from app.services.agent_engine_registry import AgentEngineTarget
from app.services.storage.local import LocalStorage


TARGET = AgentEngineTarget(
    instance_id=None,
    base_url="http://engine.test",
    token="t",
    agent_id="task-agent",
)


def _session_factory():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    import app.models.base as _models_base  # noqa: F401 - 注册全部表

    Base.metadata.create_all(bind=engine)
    return sessionmaker(
        bind=engine,
        autocommit=False,
        autoflush=False,
        expire_on_commit=False,
    )


def _client(monkeypatch, tmp_path):
    Session = _session_factory()
    user = SimpleNamespace(id=7, username="alice", is_active=True)
    ctx = SimpleNamespace(tenant_id=1, user_id=7)
    storage = LocalStorage(tmp_path / "objects")

    def override_db():
        db = Session()
        try:
            yield db
        finally:
            db.close()

    app = FastAPI()
    app.include_router(agent_tasks.router)
    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_current_active_user] = lambda: user
    app.dependency_overrides[get_permission_context] = lambda: ctx

    payloads: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payloads.append(json.loads(request.content))
        session = payloads[-1].get("session_id") or f"sid-{len(payloads)}"
        return httpx.Response(
            202,
            json={"run_id": f"run-{len(payloads)}", "session_id": session},
        )

    transport = httpx.MockTransport(handler)

    async def ready(_target):
        return True

    monkeypatch.setattr(settings, "AGENT_TASK_ENABLED", True)
    monkeypatch.setattr(settings, "AGENT_TEAM_AUTO_ENABLED", False)
    monkeypatch.setattr(settings, "AGENT_TEAM_ENGINE_URL", "")
    monkeypatch.setattr(
        agent_engine_registry, "resolve_task_target", lambda db, tenant_id: TARGET
    )
    monkeypatch.setattr(
        agent_tasks,
        "make_client",
        lambda target, timeout=30.0: httpx.AsyncClient(
            base_url=target.base_url, transport=transport, timeout=timeout
        ),
    )
    monkeypatch.setattr(agent_tasks, "engine_ready", ready)
    monkeypatch.setattr(agent_task_service, "start_watcher", lambda *a, **k: None)
    monkeypatch.setattr(agent_tasks, "SessionLocal", Session)
    monkeypatch.setattr(agent_task_service, "get_storage", lambda: storage)
    monkeypatch.setattr(agent_tasks, "get_storage", lambda: storage)
    return TestClient(app), Session, storage, payloads


def test_upload_attachment_persists_and_history_returns_it(monkeypatch, tmp_path):
    client, Session, storage, payloads = _client(monkeypatch, tmp_path)

    uploaded = client.post(
        "/agent-tasks/attachments",
        files={"file": ("合同.txt", b"hello attachment", "text/plain")},
    )
    assert uploaded.status_code == 201, uploaded.text
    attachment = uploaded.json()
    assert attachment["id"] > 0
    assert attachment["kind"] == "txt"
    assert attachment["size"] == 16
    assert attachment["download_url"].endswith("/download")

    with Session() as db:
        row = agent_task_service.get_attachment(
            db, attachment["id"], tenant_id=1, user_id=7
        )
        assert row is not None
        assert storage.exists(row.storage_key)
        assert row.storage_key.startswith("tenants/1/agent_task_attachments/7/")

    created = client.post(
        "/agent-tasks",
        json={"input": "读取附件", "attachment_ids": [attachment["id"]]},
    )
    assert created.status_code == 201, created.text
    task = created.json()
    assert [item["id"] for item in task["attachments"]] == [attachment["id"]]
    payload = payloads[-1]
    engine_attachment = payload["context"]["_attachments"][0]
    assert engine_attachment["name"] == "合同.txt"
    assert engine_attachment["attachment_id"] == attachment["id"]

    detail = client.get(f"/agent-tasks/{task['id']}").json()
    assert [item["name"] for item in detail["attachments"]] == ["合同.txt"]

    downloaded = client.get(f"/agent-tasks/attachments/{attachment['id']}/download")
    assert downloaded.status_code == 200
    assert downloaded.content == b"hello attachment"

    preview = client.get(f"/agent-tasks/attachments/{attachment['id']}/content")
    assert preview.status_code == 200
    assert preview.text == "hello attachment"


def test_attachment_can_be_reused_in_continue(monkeypatch, tmp_path):
    client, Session, _, payloads = _client(monkeypatch, tmp_path)
    attachment = client.post(
        "/agent-tasks/attachments",
        files={"file": ("资料.md", b"# title", "text/markdown")},
    ).json()
    parent = client.post(
        "/agent-tasks",
        json={"input": "第一轮", "attachment_ids": [attachment["id"]]},
    ).json()

    with Session() as db:
        row = db.get(AgentTask, parent["id"])
        row.status = "completed"
        db.commit()

    child = client.post(
        f"/agent-tasks/{parent['id']}/continue",
        json={"input": "第二轮继续", "attachment_ids": [attachment["id"]]},
    )
    assert child.status_code == 201, child.text
    body = child.json()
    assert body["thread_id"] == parent["thread_id"]
    assert [item["id"] for item in body["attachments"]] == [attachment["id"]]
    assert payloads[-1]["context"]["_attachments"][0]["name"] == "资料.md"

    thread = client.get(
        f"/agent-tasks/threads/{parent['thread_id']}/attachments"
    ).json()
    assert [item["id"] for item in thread["items"]] == [attachment["id"]]


def test_attachment_is_not_collected_as_artifact():
    from app.services.agent_task_service import collect_artifacts  # noqa: F401

    # 产物收集函数按 source_path 排除 attachments/，这里做常量级守护，
    # 避免后续维护误删该分支。
    import inspect

    source = inspect.getsource(collect_artifacts)
    assert 'source_path.startswith("attachments/")' in source
