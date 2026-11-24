"""通用智能体任务：服务层幂等/归属，以及引擎事件落库。"""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.deps import (
    get_current_active_user,
    get_db,
    get_permission_context,
)
from app.api.v1.endpoints import agent_tasks
from app.core.config import settings
from app.db.base_class import Base
from app.models.agent_task import (
    TASK_STATUS_COMPLETED,
    TASK_STATUS_FAILED,
    TASK_STATUS_QUEUED,
    TASK_STATUS_RUNNING,
    TASK_STATUS_STOPPED,
    AgentTask,
    AgentTaskEvent,
)
from app.services import agent_engine_registry, agent_task_service, team_router_service
from app.services.agent_engine_registry import AgentEngineTarget
from app.services.ai_model_service import agent_model_override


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


TARGET = AgentEngineTarget(
    instance_id=None,
    base_url="http://engine.test",
    token="t",
    agent_id="task-agent",
)


def test_create_task_is_idempotent_and_owned():
    Session = _session_factory()
    with Session() as db:
        task, created = agent_task_service.create_task(
            db,
            tenant_id=1,
            user_id=7,
            input_text="  帮我生成一份周报  ",
            client_request_id="client-1",
            target=TARGET,
        )
        assert created is True
        assert task.title == "帮我生成一份周报"
        assert task.status == TASK_STATUS_QUEUED
        assert task.engine_agent_id == "task-agent"

        same, created_again = agent_task_service.create_task(
            db,
            tenant_id=1,
            user_id=7,
            input_text="另一份内容",
            client_request_id="client-1",
            target=TARGET,
        )
        assert created_again is False
        assert same.id == task.id
        assert same.input_text == "帮我生成一份周报"

        assert (
            agent_task_service.get_owned(
                db, task.id, tenant_id=1, user_id=7
            )
            is not None
        )
        assert (
            agent_task_service.get_owned(
                db, task.id, tenant_id=1, user_id=8
            )
            is None
        )


def test_append_event_dedupes_and_lists_in_order():
    Session = _session_factory()
    with Session() as db:
        agent_task_service.append_event(
            db,
            task_id=1,
            tenant_id=1,
            run_id="run-1",
            engine_seq=3,
            event_type="plan",
            payload={"steps": []},
        )
        # 同一引擎事件重复消费不能写第二行
        agent_task_service.append_event(
            db,
            task_id=1,
            tenant_id=1,
            run_id="run-1",
            engine_seq=3,
            event_type="plan",
            payload={"steps": []},
        )
        agent_task_service.append_event(
            db,
            task_id=1,
            tenant_id=1,
            run_id="run-1",
            engine_seq=4,
            event_type="done",
            payload={"status": "completed"},
        )
        events = agent_task_service.list_events(db, 1)
        assert [event.type for event in events] == ["plan", "done"]
        after = agent_task_service.list_events(db, 1, after_id=events[0].id)
        assert [event.type for event in after] == ["done"]


def test_title_is_normalized_and_capped():
    assert agent_task_service.normalize_title("a\n\n b\tc") == "a b c"
    assert len(agent_task_service.normalize_title("字" * 300)) == 160


def _sse_body(events: list[tuple[int, str, dict]]) -> bytes:
    blocks = []
    for seq, event, data in events:
        payload = {"seq": seq, "type": event, "data": data}
        blocks.append(
            f"id: {seq}\nevent: {event}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
        )
    return "".join(blocks).encode("utf-8")


def test_watcher_persists_plan_tools_and_result(monkeypatch):
    Session = _session_factory()
    monkeypatch.setattr(agent_task_service, "SessionLocal", Session)

    with Session() as db:
        task, _ = agent_task_service.create_task(
            db,
            tenant_id=1,
            user_id=7,
            input_text="整理周报",
            client_request_id=None,
            target=TARGET,
        )
        task_id = task.id

    events = [
        (1, "run.started", {"session_id": "sid-1"}),
        (
            2,
            "plan.updated",
            {
                "steps": [
                    {"id": "s1", "title": "收集信息", "status": "done"},
                    {"id": "s2", "title": "生成周报", "status": "running"},
                ]
            },
        ),
        (3, "tool.call", {"call_id": "c1", "name": "shell", "args": {"cmd": "ls"}}),
        (4, "tool.result", {"call_id": "c1", "result_preview": '{"ok": true}', "duration_ms": 12}),
        (5, "tool.call", {"call_id": "c2", "name": "pwsh", "args": {"cmd": "dir"}}),
        (
            6,
            "tool.result",
            {
                "call_id": "c2",
                "is_error": True,
                "result_preview": "Error: grantWrite(D:\\python_workspace\\agent-engine\\data\\tenant-1\\task-ws\\runs\\sid-1\\a.doc)",
                "duration_ms": 3,
            },
        ),
        (
            7,
            "message.delta",
            {"text": "失败路径 D:\\python_workspace\\agent-engine\\data\\tenant-1\\task-ws\\runs\\sid-1\\a.doc"},
        ),
        (8, "usage.updated", {"prompt_tokens": 10, "completion_tokens": 20}),
        (
            9,
            "memory.recalled",
            {"count": 1, "memories": [{"id": "m1", "memory": "偏好简洁周报"}]},
        ),
        (
            10,
            "run.completed",
            {
                "output": "周报已生成，文件在工作区。产物：`D:\\python_workspace\\agent-engine\\data\\tenant-1\\task-ws\\runs\\sid-1\\a.doc`，临时目录 C:\\Users\\w\\AppData\\Local\\Temp"
            },
        ),
    ]
    body = _sse_body(events)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/events"):
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=body,
            )
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)

    def fake_make_client(target, *, timeout=30.0):
        return httpx.AsyncClient(
            base_url=target.base_url, transport=transport, timeout=timeout
        )

    monkeypatch.setattr(agent_task_service, "make_client", fake_make_client)
    asyncio.run(agent_task_service._watch_run(task_id, TARGET, "run-1"))

    with Session() as db:
        row = db.get(AgentTask, task_id)
        assert row is not None
        assert row.status == TASK_STATUS_COMPLETED
        assert "工作区/a.doc" in row.result_text
        assert "临时目录" in row.result_text
        assert "python_workspace" not in row.result_text
        assert row.engine_run_id == "run-1"
        assert row.engine_session_id == "sid-1"
        plan = json.loads(row.plan_json)
        assert plan[0]["title"] == "收集信息"
        tools = json.loads(row.tools_json)
        assert tools[0]["name"] == "shell"
        assert tools[0]["status"] == "ok"
        assert tools[1]["name"] == "pwsh"
        assert tools[1]["status"] == "error"
        assert "工作区权限初始化失败" in tools[1]["summary"]
        assert "python_workspace" not in tools[1]["summary"]
        usage = json.loads(row.usage_json)
        assert usage["completion_tokens"] == 20
        events = list(
            db.scalars(
                select(AgentTaskEvent)
                .where(AgentTaskEvent.task_id == task_id)
                .order_by(AgentTaskEvent.id.asc())
            ).all()
        )
        types = [event.type for event in events]
        assert "status" in types
        assert "plan" in types
        assert "tool.start" in types
        assert "tool.end" in types
        assert "message.delta" in types
        assert "memory" in types
        assert types[-1] == "done"
        # 正常收尾后租约已释放，其他进程不会误判为仍有 watcher
        assert row.watcher_owner is None
        assert row.watcher_lease_until is None


