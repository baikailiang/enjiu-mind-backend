"""任务智能体工具网关：令牌、运行上下文归属与权限过滤检索。"""
from __future__ import annotations

import base64
import json
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.deps import get_db
from app.api.v1.endpoints import agent_task_tools
from app.core.config import settings
from app.db.base_class import Base
from app.models.agent_task import AgentTask
from app.models.user import User
from app.services import (
    document_map_service,
    import_task_service,
    knowledge_service,
    permission_service,
    rag_chat_service,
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


def _context(**overrides) -> str:
    data = {"user_id": 7, "tenant_id": 1, "task_id": 11}
    data.update(overrides)
    raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
    return base64.b64encode(raw).decode("ascii")


def _setup(monkeypatch):
    Session = _session_factory()
    with Session() as db:
        db.add(
            User(
                id=7,
                username="alice",
                hashed_password="x",
                is_active=True,
                tenant_id=1,
            )
        )
        db.add(
            AgentTask(
                id=11,
                tenant_id=1,
                user_id=7,
                title="检索测试",
                input_text="检索测试",
                status="running",
                engine_agent_id="task-agent",
            )
        )
        db.commit()

    def override_db():
        db = Session()
        try:
            yield db
        finally:
            db.close()

    app = FastAPI()
    app.include_router(agent_task_tools.router)
    app.dependency_overrides[get_db] = override_db

    monkeypatch.setattr(settings, "AGENT_TASK_TOOL_TOKEN", "task-tool")
    ctx = SimpleNamespace(
        tenant_id=1,
        user_id=7,
        org_scopes=[],
        is_superuser=False,
        can_read_row=lambda **kwargs: True,
        milvus_prefilter=lambda: "tenant_id == 1",
    )
    monkeypatch.setattr(
        permission_service, "resolve_permission_context", lambda db, user: ctx
    )
    return TestClient(app), ctx


def _headers(context: str | None = None, token: str = "task-tool") -> dict[str, str]:
    headers = {"X-Agent-Tool-Token": token, "X-Agent-Run-Id": "run-1"}
    if context is not None:
        headers["X-Agent-Run-Context"] = context
    return headers


def test_kb_search_requires_token_and_context(monkeypatch):
    client, _ = _setup(monkeypatch)

    missing = client.post("/agent-task-tools/kb-search", json={"query": "报销"})
    assert missing.status_code == 401

    no_context = client.post(
        "/agent-task-tools/kb-search",
        json={"query": "报销"},
        headers=_headers(),
    )
    assert no_context.status_code == 400

    bad_token = client.post(
        "/agent-task-tools/kb-search",
        json={"query": "报销"},
        headers=_headers(_context(), token="wrong"),
    )
    assert bad_token.status_code == 401


def test_kb_search_rejects_foreign_task_or_tenant(monkeypatch):
    client, _ = _setup(monkeypatch)

    foreign_task = client.post(
        "/agent-task-tools/kb-search",
        json={"query": "报销"},
        headers=_headers(_context(task_id=999)),
    )
    assert foreign_task.status_code == 404

    foreign_tenant = client.post(
        "/agent-task-tools/kb-search",
        json={"query": "报销"},
        headers=_headers(_context(tenant_id=2)),
    )
    assert foreign_tenant.status_code == 403


def test_kb_search_uses_permission_filtered_retrieval(monkeypatch):
    client, _ = _setup(monkeypatch)
    monkeypatch.setattr(
        permission_service, "visible_kb_ids", lambda db, ctx: [2, 3]
    )
    captured: dict[str, object] = {}

    def fake_retrieve(query, **kwargs):
        captured.update({"query": query, **kwargs})
        return [
            {
                "id": "doc-1:0",
                "task_id": "doc-1",
                "filename": "报销制度.md",
                "media_type": "document",
                "chunk_index": 0,
                "section": "差旅报销",
                "text": "市内交通凭票报销，上限 200 元。",
                "score": 0.88,
                "kb_id": 2,
            }
        ]

    monkeypatch.setattr(
        rag_chat_service,
        "resolve_kb_embedding",
        lambda db, kb_id, tenant_id=None: "embedding",
    )
    monkeypatch.setattr(rag_chat_service, "retrieve_hits", fake_retrieve)

    response = client.post(
        "/agent-task-tools/kb-search",
        json={"query": "市内交通报销上限", "top_k": 3},
        headers=_headers(_context()),
    )
    assert response.status_code == 200
    body = response.json()
    assert body["count"] == 1
    assert body["hits"][0]["doc_name"] == "报销制度.md"
    assert body["hits"][0]["kb_id"] == 2
    assert "200 元" in body["hits"][0]["text"]
    assert captured["kb_id"] is None
    assert captured["top_k"] == 3
    assert captured["permission"] == "tenant_id == 1"


def test_kb_doc_outline_and_brief_read(monkeypatch):
    client, _ = _setup(monkeypatch)
    doc = SimpleNamespace(
        task_id="doc-1",
        kb_id=2,
        filename="报销制度.md",
        tenant_id=1,
        visibility=None,
        scope_id=None,
        owner_id=7,
        summary="差旅报销制度摘要",
    )
    kb = SimpleNamespace(
        id=2,
        name="制度库",
        tenant_id=1,
        visibility="public_tenant",
        scope_id=None,
        owner_id=7,
    )
    map_row = SimpleNamespace(
        status="ready",
        brief="报销制度简报",
        sections_json=json.dumps(
            [{"id": "s1", "title": "差旅报销", "level": 1, "summary": "交通和住宿"}],
            ensure_ascii=False,
        ),
        tables_json=json.dumps(
            [{"id": "t1", "caption": "报销标准", "row_count": 3, "column_count": 2}],
            ensure_ascii=False,
        ),
    )
    monkeypatch.setattr(
        import_task_service,
        "get_by_task_id",
        lambda db, task_id: doc if task_id == "doc-1" else None,
    )
    monkeypatch.setattr(knowledge_service, "get_by_id", lambda db, kb_id: kb)
    monkeypatch.setattr(document_map_service, "get_map", lambda db, task_id: map_row)

    outline = client.post(
        "/agent-task-tools/kb-doc-outline",
        json={"doc_id": "doc-1"},
        headers=_headers(_context()),
    )
    assert outline.status_code == 200
    body = outline.json()
    assert body["doc_name"] == "报销制度.md"
    assert body["sections"][0]["id"] == "s1"
    assert body["tables"][0]["id"] == "t1"
    assert body["map_status"] == "ready"

    brief = client.post(
        "/agent-task-tools/kb-doc-read",
        json={"doc_id": "doc-1", "target": "brief"},
        headers=_headers(_context()),
    )
    assert brief.status_code == 200
    assert brief.json()["brief"] == "报销制度简报"


def test_kb_doc_read_searches_only_current_document(monkeypatch):
    client, _ = _setup(monkeypatch)
    doc = SimpleNamespace(
        task_id="doc-1",
        kb_id=2,
        filename="报销制度.md",
        tenant_id=1,
        visibility=None,
        scope_id=None,
        owner_id=7,
        summary="",
    )
    kb = SimpleNamespace(
        id=2,
        name="制度库",
        tenant_id=1,
        visibility="public_tenant",
        scope_id=None,
        owner_id=7,
    )
    captured: dict[str, object] = {}

    def fake_retrieve(query, **kwargs):
        captured.update({"query": query, **kwargs})
        return [
            {
                "id": "doc-1:0",
                "task_id": "doc-1",
                "filename": "报销制度.md",
                "media_type": "document",
                "chunk_index": 0,
                "section": "差旅报销",
                "text": "市内交通上限 200 元。",
                "score": 0.9,
                "kb_id": 2,
            }
        ]

    monkeypatch.setattr(
        import_task_service, "get_by_task_id", lambda db, task_id: doc
    )
    monkeypatch.setattr(knowledge_service, "get_by_id", lambda db, kb_id: kb)
    monkeypatch.setattr(document_map_service, "get_map", lambda db, task_id: None)
    monkeypatch.setattr(
        rag_chat_service,
        "resolve_kb_embedding",
        lambda db, kb_id, tenant_id=None: "embedding",
    )
    monkeypatch.setattr(rag_chat_service, "retrieve_hits", fake_retrieve)

    response = client.post(
        "/agent-task-tools/kb-doc-read",
        json={"doc_id": "doc-1", "target": "search", "query": "交通上限"},
        headers=_headers(_context()),
    )
    assert response.status_code == 200
    body = response.json()
    assert body["count"] == 1
    assert "200 元" in body["hits"][0]["text"]
    assert captured["task_ids"] == ["doc-1"]
    assert captured["kb_id"] == 2


def test_kb_search_rejects_invisible_kb_and_handles_empty_scope(monkeypatch):
    client, _ = _setup(monkeypatch)
    monkeypatch.setattr(
        permission_service, "visible_kb_ids", lambda db, ctx: [2]
    )
    monkeypatch.setattr(
        knowledge_service,
        "get_by_id",
        lambda db, kb_id: SimpleNamespace(id=kb_id, name=f"库{kb_id}"),
    )
    monkeypatch.setattr(
        rag_chat_service,
        "resolve_kb_embedding",
        lambda db, kb_id, tenant_id=None: "embedding",
    )
    monkeypatch.setattr(
        rag_chat_service,
        "retrieve_hits",
        lambda query, **kwargs: [],
    )

    invisible = client.post(
        "/agent-task-tools/kb-search",
        json={"query": "报销", "kb_id": 1},
        headers=_headers(_context()),
    )
    assert invisible.status_code == 404

    scoped = client.post(
        "/agent-task-tools/kb-search",
        json={"query": "报销", "kb_id": 2},
        headers=_headers(_context()),
    )
    assert scoped.status_code == 200
    assert scoped.json()["kb_name"] == "库2"
    assert scoped.json()["count"] == 0

    monkeypatch.setattr(permission_service, "visible_kb_ids", lambda db, ctx: [])
    empty = client.post(
        "/agent-task-tools/kb-search",
        json={"query": "报销"},
        headers=_headers(_context()),
    )
    assert empty.status_code == 200
    assert empty.json()["hits"] == []
    assert empty.json()["message"]
