"""任务治理：配额准入、用量记账、审计脱敏/去重与管理员查询。"""
from __future__ import annotations

import asyncio
import json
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
    require_org_admin,
)
from app.api.v1.endpoints import agent_task_admin, agent_tasks
from app.core.config import settings
from app.db.base_class import Base
from app.models.agent_task import TASK_STATUS_COMPLETED, AgentTask
from app.models.agent_task_governance import AgentTaskAuditLog
from app.services import agent_task_audit_service as audit
from app.services import agent_task_quota_service as quota
from app.services import agent_task_service
from app.services.agent_engine_registry import AgentEngineTarget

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


def _task(
    db, *, tenant_id: int = 1, user_id: int = 7, status: str = "running"
) -> AgentTask:
    task = AgentTask(
        tenant_id=tenant_id,
        user_id=user_id,
        title="治理测试",
        input_text="治理测试",
        status=status,
        engine_agent_id="task-agent",
    )
    db.add(task)
    db.commit()
    db.refresh(task)
    return task


def test_quota_concurrency_and_daily_limits():
    Session = _session_factory()
    with Session() as db:
        quota.upsert_policy(
            db,
            tenant_id=101,
            user_id=0,
            max_concurrent_runs=1,
            runs_per_day=2,
        )
        _task(db, tenant_id=101, user_id=7, status="running")

        with pytest.raises(quota.AgentTaskQuotaExceeded) as exc:
            quota.admit_run(db, tenant_id=101, user_id=7)
        assert exc.value.reason == "concurrent"

        row = db.scalar(
            select(AgentTask).where(AgentTask.tenant_id == 101)
        )
        row.status = TASK_STATUS_COMPLETED
        db.commit()

        first = quota.admit_run(db, tenant_id=101, user_id=7)
        assert first.source == "tenant"
        second = quota.admit_run(db, tenant_id=101, user_id=7)
        assert second.max_concurrent_runs == 1

        with pytest.raises(quota.AgentTaskQuotaExceeded) as exc:
            quota.admit_run(db, tenant_id=101, user_id=7)
        assert exc.value.reason == "runs_per_day"

        usage = quota.usage_snapshot(db, tenant_id=101, user_id=7)
        assert usage is not None
        assert usage["runs_started"] == 2


def test_quota_minute_limit_and_user_override():
    Session = _session_factory()
    with Session() as db:
        quota.upsert_policy(
            db, tenant_id=102, user_id=0, runs_per_day=100
        )
        quota.upsert_policy(
            db, tenant_id=102, user_id=8, runs_per_day=1, max_creates_per_minute=1
        )

        policy = quota.resolve_policy(db, tenant_id=102, user_id=8)
        assert policy.source == "user"
        assert policy.runs_per_day == 1

        quota.admit_run(db, tenant_id=102, user_id=8)
        with pytest.raises(quota.AgentTaskQuotaExceeded) as exc:
            quota.admit_run(db, tenant_id=102, user_id=8)
        assert exc.value.reason in ("runs_per_day", "creates_per_minute")
        assert exc.value.retry_after >= 1


def test_quota_tokens_are_counted_once(monkeypatch):
    Session = _session_factory()
    monkeypatch.setattr(quota, "SessionLocal", Session)
    with Session() as db:
        quota.upsert_policy(db, tenant_id=103, user_id=0, tokens_per_day=100)
        task = _task(db, tenant_id=103, user_id=9, status="queued")
        agent_task_service.mark_running(
            db, task.id, run_id="run-quota-1", session_id="sid-1"
        )
        agent_task_service.finalize(
            db,
            task.id,
            status=TASK_STATUS_COMPLETED,
            result="完成",
            usage={"total_tokens": 60},
        )
        # 重复 finalize 不能重复记账
        agent_task_service.finalize(
            db,
            task.id,
            status=TASK_STATUS_COMPLETED,
            result="完成",
            usage={"total_tokens": 60},
        )

        usage = quota.usage_snapshot(db, tenant_id=103, user_id=9)
        assert usage is not None
        assert usage["tokens_used"] == 60

        quota.add_tokens(tenant_id=103, user_id=10, tokens=120)
        with pytest.raises(quota.AgentTaskQuotaExceeded) as exc:
            quota.admit_run(db, tenant_id=103, user_id=10)
        assert exc.value.reason == "tokens_per_day"


def test_quota_refund_returns_reserved_run():
    Session = _session_factory()
    with Session() as db:
        quota.upsert_policy(db, tenant_id=104, user_id=0, runs_per_day=5)
        quota.admit_run(db, tenant_id=104, user_id=11)
        before = quota.usage_snapshot(db, tenant_id=104, user_id=11)
        assert before is not None and before["runs_started"] == 1

        quota.refund_run(db, tenant_id=104, user_id=11)
        after = quota.usage_snapshot(db, tenant_id=104, user_id=11)
        assert after is not None
        assert after["runs_started"] == 0
        assert after["minute_count"] == 0


