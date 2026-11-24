"""平台记忆直连独立记忆服务：不再依赖任务引擎。"""

from __future__ import annotations

import asyncio

import httpx
import pytest

from app.core.config import settings
from app.services import platform_memory_service as service


def _only_memory_engine(monkeypatch, url: str = "http://memory.test", token: str = "mem-token"):
    monkeypatch.setattr(settings, "MEMORY_ENGINE_URL", url)
    monkeypatch.setattr(settings, "MEMORY_ENGINE_TOKEN", token)
    monkeypatch.setattr(settings, "WORKFLOW_LONG_MEMORY_ENGINE_URL", "http://old-task:9000")
    monkeypatch.setattr(settings, "WORKFLOW_LONG_MEMORY_ENGINE_TOKEN", "old-token")
    monkeypatch.setattr(settings, "MEMORY_ENGINE_NAMESPACE", "enjiu-mind")


def test_engine_target_prefers_dedicated_memory_service(monkeypatch):
    _only_memory_engine(monkeypatch)
    target = service.engine_target()
    assert target is not None
    assert target.base_url == "http://memory.test"
    assert target.token == "mem-token"


def test_engine_target_requires_configuration(monkeypatch):
    _only_memory_engine(monkeypatch, url="")
    monkeypatch.setattr(settings, "WORKFLOW_LONG_MEMORY_ENGINE_URL", "")
    with pytest.raises(service.MemoryServiceError):
        service.engine_target()


def test_list_memories_queries_memory_engine(monkeypatch):
    _only_memory_engine(monkeypatch)
    calls: list[tuple[str, dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.url.path, dict(request.url.params)))
        return httpx.Response(200, json={"memories": [{
            "id": "m1",
            "memory": "用户负责智能制造专业建设",
            "created_at": 1,
            "metadata": {"source_type": "task_agent", "scope": "task",
                         "type": "other", "status": "active"},
        }]})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler),
                               base_url="http://memory.test",
                               headers={"X-Engine-Token": "mem-token"})
    monkeypatch.setattr(service, "make_client",
                        lambda target, timeout=10.0: client)

    target = service.engine_target()
    rows = asyncio.run(service.list_memories(target, 1, 7))

    assert rows and rows[0]["id"] == "m1"
    path, params = calls[0]
    assert path == "/v1/memory/memories"
    assert params["user_id"] == "tenant:1:user:7"
    assert params["agent_id"] == "enjiu-mind"
