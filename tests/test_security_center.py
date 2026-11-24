"""安全中心 P0：风险计算、待审批范围与只读总览。"""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.deps import get_permission_context
from app.core.config import settings
from app.db.base_class import Base
from app.db.session import get_db
from app.main import app
from app.models.agent_definition import AGENT_STATUS_PUBLISHED, AgentDefinition
from app.models.agent_task import TASK_STATUS_RUNNING, AgentTask
from app.models.tenant import Tenant
from app.services import security_center_service as svc
from app.services.permission_service import PermissionContext


@pytest.fixture()
def db():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    import app.models.base as _models_base  # noqa: F401

    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(bind=engine, autocommit=False, autoflush=False,
                           expire_on_commit=False)
    session = Session()
    session.add(Tenant(id=1, name="租户一"))
    session.add(AgentDefinition(
        tenant_id=1, slug="industry-analyst", name="产业分析", role="研究",
        description="", category="", system_prompt="",
        tools_json=json.dumps(["bash", "web_search"]),
        write_scopes_json=json.dumps(["."]),
        output_contract_json="{}", status=AGENT_STATUS_PUBLISHED,
    ))
    session.add(AgentDefinition(
        tenant_id=1, slug="student-growth", name="学生成长", role="陪伴",
        description="", category="", system_prompt="",
        tools_json=json.dumps(["kb_search"]),
        write_scopes_json="[]", output_contract_json="{}",
        status=AGENT_STATUS_PUBLISHED,
    ))
    session.add(AgentTask(
        tenant_id=1, user_id=1, title="季度数据整理", input_text="整理季度数据",
        status=TASK_STATUS_RUNNING,
        pending_input_json=json.dumps({
            "kind": "approval", "title": "导出报表", "summary": "导出 Excel",
            "risk": "high", "scope": "/workspace",
            "command": "python data_export.py", "rollback": "删除生成文件",
            "timeout_s": 300,
        }, ensure_ascii=False),
    ))
    session.add(AgentTask(
        tenant_id=1, user_id=2, title="访问外部 API", input_text="调用外部接口",
        status=TASK_STATUS_RUNNING,
        pending_input_json=json.dumps({
            "kind": "ask", "title": "确认接口地址", "summary": "选择环境",
        }, ensure_ascii=False),
    ))
    session.commit()
    try:
        yield session
    finally:
        session.close()


def _ctx(user_id: int = 1, *, role: str | None = "admin",
         superuser: bool = False) -> PermissionContext:
    return PermissionContext(user_id=user_id, tenant_id=1, tenant_role=role,
                             is_superuser=superuser)


def test_agent_risk_levels(db):
    agents = {item["slug"]: item for item in svc.list_agent_risks(db, 1)}
    assert agents["industry-analyst"]["risk"] == "high"
    assert any("Shell" in reason for reason in agents["industry-analyst"]["reasons"])
    assert agents["student-growth"]["risk"] == "low"
    assert agents["industry-analyst"]["protected"] is True


def test_approvals_scope_and_can_respond(db):
    own = svc.list_approvals(db, _ctx(1, role="member"))
    assert [item["task_id"] for item in own] == [1]
    assert own[0]["can_respond"] is True

    admin = svc.list_approvals(db, _ctx(2))
    assert {item["task_id"] for item in admin} == {1, 2}
    by_id = {item["task_id"]: item for item in admin}
    assert by_id[1]["can_respond"] is False  # 管理员可见，但不能替发起人审批
    assert by_id[2]["kind"] == "ask"


@pytest.mark.asyncio
async def test_overview_counts(db, monkeypatch):
    monkeypatch.setattr(settings, "AGENT_ENGINE_URL", "")
    monkeypatch.setattr(settings, "AGENT_TASK_ENGINE_URL", "")
    monkeypatch.setattr(settings, "AGENT_TEAM_ENGINE_URL", "")
    payload = await svc.overview(db, _ctx(1))
    assert payload["agents"]["total"] == 2
    assert payload["agents"]["protected"] == 2
    assert payload["agents"]["high"] == 1
    assert payload["approvals"]["pending"] == 2
    assert payload["sandbox"]["active"] is False
    assert {engine["label"] for engine in payload["engines"]} == {
        "文档引擎", "任务引擎", "团队引擎",
    }


def test_security_endpoints(db):
    def _override_db():
        yield db

    def _override_ctx():
        return _ctx(1)

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_permission_context] = _override_ctx
    client = TestClient(app)
    try:
        agents = client.get("/api/v1/security/agents")
        assert agents.status_code == 200
        assert len(agents.json()["agents"]) == 2

        approvals = client.get("/api/v1/security/approvals")
        assert approvals.status_code == 200
        by_task = {item["task_id"]: item for item in approvals.json()["items"]}
        assert by_task[1]["can_respond"] is True
    finally:
        client.close()
        app.dependency_overrides.clear()