def test_watcher_lease_is_exclusive_and_expires():
    Session = _session_factory()
    with Session() as db:
        task, _ = agent_task_service.create_task(
            db,
            tenant_id=1,
            user_id=7,
            input_text="租约测试",
            client_request_id=None,
            target=TARGET,
        )
        task_id = task.id
        assert agent_task_service.acquire_watcher_lease(
            db, task_id, owner="worker-a"
        )
        # 第二个进程抢不到未过期的租约
        assert not agent_task_service.acquire_watcher_lease(
            db, task_id, owner="worker-b"
        )
        assert agent_task_service.renew_watcher_lease(
            db, task_id, owner="worker-a"
        )
        assert not agent_task_service.renew_watcher_lease(
            db, task_id, owner="worker-b"
        )

        # 模拟 worker-a 崩溃：租约过期后 worker-b 可接管
        row = db.get(AgentTask, task_id)
        row.watcher_lease_until = agent_task_service._lease_now() - timedelta(
            seconds=1
        )
        db.commit()
        assert agent_task_service.acquire_watcher_lease(
            db, task_id, owner="worker-b"
        )
        db.refresh(row)
        assert row.watcher_owner == "worker-b"

        agent_task_service.release_watcher_lease(db, task_id, owner="worker-b")
        db.refresh(row)
        assert row.watcher_owner is None
        assert row.watcher_lease_until is None


def test_watch_run_skips_when_lease_held_by_other_worker(monkeypatch):
    Session = _session_factory()
    monkeypatch.setattr(agent_task_service, "SessionLocal", Session)

    with Session() as db:
        task, _ = agent_task_service.create_task(
            db,
            tenant_id=1,
            user_id=7,
            input_text="已被其他进程消费",
            client_request_id=None,
            target=TARGET,
        )
        agent_task_service.mark_running(
            db, task.id, run_id="run-1", session_id="sid-1"
        )
        task.watcher_owner = "worker-other"
        task.watcher_lease_until = agent_task_service._lease_now() + timedelta(
            seconds=60
        )
        db.commit()
        task_id = task.id

    called = {"engine": False}

    def fake_make_client(target, *, timeout=30.0):
        called["engine"] = True
        return httpx.AsyncClient(base_url=target.base_url, timeout=timeout)

    monkeypatch.setattr(agent_task_service, "make_client", fake_make_client)
    asyncio.run(agent_task_service._watch_run(task_id, TARGET, "run-1"))

    assert called["engine"] is False
    with Session() as db:
        row = db.get(AgentTask, task_id)
        assert row.status == TASK_STATUS_RUNNING
        assert row.watcher_owner == "worker-other"


def test_renew_loop_extends_lease_and_detects_takeover(monkeypatch):
    Session = _session_factory()
    monkeypatch.setattr(agent_task_service, "SessionLocal", Session)
    monkeypatch.setattr(agent_task_service, "_WATCHER_RENEW_SECONDS", 0.02)

    with Session() as db:
        task, _ = agent_task_service.create_task(
            db,
            tenant_id=1,
            user_id=7,
            input_text="续租测试",
            client_request_id=None,
            target=TARGET,
        )
        task_id = task.id
        assert agent_task_service.acquire_watcher_lease(
            db, task_id, owner="worker-a"
        )
        row = db.get(AgentTask, task_id)
        initial = agent_task_service._lease_now()
        row.watcher_lease_until = initial
        db.commit()

    lease_lost = asyncio.Event()

    async def scenario() -> datetime:
        renewer = asyncio.create_task(
            agent_task_service._renew_watcher_lease_loop(
                task_id, "worker-a", lease_lost, None
            )
        )
        await asyncio.sleep(0.08)
        with Session() as db:
            extended = db.get(AgentTask, task_id).watcher_lease_until
        # 模拟另一个进程在租约过期后接管
        with Session() as db:
            row = db.get(AgentTask, task_id)
            row.watcher_owner = "worker-b"
            row.watcher_lease_until = agent_task_service._lease_now() + timedelta(
                seconds=60
            )
            db.commit()
        await asyncio.sleep(0.08)
        renewer.cancel()
        try:
            await renewer
        except asyncio.CancelledError:
            pass
        return extended

    extended = asyncio.run(scenario())
    assert extended is not None
    assert extended > initial
    assert lease_lost.is_set()

    with Session() as db:
        row = db.get(AgentTask, task_id)
        assert row.watcher_owner == "worker-b"


def test_reconcile_skips_task_owned_by_other_worker(monkeypatch):
    Session = _session_factory()
    monkeypatch.setattr(agent_task_service, "SessionLocal", Session)

    with Session() as db:
        task, _ = agent_task_service.create_task(
            db,
            tenant_id=1,
            user_id=7,
            input_text="对账租约测试",
            client_request_id=None,
            target=TARGET,
        )
        agent_task_service.mark_running(
            db, task.id, run_id="run-1", session_id="sid-1"
        )
        task.watcher_owner = "worker-other"
        task.watcher_lease_until = agent_task_service._lease_now() + timedelta(
            seconds=60
        )
        db.commit()
        task_id = task.id

    called = {"engine": False, "watcher": False}

    def fake_make_client(target, *, timeout=10.0):
        called["engine"] = True
        return httpx.AsyncClient(base_url=target.base_url, timeout=timeout)

    monkeypatch.setattr(
        agent_task_service.agent_engine_registry,
        "resolve_task_target",
        lambda db, tenant_id: TARGET,
    )
    monkeypatch.setattr(agent_task_service, "make_client", fake_make_client)
    monkeypatch.setattr(
        agent_task_service,
        "start_watcher",
        lambda *a, **k: called.update(watcher=True),
    )

    asyncio.run(agent_task_service.reconcile_running_tasks())

    assert called == {"engine": False, "watcher": False}
    with Session() as db:
        row = db.get(AgentTask, task_id)
        assert row.watcher_owner == "worker-other"


def test_reclaim_stale_tasks_takes_over_expired_lease(monkeypatch):
    Session = _session_factory()
    monkeypatch.setattr(agent_task_service, "SessionLocal", Session)

    with Session() as db:
        task, _ = agent_task_service.create_task(
            db,
            tenant_id=1,
            user_id=7,
            input_text="崩溃后被接管",
            client_request_id=None,
            target=TARGET,
        )
        agent_task_service.mark_running(
            db, task.id, run_id="run-1", session_id="sid-1"
        )
        task.watcher_owner = "dead-worker"
        task.watcher_lease_until = agent_task_service._lease_now() - timedelta(
            seconds=1
        )
        db.commit()
        task_id = task.id

    calls: list[tuple[int, str, int]] = []
    monkeypatch.setattr(
        agent_task_service.agent_engine_registry,
        "resolve_task_target",
        lambda db, tenant_id: TARGET,
    )
    monkeypatch.setattr(
        agent_task_service,
        "start_watcher",
        lambda tid, target, run_id, after=0: calls.append((tid, run_id, after)),
    )

    claimed = asyncio.run(agent_task_service.reclaim_stale_tasks(batch_size=10))

    assert claimed == 1
    assert calls == [(task_id, "run-1", 0)]


