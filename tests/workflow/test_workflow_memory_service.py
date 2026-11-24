"""enjiu-mind 长期记忆薄适配层：召回/沉淀/管理都转给 agent-engine。"""
from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from app.services import workflow_memory_service as memory_service


@pytest.fixture(autouse=True)
def _reset_memory_runtime_state():
    memory_service._RECALL_CACHE.clear()
    memory_service._recall_breaker.reset()
    yield
    memory_service._RECALL_CACHE.clear()
    memory_service._recall_breaker.reset()


def _memory_client(monkeypatch, handler):
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://engine.test"
    )
    monkeypatch.setattr(memory_service.settings, "MEMORY_ENGINE_URL", "http://engine.test")
    monkeypatch.setattr(memory_service.settings, "WORKFLOW_LONG_MEMORY_ENGINE_URL", "")
    monkeypatch.setattr(memory_service.settings, "AGENT_ENGINE_URL", "")
    monkeypatch.setattr(memory_service, "_get_client", lambda: client)
    return client


def test_enabled_requires_memory_engine_url(monkeypatch):
    monkeypatch.setattr(memory_service.settings, "MEMORY_ENGINE_URL", "")
    monkeypatch.setattr(memory_service.settings, "WORKFLOW_LONG_MEMORY_ENGINE_URL", "")
    monkeypatch.setattr(memory_service.settings, "AGENT_ENGINE_URL", "")
    assert memory_service.enabled() is False
    monkeypatch.setattr(memory_service.settings, "MEMORY_ENGINE_URL", "http://engine.test")
    assert memory_service.enabled() is True


def test_query_from_inputs_and_user_key():
    assert memory_service._user_key(1, 7) == "tenant:1:user:7"
    assert memory_service.query_from_inputs({"q": "你好", "n": 3}) == "你好"


def test_recall_uses_engine_context(monkeypatch):
    bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.read()))
        return httpx.Response(200, json={
            "context": "<memory-context>\n- [约束与要求] 不能写薪资要求\n</memory-context>",
            "items": [{"id": "m1", "content": "不能写薪资要求"}],
        })

    _memory_client(monkeypatch, handler)

    async def run():
        return await memory_service.recall(1, 7, "上次那个方案继续改", task_id="workflow:3")

    lines = asyncio.run(run())
    assert lines == ["<memory-context>\n- [约束与要求] 不能写薪资要求\n</memory-context>"]
    body = bodies[0]
    assert body["user_id"] == "tenant:1:user:7"
    assert body["task_id"] == "workflow:3"
    assert body["scopes"] == ["user", "task"]
    assert body["query"] == "上次那个方案继续改"


def test_recall_degrades_when_engine_down(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    _memory_client(monkeypatch, handler)

    async def run():
        return await memory_service.recall(1, 7, "问题", task_id="workflow:3")

    assert asyncio.run(run()) == []


def test_remember_turn_posts_capture(monkeypatch):
    bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.read()))
        return httpx.Response(200, json={
            "ok": True,
            "items": [{"action": "ADD", "status": "active", "content": "方案不能写薪资要求"}],
        })

    _memory_client(monkeypatch, handler)

    async def run():
        await memory_service.remember_turn(
            1, 7,
            user_text="方案里不能写薪资要求",
            assistant_text="好的",
            task_id="workflow:3", app_id=10, workflow_id=3, run_id=9, channel="public",
        )

    asyncio.run(run())
    body = bodies[0]
    assert body["user_id"] == "tenant:1:user:7"
    assert body["agent_id"] == "enjiu-mind"
    assert body["user_text"] == "方案里不能写薪资要求"
    assert body["assistant_text"] == "好的"
    assert body["task_id"] == "workflow:3"
    assert body["evidence"] == {
        "run_id": 9, "app_id": 10, "workflow_id": 3, "channel": "public",
    }
    assert body["idempotency_key"] == "run:9"


