"""任务工具网关：网页搜索/读取与 MCP 列表/调用。"""
from __future__ import annotations

import asyncio
import base64
import json
from types import SimpleNamespace

import httpx
import pytest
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
from app.models.mcp import McpServer, RegisteredTool
from app.models.user import User
from app.services import mcp_client, permission_service, web_search_service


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


def _headers(context: str | None = None) -> dict[str, str]:
    headers = {"X-Agent-Tool-Token": "task-tool", "X-Agent-Run-Id": "run-web"}
    if context is not None:
        headers["X-Agent-Run-Context"] = context
    return headers


def _gateway_client(monkeypatch):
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
                title="网页测试",
                input_text="网页测试",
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
    monkeypatch.setattr(
        permission_service,
        "resolve_permission_context",
        lambda db, user: SimpleNamespace(tenant_id=1, user_id=7),
    )
    return TestClient(app), Session


def test_web_search_requires_provider(monkeypatch):
    monkeypatch.setattr(settings, "AGENT_WEB_SEARCH_PROVIDER", "")
    result = asyncio.run(web_search_service.search_web("报销"))
    assert result["hits"] == []
    assert "未配置" in result["error"]


def test_web_search_tavily_normalizes(monkeypatch):
    monkeypatch.setattr(settings, "AGENT_WEB_SEARCH_PROVIDER", "tavily")
    monkeypatch.setattr(settings, "AGENT_WEB_SEARCH_API_KEY", "test-key")
    monkeypatch.setattr(settings, "AGENT_WEB_SEARCH_CACHE_TTL_SECONDS", 0)

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/search")
        payload = json.loads(request.content)
        assert payload["query"] == "教育政策"
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "title": "政策原文",
                        "url": "https://example.com/policy",
                        "content": "政策摘要",
                        "score": 0.9,
                    }
                ]
            },
        )

    monkeypatch.setattr(
        web_search_service, "_TRANSPORT", httpx.MockTransport(handler)
    )
    result = asyncio.run(web_search_service.search_web("教育政策", top_k=3))
    assert result["count"] == 1
    assert result["hits"][0]["url"] == "https://example.com/policy"
    assert result["provider"] == "tavily"


def test_web_fetch_blocks_private_hosts(monkeypatch):
    monkeypatch.setattr(settings, "AGENT_WEB_FETCH_ALLOW_PRIVATE_HOSTS", False)
    with pytest.raises(web_search_service.WebFetchError):
        asyncio.run(web_search_service.fetch_web_page("http://127.0.0.1/admin"))


def test_web_fetch_extracts_text_and_follows_redirect(monkeypatch):
    monkeypatch.setattr(web_search_service, "_check_host", lambda host: None)
    calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        if calls["count"] == 1:
            return httpx.Response(302, headers={"location": "/final"})
        return httpx.Response(
            200,
            headers={"content-type": "text/html; charset=utf-8"},
            content=(
                "<html><head><title>示例标题</title>"
                "<style>.x{}</style></head><body>"
                "<h1>正文</h1><p>第一段</p><script>alert(1)</script>"
                "<p>第二段</p></body></html>"
            ).encode("utf-8"),
        )

    monkeypatch.setattr(
        web_search_service, "_TRANSPORT", httpx.MockTransport(handler)
    )
    result = asyncio.run(
        web_search_service.fetch_web_page("https://example.com/start")
    )
    assert result["status"] == 200
    assert result["title"] == "示例标题"
    assert "第一段" in result["text"]
    assert "第二段" in result["text"]
    assert "alert(1)" not in result["text"]
    assert result["url"].endswith("/final")


def test_gateway_web_search_endpoint(monkeypatch):
    client, _ = _gateway_client(monkeypatch)

    async def fake_search(query: str, *, top_k: int = 5):
        return {"hits": [{"title": query, "url": "https://example.com"}], "count": 1}

    monkeypatch.setattr(web_search_service, "search_web", fake_search)
    response = client.post(
        "/agent-task-tools/web-search",
        json={"query": "教育政策", "top_k": 3},
        headers=_headers(_context()),
    )
    assert response.status_code == 200
    assert response.json()["count"] == 1


def test_gateway_mcp_list_and_call(monkeypatch):
    client, Session = _gateway_client(monkeypatch)
    with Session() as db:
        server = McpServer(
            tenant_id=1,
            name="demo-server",
            transport="streamable_http",
            is_enabled=True,
        )
        db.add(server)
        db.flush()
        db.add(
            RegisteredTool(
                tenant_id=1,
                mcp_server_id=server.id,
                name="demo-server__echo",
                original_name="echo",
                description="回显",
                input_schema='{"type":"object"}',
                is_active=True,
            )
        )
        db.commit()

    listed = client.post(
        "/agent-task-tools/mcp-list", json={}, headers=_headers(_context())
    )
    assert listed.status_code == 200
    models = listed.json()
    assert models["count"] == 1
    assert models["tools"][0]["name"] == "demo-server__echo"

    async def fake_call(server, tool_name, arguments, *, timeout=60.0):
        assert tool_name == "echo"
        assert arguments == {"text": "hi"}
        return {"content": [{"type": "text", "text": "hi"}]}

    monkeypatch.setattr(mcp_client, "call_tool", fake_call)
    called = client.post(
        "/agent-task-tools/mcp-call",
        json={"tool": "demo-server__echo", "arguments": {"text": "hi"}},
        headers=_headers(_context()),
    )
    assert called.status_code == 200
    assert called.json()["ok"] is True
    assert called.json()["result"]["content"][0]["text"] == "hi"

    with Session() as db:
        row = db.query(McpServer).filter(McpServer.name == "demo-server").one()
        row.is_enabled = False
        db.commit()
    disabled = client.post(
        "/agent-task-tools/mcp-call",
        json={"tool": "demo-server__echo", "arguments": {}},
        headers=_headers(_context()),
    )
    assert disabled.status_code == 404