def test_reclaim_stale_tasks_ignores_live_and_terminal_tasks(monkeypatch):
    Session = _session_factory()
    monkeypatch.setattr(agent_task_service, "SessionLocal", Session)

    with Session() as db:
        live, _ = agent_task_service.create_task(
            db,
            tenant_id=1,
            user_id=7,
            input_text="仍在消费",
            client_request_id=None,
            target=TARGET,
        )
        agent_task_service.mark_running(
            db, live.id, run_id="run-live", session_id="sid-1"
        )
        live.watcher_owner = "alive-worker"
        live.watcher_lease_until = agent_task_service._lease_now() + timedelta(
            seconds=60
        )
        done, _ = agent_task_service.create_task(
            db,
            tenant_id=1,
            user_id=7,
            input_text="已经结束",
            client_request_id=None,
            target=TARGET,
        )
        agent_task_service.mark_running(
            db, done.id, run_id="run-done", session_id="sid-2"
        )
        agent_task_service.finalize(
            db, done.id, status=TASK_STATUS_COMPLETED, result="完成"
        )
        db.commit()

    calls: list[int] = []
    monkeypatch.setattr(
        agent_task_service.agent_engine_registry,
        "resolve_task_target",
        lambda db, tenant_id: TARGET,
    )
    monkeypatch.setattr(
        agent_task_service,
        "start_watcher",
        lambda *args, **kwargs: calls.append(args[0]),
    )

    claimed = asyncio.run(agent_task_service.reclaim_stale_tasks(batch_size=10))

    assert claimed == 0
    assert calls == []


def test_reclaim_loop_repeats_scans(monkeypatch):
    calls: list[int] = []

    async def fake_reclaim(batch_size=None) -> int:
        calls.append(1)
        return 0

    monkeypatch.setattr(agent_task_service, "reclaim_stale_tasks", fake_reclaim)

    async def scenario() -> None:
        loop = asyncio.create_task(
            agent_task_service.reclaim_stale_tasks_loop(interval_seconds=0.1)
        )
        await asyncio.sleep(0.35)
        loop.cancel()
        try:
            await loop
        except asyncio.CancelledError:
            pass

    asyncio.run(scenario())

    assert len(calls) >= 2


def test_shutdown_watchers_cancels_and_releases_lease(monkeypatch):
    Session = _session_factory()
    monkeypatch.setattr(agent_task_service, "SessionLocal", Session)

    with Session() as db:
        task, _ = agent_task_service.create_task(
            db,
            tenant_id=1,
            user_id=7,
            input_text="下线释放",
            client_request_id=None,
            target=TARGET,
        )
        agent_task_service.mark_running(
            db, task.id, run_id="run-1", session_id="sid-1"
        )
        assert agent_task_service.acquire_watcher_lease(
            db, task.id, owner=agent_task_service._WATCHER_ID
        )
        task_id = task.id

    async def scenario() -> bool:
        dummy = asyncio.create_task(asyncio.sleep(60))
        agent_task_service._watchers[task_id] = dummy
        try:
            await agent_task_service.shutdown_watchers()
            return dummy.cancelled()
        finally:
            agent_task_service._watchers.clear()

    assert asyncio.run(scenario()) is True
    with Session() as db:
        row = db.get(AgentTask, task_id)
        assert row.watcher_owner is None
        assert row.watcher_lease_until is None
    assert agent_task_service._watchers == {}


def test_shutdown_watchers_skips_engine_fallback(monkeypatch):
    Session = _session_factory()
    monkeypatch.setattr(agent_task_service, "SessionLocal", Session)

    with Session() as db:
        task, _ = agent_task_service.create_task(
            db,
            tenant_id=1,
            user_id=7,
            input_text="下线不查引擎",
            client_request_id=None,
            target=TARGET,
        )
        agent_task_service.mark_running(
            db, task.id, run_id="run-1", session_id="sid-1"
        )
        task_id = task.id

    async def never_ending(client, run_id, after=0):
        await asyncio.sleep(3600)
        yield 0, "run.started", {}

    http_calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        http_calls["count"] += 1
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(agent_task_service, "iter_engine_events", never_ending)
    monkeypatch.setattr(
        agent_task_service,
        "make_client",
        lambda target, timeout=30.0: httpx.AsyncClient(
            base_url=target.base_url, transport=transport, timeout=timeout
        ),
    )

    async def scenario() -> None:
        watcher = asyncio.create_task(
            agent_task_service._watch_run(task_id, TARGET, "run-1")
        )
        agent_task_service._watchers[task_id] = watcher
        await asyncio.sleep(0.05)
        await agent_task_service.shutdown_watchers()

    asyncio.run(scenario())

    # 下线取消 watcher 时不能再去 /v1/runs 做终态兜底
    assert http_calls["count"] == 0
    assert agent_task_service._shutting_down is False
    with Session() as db:
        row = db.get(AgentTask, task_id)
        assert row.watcher_owner is None
        assert row.watcher_lease_until is None


def _thread_api_client(monkeypatch, handler):
    Session = _session_factory()
    user = SimpleNamespace(id=7, username="alice", is_active=True)
    ctx = SimpleNamespace(tenant_id=1, user_id=7)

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

    transport = httpx.MockTransport(handler)

    async def ready(_target):
        return True

    monkeypatch.setattr(settings, "AGENT_TASK_ENABLED", True)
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
    return TestClient(app), Session


def test_continue_task_reuses_session_and_thread(monkeypatch):
    payloads: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        payloads.append(payload)
        session = payload.get("session_id") or f"sid-{len(payloads)}"
        return httpx.Response(
            202, json={"run_id": f"run-{len(payloads)}", "session_id": session}
        )

    client, Session = _thread_api_client(monkeypatch, handler)
    first = client.post(
        "/agent-tasks",
        json={"input": "先整理周报", "client_request_id": "thread-1"},
    )
    assert first.status_code == 201
    parent = first.json()
    assert parent["thread_id"] == parent["id"]
    assert parent["turn_index"] == 0

    with Session() as db:
        row = db.get(AgentTask, parent["id"])
        row.status = "completed"
        db.commit()

    second = client.post(
        f"/agent-tasks/{parent['id']}/continue",
        json={"input": "改成表格", "client_request_id": "thread-2"},
    )
    assert second.status_code == 201, second.text
    child = second.json()
    assert child["thread_id"] == parent["thread_id"]
    assert child["parent_task_id"] == parent["id"]
    assert child["turn_index"] == 1
    assert payloads[-1]["session_id"] == parent["engine_session_id"]
    assert payloads[-1]["input"] == "改成表格"