def test_remember_turn_treats_ok_false_as_failure(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": False, "failed": 1, "items": []})

    _memory_client(monkeypatch, handler)

    async def run():
        await memory_service.remember_turn(
            1, 7, user_text="问题", assistant_text="回答", task_id="workflow:3", run_id=9,
        )

    log_calls: list[tuple] = []
    monkeypatch.setattr(memory_service.log, "error", lambda *a, **kw: log_calls.append(a))
    asyncio.run(run())
    assert log_calls


def test_upsert_treats_ok_false_as_failure(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={
            "ok": False, "action": "FAILED", "error": "记忆后端写入失败",
            "slot_key": "user||pref|beverage",
        })

    _memory_client(monkeypatch, handler)

    async def run():
        return await memory_service._upsert("用户改喝拿铁了", "tenant:1:user:7", {})

    assert asyncio.run(run()) is False


def test_upsert_treats_503_as_failure(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"action": "FAILED", "ok": False})

    _memory_client(monkeypatch, handler)

    async def run():
        return await memory_service._upsert("用户改喝拿铁了", "tenant:1:user:7", {})

    assert asyncio.run(run()) is False


def test_recall_opens_breaker_after_repeated_failures(monkeypatch):
    monkeypatch.setattr(memory_service.settings, "WORKFLOW_LONG_MEMORY_BREAKER_FAILURES", 2)
    monkeypatch.setattr(memory_service.settings, "WORKFLOW_LONG_MEMORY_BREAKER_OPEN_S", 30)
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        raise httpx.ConnectError("engine down")

    _memory_client(monkeypatch, handler)

    async def run():
        await memory_service.recall(1, 7, "第一个问题", task_id="workflow:3")
        await memory_service.recall(1, 7, "第二个问题", task_id="workflow:3")
        before = len(calls)
        await memory_service.recall(1, 7, "第三个问题", task_id="workflow:3")
        return before, len(calls)

    before, after = asyncio.run(run())
    assert before > 0
    assert after == before