def test_audit_redacts_and_dedupes():
    Session = _session_factory()
    with Session() as db:
        assert audit.record_audit(
            db,
            tenant_id=201,
            user_id=7,
            task_id=1,
            event_type="tool.call",
            tool_name="shell",
            args={
                "cmd": "ls",
                "api_key": "super-secret",
                "nested": {"token": "abc", "text": "x" * 2000},
            },
            dedupe_key="audit-dedupe-1",
        )
        assert not audit.record_audit(
            db,
            tenant_id=201,
            user_id=7,
            task_id=1,
            event_type="tool.call",
            tool_name="shell",
            args={"cmd": "ls"},
            dedupe_key="audit-dedupe-1",
        )
        rows = list(db.scalars(select(AgentTaskAuditLog)).all())
        assert len(rows) == 1
        payload = json.loads(rows[0].args_json)
        assert payload["api_key"] == "***"
        assert payload["nested"]["token"] == "***"
        assert "super-secret" not in rows[0].args_json
        assert len(payload["nested"]["text"]) <= 801


def test_watcher_writes_tool_and_finish_audit(monkeypatch):
    Session = _session_factory()
    monkeypatch.setattr(agent_task_service, "SessionLocal", Session)

    with Session() as db:
        task, _ = agent_task_service.create_task(
            db,
            tenant_id=202,
            user_id=7,
            input_text="执行命令",
            client_request_id=None,
            target=TARGET,
        )
        task_id = task.id

    events = [
        (
            1,
            "tool.call",
            {"call_id": "c1", "name": "shell", "args": {"cmd": "ls", "token": "x"}},
        ),
        (
            2,
            "tool.result",
            {"call_id": "c1", "result_preview": '{"ok": true}', "duration_ms": 5},
        ),
        (3, "run.completed", {"output": "完成"}),
    ]
    body = "".join(
        f"id: {seq}\nevent: {event}\n"
        f"data: {json.dumps({'seq': seq, 'type': event, 'data': data}, ensure_ascii=False)}\n\n"
        for seq, event, data in events
    ).encode("utf-8")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=body
        )

    monkeypatch.setattr(
        agent_task_service,
        "make_client",
        lambda target, timeout=30.0: httpx.AsyncClient(
            base_url=target.base_url,
            transport=httpx.MockTransport(handler),
            timeout=timeout,
        ),
    )
    asyncio.run(agent_task_service._watch_run(task_id, TARGET, "run-audit-1"))

    with Session() as db:
        rows = list(
            db.scalars(
                select(AgentTaskAuditLog)
                .where(AgentTaskAuditLog.task_id == task_id)
                .order_by(AgentTaskAuditLog.id.asc())
            ).all()
        )
        types = [row.event_type for row in rows]
        assert "tool.call" in types
        assert "tool.result" in types
        assert "task.finish" in types
        tool_call = next(row for row in rows if row.event_type == "tool.call")
        assert tool_call.tool_name == "shell"
        assert "token" in tool_call.args_json
        assert '"token": "***"' in tool_call.args_json


def test_task_create_returns_429_when_minute_quota_exceeded(monkeypatch):
    Session = _session_factory()
    user = SimpleNamespace(id=7, username="alice", is_active=True)
    ctx = SimpleNamespace(tenant_id=1, user_id=7)

    with Session() as db:
        quota.upsert_policy(
            db, tenant_id=1, user_id=0, max_creates_per_minute=1
        )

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

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            202, json={"run_id": "run-1", "session_id": "sid-1"}
        )

    transport = httpx.MockTransport(handler)

    async def ready(_target):
        return True

    monkeypatch.setattr(settings, "AGENT_TASK_ENABLED", True)
    monkeypatch.setattr(settings, "AGENT_TASK_QUOTA_ENABLED", True)
    from app.services import agent_engine_registry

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
    monkeypatch.setattr(
        agent_task_service, "start_watcher", lambda *args, **kwargs: None
    )

    client = TestClient(app)
    first = client.post(
        "/agent-tasks",
        json={"input": "第一个任务", "client_request_id": "gov-1"},
    )
    assert first.status_code == 201, first.text

    second = client.post(
        "/agent-tasks",
        json={"input": "第二个任务", "client_request_id": "gov-2"},
    )
    assert second.status_code == 429
    assert "每分钟最多创建" in second.json()["detail"]
    assert second.headers["x-agent-task-quota-reason"] == "creates_per_minute"


def test_admin_quota_and_audit_api(monkeypatch):
    Session = _session_factory()

    def override_db():
        db = Session()
        try:
            yield db
        finally:
            db.close()

    ctx = SimpleNamespace(tenant_id=1, user_id=7)
    app = FastAPI()
    app.include_router(agent_task_admin.router)
    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[require_org_admin] = lambda: ctx

    with Session() as db:
        audit.record_audit(
            db,
            tenant_id=1,
            user_id=7,
            task_id=99,
            event_type="task.create",
            action="create",
        )
        audit.record_audit(
            db,
            tenant_id=2,
            user_id=7,
            task_id=100,
            event_type="task.create",
            action="create",
        )

    client = TestClient(app)
    updated = client.put(
        "/agent-task-admin/quota",
        json={
            "max_concurrent_runs": 2,
            "runs_per_day": 20,
            "tokens_per_day": 10000,
            "max_creates_per_minute": 5,
            "enabled": True,
        },
    )
    assert updated.status_code == 200
    assert updated.json()["user_id"] == 0

    policy = client.get("/agent-task-admin/quota?user_id=7")
    assert policy.status_code == 200
    assert policy.json()["policy"]["max_concurrent_runs"] == 2
    assert policy.json()["policy"]["source"] == "tenant"

    listed = client.get("/agent-task-admin/audit?event_type=task.create")
    assert listed.status_code == 200
    body = listed.json()
    assert body["total"] == 1
    assert body["items"][0]["tenant_id"] == 1