def test_continue_task_falls_back_when_session_missing(monkeypatch):
    payloads: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        payloads.append(payload)
        if payload.get("session_id"):
            return httpx.Response(404, json={"detail": "session not found"})
        return httpx.Response(
            202, json={"run_id": f"run-{len(payloads)}", "session_id": "sid-new"}
        )

    client, Session = _thread_api_client(monkeypatch, handler)
    first = client.post("/agent-tasks", json={"input": "第一轮"})
    assert first.status_code == 201
    parent = first.json()

    with Session() as db:
        row = db.get(AgentTask, parent["id"])
        row.status = "completed"
        db.commit()

    second = client.post(
        f"/agent-tasks/{parent['id']}/continue", json={"input": "第二轮"}
    )
    assert second.status_code == 201, second.text
    child = second.json()
    assert child["engine_session_id"] == "sid-new"
    assert "session_id" not in payloads[-1]

    with Session() as db:
        events = agent_task_service.list_events(db, child["id"])
        assert any(
            event.type == "status"
            and "上下文已失效" in event.payload_json
            for event in events
        )


def test_continue_task_rejects_active_or_sessionless_parent(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            202, json={"run_id": "run-1", "session_id": "sid-1"}
        )

    client, Session = _thread_api_client(monkeypatch, handler)
    first = client.post("/agent-tasks", json={"input": "第一轮"})
    parent = first.json()
    active = client.post(
        f"/agent-tasks/{parent['id']}/continue", json={"input": "第二轮"}
    )
    assert active.status_code == 409

    with Session() as db:
        row = db.get(AgentTask, parent["id"])
        row.status = "completed"
        row.engine_session_id = None
        db.commit()
    no_session = client.post(
        f"/agent-tasks/{parent['id']}/continue", json={"input": "第二轮"}
    )
    assert no_session.status_code == 409


def test_task_model_selection_is_persisted_and_forwarded(monkeypatch):
    payloads: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        payloads.append(payload)
        session = payload.get("session_id") or f"sid-{len(payloads)}"
        return httpx.Response(
            202, json={"run_id": f"run-{len(payloads)}", "session_id": session}
        )

    client, Session = _thread_api_client(monkeypatch, handler)
    record = SimpleNamespace(
        id=42,
        model_name="qwen-max",
        api_base="http://llm.test/v1",
        api_key="secret",
    )
    monkeypatch.setattr(
        agent_tasks.ai_model_service,
        "resolve_agent_model",
        lambda db, model_id, ctx: record if model_id == 42 else None,
    )

    first = client.post(
        "/agent-tasks",
        json={"input": "用指定模型总结", "model_id": 42},
    )
    assert first.status_code == 201, first.text
    parent = first.json()
    assert parent["model_id"] == 42
    assert parent["model_name"] == "qwen-max"
    assert payloads[-1]["context"]["model_id"] == 42
    assert payloads[-1]["model"] == {
        "provider": "deepseek-official",
        "model": "qwen-max",
        "base_url": "http://llm.test/v1",
        "api_key": "secret",
    }

    with Session() as db:
        row = db.get(AgentTask, parent["id"])
        row.status = "completed"
        db.commit()

    # 追问不指定模型时沿用上一轮的选择
    second = client.post(
        f"/agent-tasks/{parent['id']}/continue", json={"input": "换个说法"}
    )
    assert second.status_code == 201, second.text
    assert second.json()["model_id"] == 42
    assert payloads[-1]["model"]["model"] == "qwen-max"


def test_task_uses_model_center_default_when_not_selected(monkeypatch):
    payloads: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payloads.append(json.loads(request.content))
        return httpx.Response(
            202, json={"run_id": "run-1", "session_id": "sid-1"}
        )

    client, _ = _thread_api_client(monkeypatch, handler)
    record = SimpleNamespace(
        id=7,
        model_name="default-model",
        api_base="http://llm.test/v1",
        api_key="k",
    )
    monkeypatch.setattr(
        agent_tasks.ai_model_service,
        "resolve_agent_model",
        lambda db, model_id, ctx: record if model_id in (None, 7) else None,
    )
    response = client.post("/agent-tasks", json={"input": "用默认模型"})
    assert response.status_code == 201, response.text
    assert response.json()["model_id"] == 7
    assert payloads[-1]["model"]["model"] == "default-model"


def test_temporary_workspace_files_are_not_artifacts():
    assert agent_task_service._is_temporary_workspace_file(
        "/ws/_writetest.txt", "_writetest.txt"
    )
    assert agent_task_service._is_temporary_workspace_file(
        "/ws/~$report.docx", "~$report.docx"
    )
    assert agent_task_service._is_temporary_workspace_file(
        "/ws/debug.log", "debug.log"
    )
    assert not agent_task_service._is_temporary_workspace_file(
        "/ws/西游戏介绍.doc", "西游戏介绍.doc"
    )


def test_redact_internal_paths_keeps_user_facing_paths():
    text = (
        "产物 D:\\python_workspace\\agent-engine\\data\\tenant-1\\task-ws\\runs\\sid-1\\a.doc，"
        "临时目录 C:\\Users\\w\\AppData\\Local\\Temp，"
        "错误 SetNamedSecurityInfoW failed (Win32 5): grantWrite(D:\\ws)，"
        "链接 https://example.com/api/v1 和 /api/v1/tasks"
    )
    out = agent_task_service._redact_internal_paths(text)
    assert "工作区/a.doc" in out
    assert "临时目录" in out
    assert "工作区权限初始化失败" in out
    assert "SetNamedSecurityInfoW" not in out
    assert "python_workspace" not in out
    assert "https://example.com/api/v1" in out
    assert "/api/v1/tasks" in out


def test_process_messages_drop_final_answer_duplicate():
    Session = _session_factory()
    with Session() as db:
        task, _ = agent_task_service.create_task(
            db,
            tenant_id=1,
            user_id=7,
            input_text="生成文档",
            client_request_id="client-final-dup",
            target=TARGET,
        )
        agent_task_service.append_event(
            db,
            task_id=task.id,
            tenant_id=1,
            run_id="run-1",
            engine_seq=1,
            event_type="assistant.message",
            payload={"text": "先检查生成环境。"},
        )
        agent_task_service.append_event(
            db,
            task_id=task.id,
            tenant_id=1,
            run_id="run-1",
            engine_seq=2,
            event_type="assistant.message",
            payload={"text": "文档已生成。"},
        )
        task.result_text = "文档已生成。\n\n## 假设与限制\n- 假设：使用默认模板"
        db.commit()
        messages = agent_task_service.list_process_messages(db, task.id)
        assert messages == ["先检查生成环境。"]


def test_public_error_maps_common_runtime_failures():
    assert "超时" in agent_task_service._public_error("timeout")
    assert "无法连接任务服务" in agent_task_service._public_error(
        "ConnectError: All connection attempts failed"
    )
    assert "余额不足" in agent_task_service._public_error(
        "Insufficient Balance (QUOTA 402)"
    )
    assert "进程异常退出" in agent_task_service._public_error("TransportClosedError")
    assert "编码异常" in agent_task_service._public_error(
        "UnicodeDecodeError: 'utf-8' codec can't decode byte 0xd2"
    )
    assert "模型调用失败" in agent_task_service._public_error(
        "dsh 模型调用失败：模型调用失败"
    )