def test_list_memories_filters_task_and_sorts_recent(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        return httpx.Response(200, json={"memories": [
            {"id": "m4", "memory": "旧任务记忆", "created_at": "2026-10-25T09:00:00",
             "metadata": {"type": "task", "scope": "task", "task_id": "workflow:3"}},
            {"id": "m2", "memory": "别的任务", "created_at": "2026-10-27T11:00:00",
             "metadata": {"type": "task", "scope": "task", "task_id": "workflow:9"}},
            {"id": "m1", "memory": "最新任务记忆", "created_at": "2026-10-27T10:00:00",
             "metadata": {"type": "task", "scope": "task", "task_id": "workflow:3"}},
            {"id": "m3", "memory": "用户偏好", "created_at": "2026-10-26T09:00:00",
             "metadata": {"type": "preference", "scope": "user"}},
        ]})

    _memory_client(monkeypatch, handler)

    async def run():
        return await memory_service.list_memories(1, 7, task_id="workflow:3")

    rows = asyncio.run(run())
    assert [row["id"] for row in rows] == ["m1", "m3", "m4"]
    assert all("_recent" not in row for row in rows)


def test_delete_memory_requires_ownership(monkeypatch):
    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        if request.method == "GET":
            return httpx.Response(200, json={"memories": [
                {"id": "m3", "memory": "可以删", "created_at": "2026-10-27T10:00:00",
                 "metadata": {"type": "task", "scope": "task", "task_id": "workflow:3"}},
            ]})
        return httpx.Response(200, json={"deleted": "m3"})

    _memory_client(monkeypatch, handler)

    async def run():
        missing = await memory_service.delete_memory(1, 7, "m9", task_id="workflow:3")
        deleted = await memory_service.delete_memory(1, 7, "m3", task_id="workflow:3")
        return missing, deleted

    missing, deleted = asyncio.run(run())
    assert missing is False
    assert deleted is True
    assert calls == [
        ("GET", "/v1/memory/memories"),
        ("GET", "/v1/memory/memories"),
        ("DELETE", "/v1/memory/memories/m3"),
    ]


def test_list_memories_raises_service_error_when_engine_down(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    _memory_client(monkeypatch, handler)

    async def run():
        return await memory_service.list_memories(1, 7, task_id="workflow:3")

    with pytest.raises(memory_service.MemoryServiceError):
        asyncio.run(run())


def test_update_memory_slotted_goes_upsert_as_user_explicit(monkeypatch):
    calls: list[tuple[str, str]] = []
    bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        if request.method == "GET":
            return httpx.Response(200, json={"memories": [
                {"id": "m3", "memory": "薪资要求必须写", "created_at": "2026-10-27T10:00:00",
                 "metadata": {"type": "constraint", "scope": "task", "task_id": "workflow:3",
                              "confidence": 0.8, "entity": "人才培养方案",
                              "attribute": "薪资要求",
                              "slot_key": "task|workflow:3|constraint|人才培养方案|薪资要求"}},
            ]})
        bodies.append(json.loads(request.read()))
        return httpx.Response(200, json={"action": "SUPERSEDE", "ok": True})

    _memory_client(monkeypatch, handler)

    async def run():
        return await memory_service.update_memory(
            1, 7, "m3", content="方案里不能写薪资要求", task_id="workflow:3"
        )

    assert asyncio.run(run()) is True
    assert ("POST", "/v1/memory/upsert") in calls
    assert ("DELETE", "/v1/memory/memories/m3") not in calls
    body = bodies[0]
    assert body["content"] == "方案里不能写薪资要求"
    assert body["metadata"]["source"] == "user_explicit"
    assert body["metadata"]["confidence"] == 1.0
    assert body["metadata"]["entity"] == "人才培养方案"
    assert body["metadata"]["attribute"] == "薪资要求"
    assert body["idempotency_key"] == "manage:m3"


def test_update_memory_legacy_without_slot_deletes_and_readds(monkeypatch):
    calls: list[tuple[str, str]] = []
    bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        if request.method == "GET":
            return httpx.Response(200, json={"memories": [
                {"id": "m3", "memory": "薪资要求必须写", "created_at": "2026-10-27T10:00:00",
                 "metadata": {"type": "constraint", "scope": "task", "task_id": "workflow:3",
                              "confidence": 0.8, "entity": "人才培养方案"}},
            ]})
        if request.method == "DELETE":
            return httpx.Response(200, json={"deleted": "m3"})
        bodies.append(json.loads(request.read()))
        return httpx.Response(201, json={"results": []})

    _memory_client(monkeypatch, handler)

    async def run():
        return await memory_service.update_memory(
            1, 7, "m3", content="方案里不能写薪资要求", task_id="workflow:3"
        )

    assert asyncio.run(run()) is True
    assert ("DELETE", "/v1/memory/memories/m3") in calls
    assert ("POST", "/v1/memory/add") in calls
    assert bodies[0]["content"] == "方案里不能写薪资要求"


def test_resolve_conflict_posts_resolve(monkeypatch):
    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        if request.method == "GET":
            return httpx.Response(200, json={"memories": [
                {"id": "m3", "memory": "学制是4年", "created_at": "2026-10-27T10:00:00",
                 "metadata": {"type": "knowledge", "scope": "task", "task_id": "workflow:3",
                              "conflict": True}},
            ]})
        return httpx.Response(200, json={"memory_id": "m3", "conflict": False})

    _memory_client(monkeypatch, handler)

    async def run():
        return await memory_service.resolve_conflict(1, 7, "m3", task_id="workflow:3")

    assert asyncio.run(run()) is True
    assert calls == [
        ("GET", "/v1/memory/memories"),
        ("POST", "/v1/memory/memories/m3/resolve"),
    ]