def test_timeline_lifecycle_times_use_offsets():
    Session = _session_factory()
    with Session() as db:
        task, _ = agent_task_service.create_task(
            db,
            tenant_id=1,
            user_id=7,
            input_text="时区测试",
            client_request_id="client-timezone",
            target=TARGET,
        )
        agent_task_service.append_event(
            db,
            task_id=task.id,
            tenant_id=1,
            run_id="run-tz",
            engine_seq=1,
            event_type="narration",
            payload={"text": "开始执行"},
        )
        db.commit()
        blocks = agent_task_service.build_timeline_blocks(db, task)
        lifecycle = next(block for block in blocks if block["kind"] == "lifecycle")
        assert lifecycle["started_at"].endswith("+00:00")
        assert lifecycle["ended_at"].endswith("+00:00")


def test_fallback_narration_uses_concrete_action():
    assert agent_task_service._fallback_narration("检查运行环境") == "先检查运行环境。"
    assert agent_task_service._fallback_narration("正在读取文件") == "正在读取文件。"
    assert agent_task_service._fallback_narration("调用工具") == "先确认当前可用的工具。"
    assert agent_task_service._fallback_narration("") == ""


def test_timeline_blocks_project_in_order_and_drop_final():
    Session = _session_factory()
    with Session() as db:
        task, _ = agent_task_service.create_task(
            db,
            tenant_id=1,
            user_id=7,
            input_text="生成文档",
            client_request_id="client-blocks",
            target=TARGET,
        )
        events = [
            ("lifecycle", {"phase": "queued"}),
            ("narration", {"text": "先检查工作区。", "source": "model"}),
            (
                "tool.start",
                {
                    "id": "t1",
                    "name": "pwsh",
                    "action": "检查运行环境",
                    "plan_step_id": "s1",
                },
            ),
            (
                "tool.end",
                {
                    "id": "t1",
                    "status": "ok",
                    "summary": "Python 3.12",
                    "duration_ms": 1200,
                },
            ),
            ("narration", {"text": "环境可用，开始生成。", "source": "system"}),
            (
                "tool.start",
                {"id": "t2", "name": "str_replace_editor", "action": "创建文件：a.md"},
            ),
            ("tool.end", {"id": "t2", "status": "error", "summary": "失败"}),
            ("assistant.message", {"text": "文档已生成。"}),
        ]
        for seq, (event_type, payload) in enumerate(events, start=1):
            agent_task_service.append_event(
                db,
                task_id=task.id,
                tenant_id=1,
                run_id="run-blocks",
                engine_seq=seq,
                event_type=event_type,
                payload=payload,
            )
        task.result_text = "文档已生成。"
        db.commit()

        blocks = agent_task_service.build_timeline_blocks(db, task)
        # 失败工具投影为就地错误块，最终回答不进入过程
        kinds = [block["kind"] for block in blocks]
        assert kinds == [
            "lifecycle",
            "narration",
            "tool_group",
            "narration",
            "error",
        ]
        assert blocks[2]["tools"][0]["status"] == "ok"
        assert blocks[4]["message"] == "失败"
        assert all(
            block.get("text") != "文档已生成。"
            for block in blocks
            if block["kind"] == "narration"
        )
        serialized = agent_task_service.serialize(task, db=db)
        assert serialized["timeline_blocks"] == blocks


def test_timeline_process_text_keeps_thought_prefix():
    final = "文档已生成。"
    assert (
        agent_task_service._timeline_process_text(
            "我先检查环境。\n\n文档已生成。", final
        )
        == "我先检查环境。"
    )
    assert agent_task_service._timeline_process_text(final, final) == ""
    long_final = "任务已完成：文件已创建，内容校验通过，没有创建其他文件。"
    truncated = "先说明过程。任务已完成：文件已创建，内容校验"
    assert (
        agent_task_service._timeline_process_text(truncated, long_final)
        == "先说明过程。"
    )


def test_process_message_items_keep_plan_step():
    Session = _session_factory()
    with Session() as db:
        task, _ = agent_task_service.create_task(
            db,
            tenant_id=1,
            user_id=7,
            input_text="按步骤执行",
            client_request_id="client-step-msg",
            target=TARGET,
        )
        agent_task_service.append_event(
            db,
            task_id=task.id,
            tenant_id=1,
            run_id="run-1",
            engine_seq=1,
            event_type="assistant.message",
            payload={"text": "先检查环境。", "plan_step_id": "step-1"},
        )
        items = agent_task_service.list_process_message_items(db, task.id)
        assert items == [{"text": "先检查环境。", "step_id": "step-1"}]
        assert agent_task_service.list_process_messages(db, task.id) == [
            "先检查环境。"
        ]


def test_process_messages_include_timeout_strategy():
    Session = _session_factory()
    with Session() as db:
        task, _ = agent_task_service.create_task(
            db,
            tenant_id=1,
            user_id=7,
            input_text="需要确认的问题",
            client_request_id="client-timeout",
            target=TARGET,
        )
        agent_task_service.append_event(
            db,
            task_id=task.id,
            tenant_id=1,
            run_id="run-1",
            engine_seq=1,
            event_type="assistant.message",
            payload={"text": "先说明一下。"},
        )
        agent_task_service.append_event(
            db,
            task_id=task.id,
            tenant_id=1,
            run_id="run-1",
            engine_seq=2,
            event_type="input.answered",
            payload={
                "kind": "ask",
                "status": "timeout",
                "default_option": "B",
                "default_label": "稳",
            },
        )
        agent_task_service.append_event(
            db,
            task_id=task.id,
            tenant_id=1,
            run_id="run-1",
            engine_seq=3,
            event_type="input.answered",
            payload={"kind": "approval", "status": "timeout"},
        )
        messages = agent_task_service.list_process_messages(db, task.id)
        assert messages[0] == "先说明一下。"
        assert "默认选项 B「稳」" in messages[1]
        assert "按拒绝处理" in messages[2]


def test_deepseek_agent_override_uses_messages_base():
    record = SimpleNamespace(
        vendor="deepseek",
        model_name="deepseek-flash",
        api_base="https://api.deepseek.com/v1",
        api_key="k",
    )
    override = agent_model_override(record)
    assert override["base_url"] == "https://api.deepseek.com/anthropic"


def test_task_model_selection_rejects_unavailable_model(monkeypatch):
    calls: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(json.loads(request.content))
        return httpx.Response(202, json={"run_id": "run-1", "session_id": "sid-1"})

    client, _ = _thread_api_client(monkeypatch, handler)
    monkeypatch.setattr(
        agent_tasks.ai_model_service,
        "resolve_agent_model",
        lambda db, model_id, ctx: None,
    )
    response = client.post(
        "/agent-tasks", json={"input": "不该启动", "model_id": 99}
    )
    assert response.status_code == 400
    assert calls == []


def test_plan_tools_are_hidden_from_timeline(monkeypatch):
    Session = _session_factory()
    monkeypatch.setattr(agent_task_service, "SessionLocal", Session)

    with Session() as db:
        task, _ = agent_task_service.create_task(
            db,
            tenant_id=1,
            user_id=7,
            input_text="做一件事",
            client_request_id=None,
            target=TARGET,
        )
        task_id = task.id

    events = [
        (1, "tool.call", {"call_id": "p1", "name": "plan_add_step"}),
        (2, "tool.result", {"call_id": "p1", "result_preview": "{}"}),
        (3, "run.completed", {"output": "完成"}),
    ]
    body = _sse_body(events)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=body
        )

    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(
        agent_task_service,
        "make_client",
        lambda target, timeout=30.0: httpx.AsyncClient(
            base_url=target.base_url, transport=transport, timeout=timeout
        ),
    )
    asyncio.run(agent_task_service._watch_run(task_id, TARGET, "run-2"))

    with Session() as db:
        row = db.get(AgentTask, task_id)
        assert json.loads(row.tools_json) == []
        assert row.result_text == "完成"


def test_reconcile_finalizes_task_when_engine_already_completed(monkeypatch):
    Session = _session_factory()
    monkeypatch.setattr(agent_task_service, "SessionLocal", Session)

    with Session() as db:
        task, _ = agent_task_service.create_task(
            db,
            tenant_id=1,
            user_id=7,
            input_text="恢复任务",
            client_request_id=None,
            target=TARGET,
        )
        agent_task_service.mark_running(
            db, task.id, run_id="run-1", session_id="sid-1"
        )
        task_id = task.id

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "run_id": "run-1",
                "status": "completed",
                "output": "恢复后的结果",
                "usage": {"completion_tokens": 3},
            },
        )

    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(
        agent_task_service.agent_engine_registry,
        "resolve_task_target",
        lambda db, tenant_id: TARGET,
    )
    monkeypatch.setattr(
        agent_task_service,
        "make_client",
        lambda target, timeout=10.0: httpx.AsyncClient(
            base_url=target.base_url, transport=transport, timeout=timeout
        ),
    )
    monkeypatch.setattr(agent_task_service, "start_watcher", lambda *a, **k: None)

    asyncio.run(agent_task_service.reconcile_running_tasks())

    with Session() as db:
        row = db.get(AgentTask, task_id)
        assert row is not None
        assert row.status == TASK_STATUS_COMPLETED
        assert row.result_text == "恢复后的结果"
        events = agent_task_service.list_events(db, task_id)
        assert events[-1].type == "done"


def test_task_api_create_idempotent_list_and_stop(monkeypatch):
    Session = _session_factory()
    user = SimpleNamespace(id=7, username="alice", is_active=True)
    ctx = SimpleNamespace(tenant_id=1, user_id=7)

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

    runs = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/runs":
            runs["count"] += 1
            return httpx.Response(
                202,
                json={
                    "run_id": f"run-{runs['count']}",
                    "session_id": f"sid-{runs['count']}",
                },
            )
        if request.url.path.endswith("/cancel"):
            return httpx.Response(200, json={"cancelled": True})
        if request.url.path.endswith("/input"):
            return httpx.Response(200, json={"accepted": True})
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)

    def fake_make_client(target, *, timeout=30.0):
        return httpx.AsyncClient(
            base_url=target.base_url, transport=transport, timeout=timeout
        )

    async def ready(_target):
        return True

    monkeypatch.setattr(settings, "AGENT_TASK_ENABLED", True)
    monkeypatch.setattr(
        agent_engine_registry, "resolve_task_target", lambda db, tenant_id: TARGET
    )
    monkeypatch.setattr(agent_tasks, "make_client", fake_make_client)
    monkeypatch.setattr(agent_tasks, "engine_ready", ready)
    monkeypatch.setattr(agent_task_service, "start_watcher", lambda *args, **kwargs: None)
    monkeypatch.setattr(agent_tasks, "SessionLocal", Session)

    client = TestClient(app)
    first = client.post(
        "/agent-tasks",
        json={"input": "帮我生成一份周报", "client_request_id": "c-1"},
    )
    assert first.status_code == 201
    body = first.json()
    assert body["status"] == "running"
    assert body["engine_run_id"] == "run-1"
    assert body["title"] == "帮我生成一份周报"

    again = client.post(
        "/agent-tasks",
        json={"input": "重复请求", "client_request_id": "c-1"},
    )
    assert again.status_code == 201
    assert again.json()["id"] == body["id"]

    listed = client.get("/agent-tasks")
    assert listed.status_code == 200
    assert listed.json()["total"] == 1
    assert listed.json()["items"][0]["id"] == body["id"]

    with Session() as db:
        row = db.get(AgentTask, body["id"])
        row.pending_input_json = json.dumps(
            {"kind": "approval", "action": "删除工作区文件"}
        )
        row.tools_json = json.dumps(
            [{"id": "t1", "name": "pwsh", "status": "running"}]
        )
        db.commit()

    stopped = client.post(f"/agent-tasks/{body['id']}/stop")
    assert stopped.status_code == 200
    assert stopped.json()["status"] == TASK_STATUS_STOPPED
    assert stopped.json()["pending_input"] is None
    assert stopped.json()["tools"][0]["status"] == "stopped"

    retried = client.post(f"/agent-tasks/{body['id']}/retry")
    assert retried.status_code == 200
    assert retried.json()["status"] == "running"
    assert retried.json()["engine_run_id"] == "run-2"
    assert retried.json()["result"] == ""
    assert retried.json()["plan"] == []

    with Session() as db:
        row = db.get(AgentTask, body["id"])
        row.pending_input_json = json.dumps(
            {"kind": "approval", "action": "删除工作区文件"}
        )
        db.commit()

    answered = client.post(
        f"/agent-tasks/{body['id']}/input",
        json={"approved": True, "comment": "允许"},
    )
    assert answered.status_code == 200
    assert answered.json()["pending_input"] is None



def test_watcher_persists_team_roster_and_tasks(monkeypatch):
    Session = _session_factory()
    monkeypatch.setattr(agent_task_service, "SessionLocal", Session)

    with Session() as db:
        task, _ = agent_task_service.create_task(
            db,
            tenant_id=1,
            user_id=7,
            input_text="组队做方案",
            client_request_id=None,
            target=TARGET,
            team_json=json.dumps({
                "enabled": True,
                "members": [
                    {"id": "industry-analyst", "name": "产业分析 Agent",
                     "description": "行业调研"},
                    {"id": "program-builder", "name": "方案构建 Agent"},
                ],
            }),
        )
        task_id = task.id

    events = [
        (1, "run.started", {"session_id": "sid-team"}),
        (2, "team.mode", {"enabled": True}),
        (
            3,
            "team.task",
            {
                "id": "task-1",
                "revision": 1,
                "subject": "调研岗位需求",
                "description": "收集可核验要点",
                "status": "pending",
                "blockedBy": [],
                "writeScopes": [],
            },
        ),
        (
            4,
            "team.member",
            {"id": "child-1", "name": "child-1", "description": "",
             "status": "active"},
        ),
        (
            5,
            "team.member",
            {"id": "child-1", "name": "industry-analyst",
             "label": "调研岗位需求", "status": "active"},
        ),
        (
            6,
            "team.member.activity",
            {"id": "child-1", "session_id": "child-1", "kind": "tool_end",
             "tool": "str_replace_editor", "is_error": True,
             "preview": "写入范围限制", "call_id": "c1"},
        ),
        (
            7,
            "team.member.activity",
            {"id": "child-1", "session_id": "child-1", "kind": "usage",
             "prompt_tokens": 20, "completion_tokens": 10},
        ),
        (8, "run.completed", {"output": "方案已汇总"}),
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/events"):
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=_sse_body(events),
            )
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)

    def fake_make_client(target, *, timeout=30.0):
        return httpx.AsyncClient(
            base_url=target.base_url, transport=transport, timeout=timeout
        )

    monkeypatch.setattr(agent_task_service, "make_client", fake_make_client)
    asyncio.run(agent_task_service._watch_run(task_id, TARGET, "run-team"))

    with Session() as db:
        row = db.get(AgentTask, task_id)
        state = json.loads(row.team_state_json)
        assert state["enabled"] is True
        assert [item["id"] for item in state["members"]] == [
            "industry-analyst",
            "program-builder",
        ]
        industry = next(
            item for item in state["members"] if item["id"] == "industry-analyst"
        )
        assert industry["status"] == "inactive"
        assert industry["name"] == "产业分析 Agent"
        assert industry["description"] == "调研岗位需求"
        assert industry["tool_calls"] == 1
        assert industry["last_tool"] == "str_replace_editor"
        assert industry["last_error"] == "写入范围限制"
        assert industry["total_tokens"] == 30
        assert state["tasks"][0]["id"] == "task-1"
        from app.models.agent_task_governance import AgentTaskAuditLog

        audits = db.scalars(
            select(AgentTaskAuditLog).where(
                AgentTaskAuditLog.task_id == task_id,
                AgentTaskAuditLog.event_type == "team.finished",
            )
        ).all()
        assert audits and audits[0].result_status == "completed"
        assert state["tasks"][0]["status"] == "pending"
        types = [
            event.type
            for event in db.scalars(
                select(AgentTaskEvent)
                .where(AgentTaskEvent.task_id == task_id)
                .order_by(AgentTaskEvent.id.asc())
            ).all()
        ]
        assert "team.task" in types
        assert "team.member" in types


def test_watcher_team_failure_preserves_board_and_marks_members(monkeypatch):
    Session = _session_factory()
    monkeypatch.setattr(agent_task_service, "SessionLocal", Session)
    with Session() as db:
        task, _ = agent_task_service.create_task(
            db,
            tenant_id=1,
            user_id=7,
            input_text="Team 失败恢复",
            client_request_id=None,
            target=TARGET,
            team_json=json.dumps({
                "enabled": True,
                "members": [{"id": "industry-analyst", "name": "产业分析 Agent"}],
            }),
        )
        task_id = task.id

    events = [
        (1, "run.started", {"session_id": "sid-fail"}),
        (2, "team.mode", {"enabled": True}),
        (3, "team.task", {
            "id": "task-1", "revision": 1, "subject": "失败保留",
            "description": "", "status": "in_progress", "blockedBy": [],
            "writeScopes": [],
        }),
        (4, "team.member", {
            "id": "child-fail", "name": "industry-analyst",
            "label": "失败成员", "status": "active",
        }),
        (5, "run.failed", {"error": "模型调用失败"}),
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/events"):
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"},
                content=_sse_body(events),
            )
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)

    def fake_make_client(target, *, timeout=30.0):
        return httpx.AsyncClient(
            base_url=target.base_url, transport=transport, timeout=timeout
        )

    monkeypatch.setattr(agent_task_service, "make_client", fake_make_client)
    asyncio.run(agent_task_service._watch_run(task_id, TARGET, "run-fail"))

    with Session() as db:
        row = db.get(AgentTask, task_id)
        assert row.status == TASK_STATUS_FAILED
        state = json.loads(row.team_state_json)
        assert state["members"][0]["status"] == "inactive"
        assert state["tasks"][0]["status"] == "in_progress"
        from app.models.agent_task_governance import AgentTaskAuditLog

        audit = db.scalars(
            select(AgentTaskAuditLog).where(
                AgentTaskAuditLog.task_id == task_id,
                AgentTaskAuditLog.event_type == "team.finished",
            )
        ).first()
        assert audit is not None and audit.result_status == TASK_STATUS_FAILED


def test_team_task_auto_selects_for_complex_task(monkeypatch):
    payloads: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payloads.append(json.loads(request.content))
        return httpx.Response(202, json={"run_id": "run-auto", "session_id": "sid-auto"})

    client, _ = _thread_api_client(monkeypatch, handler)
    monkeypatch.setattr(settings, "AGENT_TEAM_ENGINE_URL", "http://team.test")
    monkeypatch.setattr(settings, "AGENT_TEAM_ENGINE_TOKEN", "team-token")
    monkeypatch.setattr(settings, "AGENT_TEAM_AUTO_ENABLED", True)

    async def fake_decide(db, tenant_id, text, llm, **kwargs):
        return {
            "member_ids": ["industry-analyst", "program-builder"],
            "reason": "模型判断需要多角色协作",
            "confidence": 0.9,
        }

    monkeypatch.setattr(team_router_service, "decide_team", fake_decide)

    response = client.post(
        "/agent-tasks",
        json={
            "input": (
                "请完成一份人工智能技术应用专业建设方案，包含产业政策调研、"
                "课程体系诊断、学生成长建议，最后汇总成报告。"
            ),
        },
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["team"]["auto"] is True
    assert len(body["team"]["members"]) >= 2
    assert payloads[-1]["agent_id"] == "team-agent"
    assert payloads[-1]["context"]["team"]["enabled"] is True


def test_team_task_auto_skips_simple_task(monkeypatch):
    payloads: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payloads.append(json.loads(request.content))
        return httpx.Response(202, json={"run_id": "run-simple", "session_id": "sid-simple"})

    client, _ = _thread_api_client(monkeypatch, handler)
    monkeypatch.setattr(settings, "AGENT_TEAM_ENGINE_URL", "http://team.test")
    monkeypatch.setattr(settings, "AGENT_TEAM_AUTO_ENABLED", True)

    async def fake_decide(db, tenant_id, text, llm, **kwargs):
        return None

    monkeypatch.setattr(team_router_service, "decide_team", fake_decide)

    response = client.post(
        "/agent-tasks",
        json={"input": "把这句话改得简洁一点：今天天气不错"},
    )
    assert response.status_code == 201, response.text
    assert response.json()["team"] == {}
    assert "team" not in payloads[-1]["context"]


def test_terminal_task_normalizes_running_tools_on_serialize():
    Session = _session_factory()
    with Session() as db:
        task, _ = agent_task_service.create_task(
            db,
            tenant_id=1,
            user_id=7,
            input_text="失败任务",
            client_request_id=None,
            target=TARGET,
        )
        task.status = TASK_STATUS_FAILED
        task.tools_json = json.dumps([
            {"id": "t1", "name": "pwsh", "status": "running", "summary": ""}
        ])
        task.error_message = "runtime_error"
        db.commit()
        body = agent_task_service.serialize(task)
        assert body["tools"][0]["status"] == "error"
        assert body["error"] == "任务执行过程中出现异常，已结束；请重试。"


def test_technical_error_is_hidden_from_users():
    raw = (
        'DataError: (pymysql.err.DataError) (1406, "Data too long") '
        '[SQL: UPDATE agent_tasks SET tools_json=%(tools_json)s] '
        "[parameters: {'tools_json': 'x'}]"
    )
    public = agent_task_service._public_error(raw)
    assert "DataError" not in public
    assert "pymysql" not in public
    assert "UPDATE agent_tasks" not in public
    assert "存储异常" in public
    assert "模型调用失败" in agent_task_service._public_error("模型调用失败")


def test_tool_action_is_user_readable():
    assert agent_task_service._tool_action(
        "pwsh", {"command": "python -m pip install python-docx"}
    ) == "安装运行依赖"
    assert agent_task_service._tool_action(
        "pwsh", {"command": "Select-String -Path build.py -Pattern 'p('"}
    ) == "检查文件内容"
    assert agent_task_service._tool_action(
        "str_replace_editor", {"command": "str_replace", "path": "D:/ws/build.py"}
    ) == "修改文件：build.py"
    assert agent_task_service._tool_action("kb_search", {}) == "检索知识库"
    assert agent_task_service._tool_action("web_search", {}) == "搜索公开资料"
    assert agent_task_service._tool_action(
        "office_create", {"filename": "报告.docx"}
    ) == "生成 Word 文档"
    assert agent_task_service._tool_action(
        "office_create", {"filename": "数据.xlsx"}
    ) == "生成 Excel 表格"
    assert agent_task_service._tool_action(
        "office_create", {"filename": "汇报", "format": "pptx"}
    ) == "生成 PPT 演示文稿"
    assert agent_task_service._tool_action("office_read", {}) == "读取 Office 文件"


def test_tool_timeline_is_compacted_before_storage():
    tools = [
        {
            "id": "t1",
            "name": "str_replace_editor",
            "status": "ok",
            "args": {"old_str": "a" * 20000, "new_str": "b" * 20000},
            "summary": "c" * 20000,
        }
    ]
    compact = agent_task_service._compact_tools_for_storage(tools)
    assert len(json.dumps(compact, ensure_ascii=False)) < 10000
    assert compact[0]["name"] == "str_replace_editor"
    assert compact[0]["summary"].endswith("…")


def test_serialize_includes_team_config_and_state():
    Session = _session_factory()
    with Session() as db:
        task, _ = agent_task_service.create_task(
            db,
            tenant_id=1,
            user_id=7,
            input_text="团队任务",
            client_request_id="team-serialize-1",
            target=TARGET,
            team_json=json.dumps({"enabled": True, "members": [
                {"id": "industry-analyst", "name": "产业分析 Agent"}
            ]}),
        )
        agent_task_service.save_team_state(db, task.id, {
            "enabled": True,
            "members": [{"id": "industry-analyst", "name": "产业分析 Agent",
                         "status": "active"}],
            "tasks": [{"id": "task-1", "revision": 1, "subject": "调研",
                       "description": "", "status": "pending",
                       "blockedBy": [], "writeScopes": []}],
        })
        db.refresh(task)
        body = agent_task_service.serialize(task)
        assert body["team"]["enabled"] is True
        assert body["team_state"]["tasks"][0]["id"] == "task-1"


def test_timeline_v2_expands_context_file_and_agent_blocks():
    Session = _session_factory()
    with Session() as db:
        task, _ = agent_task_service.create_task(
            db,
            tenant_id=1,
            user_id=7,
            input_text="读取制度并修改文件",
            client_request_id="timeline-v2-1",
            target=TARGET,
        )
        events = [
            ("narration", {"text": "先读资料。", "source": "model"}),
            (
                "tool.start",
                {
                    "id": "t1",
                    "name": "kb_search",
                    "action": "检索知识库",
                    "args": {"query": "制度"},
                },
            ),
            (
                "tool.end",
                {
                    "id": "t1",
                    "status": "ok",
                    "summary": '{"count": 3}',
                    "duration_ms": 120,
                },
            ),
            (
                "tool.start",
                {
                    "id": "t2",
                    "name": "str_replace_editor",
                    "action": "修改文件：a.py",
                    "args": {
                        "command": "str_replace",
                        "path": "a.py",
                        "old_str": "a\nb",
                        "new_str": "a\nc\nd",
                    },
                },
            ),
            ("tool.end", {"id": "t2", "status": "ok", "summary": "ok"}),
            ("subagent.started", {"name": "资料员"}),
            ("assistant.message", {"text": "完成。", "is_final": True}),
        ]
        for seq, (event_type, payload) in enumerate(events, start=1):
            agent_task_service.append_event(
                db,
                task_id=task.id,
                tenant_id=1,
                run_id="run-v2",
                engine_seq=seq,
                event_type=event_type,
                payload=payload,
            )
        task.result_text = "完成。"
        db.commit()

        blocks = agent_task_service.build_timeline_blocks(db, task)
        kinds = [block["kind"] for block in blocks]
        assert kinds == [
            "lifecycle",
            "narration",
            "context_read",
            "file_change",
            "agent_message",
        ]
        context = next(block for block in blocks if block["kind"] == "context_read")
        assert context["source"] == "知识库"
        assert context["target"] == "制度"
        assert context["count"] == 3
        file_change = next(block for block in blocks if block["kind"] == "file_change")
        assert file_change["files"][0]["path"] == "a.py"
        assert file_change["files"][0]["additions"] == 2
        assert file_change["files"][0]["deletions"] == 1
        agent = next(block for block in blocks if block["kind"] == "agent_message")
        assert agent["from"] == "资料员"
        assert all(
            block.get("text") != "完成。"
            for block in blocks
            if block["kind"] == "narration"
        )


def test_final_answer_is_settled_once_and_excluded_from_timeline(monkeypatch):
    Session = _session_factory()
    monkeypatch.setattr(agent_task_service, "SessionLocal", Session)

    with Session() as db:
        task, _ = agent_task_service.create_task(
            db,
            tenant_id=1,
            user_id=7,
            input_text="拆开过程和最终回答",
            client_request_id="final-boundary-1",
            target=TARGET,
        )
        task_id = task.id

    events = [
        (1, "message.completed", {"text": "我先读取资料。"}),
        (
            2,
            "tool.call",
            {
                "call_id": "t1",
                "name": "kb_search",
                "args": {"query": "制度"},
            },
        ),
        (
            3,
            "tool.result",
            {
                "call_id": "t1",
                "result_preview": '{"count": 1}',
                "duration_ms": 10,
            },
        ),
        (4, "message.completed", {"text": "最终回答。"}),
        (5, "run.completed", {"output": "最终回答。"}),
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=_sse_body(events),
        )

    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(
        agent_task_service,
        "make_client",
        lambda target, timeout=30.0: httpx.AsyncClient(
            base_url=target.base_url, transport=transport, timeout=timeout
        ),
    )
    asyncio.run(agent_task_service._watch_run(task_id, TARGET, "run-final"))

    with Session() as db:
        row = db.get(AgentTask, task_id)
        assert row.result_text == "最终回答。"
        assert row.status == TASK_STATUS_COMPLETED
        final_events = [
            event
            for event in agent_task_service.list_events(db, task_id)
            if event.type == "assistant.message"
        ]
        assert len(final_events) == 1
        assert json.loads(final_events[0].payload_json)["is_final"] is True
        narration = [
            event
            for event in agent_task_service.list_events(db, task_id)
            if event.type == "narration"
        ]
        assert any(
            json.loads(event.payload_json).get("text") == "我先读取资料。"
            for event in narration
        )
        blocks = agent_task_service.build_timeline_blocks(db, row)
        assert all(
            block.get("text") != "最终回答。"
            for block in blocks
            if block.get("kind") == "narration"
        )
