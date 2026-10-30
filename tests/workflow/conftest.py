"""工作流引擎测试共享工具。"""
from typing import Any

import pytest

from app.core.workflow_engine import GraphEngine, WorkflowEvent, parse_graph
from app.core.workflow_engine.engine import RunResult


@pytest.fixture(autouse=True)
def _local_code_execution_for_unit_tests(monkeypatch):
    """单元测试不要求 OpenSandbox 服务；code 节点默认 opensandbox，测试里显式用本地实现。"""
    from app.core.config import settings

    monkeypatch.setattr(settings, "CODE_EXECUTION_BACKEND", "local")


def make_node(
    node_id: str,
    node_type: str,
    data: dict[str, Any] | None = None,
    title: str | None = None,
    x: float = 0,
    y: float = 0,
) -> dict[str, Any]:
    return {
        "id": node_id,
        "type": node_type,
        "title": title or node_id,
        "position": {"x": x, "y": y},
        "data": data or {},
    }


def make_edge(source: str, target: str, handle: str | None = None, edge_id: str | None = None) -> dict[str, Any]:
    edge = {"id": edge_id or f"e_{source}_{target}_{handle or ''}", "source": source, "target": target}
    if handle is not None:
        edge["sourceHandle"] = handle
    return edge


def make_dsl(nodes: list[dict[str, Any]], edges: list[dict[str, Any]]) -> dict[str, Any]:
    return {"version": "1.0", "nodes": nodes, "edges": edges, "features": {}}


class EventCollector:
    """收集引擎事件，便于断言。"""

    def __init__(self) -> None:
        self.events: list[WorkflowEvent] = []

    def __call__(self, event: WorkflowEvent) -> None:
        self.events.append(event)

    def by_type(self, event_type: str) -> list[WorkflowEvent]:
        return [e for e in self.events if e.type == event_type]

    def node_ids_of(self, event_type: str) -> list[str]:
        return [e.payload.get("node_id") for e in self.by_type(event_type)]


async def run_graph(
    dsl: dict[str, Any],
    inputs: dict[str, Any] | None = None,
    *,
    stream: bool = False,
) -> tuple[RunResult, EventCollector]:
    collector = EventCollector()
    engine = GraphEngine(
        parse_graph(dsl),
        inputs,
        on_event=collector,
        stream=stream,
        run_id="test-run",
    )
    result = await engine.run()
    return result, collector


def python_code(body: str) -> dict[str, Any]:
    """构造 main(variables) 返回 dict 的 Python 代码节点 data。"""
    return {
        "language": "python3",
        "code": "def main(variables):\n" + "\n".join("    " + line for line in body.splitlines()) + "\n",
    }


@pytest.fixture
def no_private_guard(monkeypatch):
    """放行 SSRF 防护（仅在 MockTransport 测试中使用，不发起真实网络请求）。"""
    from app.core.config import settings

    monkeypatch.setattr(settings, "URL_ALLOW_PRIVATE_HOSTS", True)


# ============================================================
# API 集成测试环境：SQLite 内存库 + 鉴权/DB 依赖覆写
# ============================================================
import threading
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.deps import get_current_active_user, get_db
from app.api.v1.endpoints import workflow_apps as workflow_apps_router
from app.api.v1.endpoints import workflow_app_channels as workflow_app_channels_router
from app.api.v1.endpoints import workflow_app_dingtalk as workflow_app_dingtalk_router
from app.api.v1.endpoints import workflow_app_feishu as workflow_app_feishu_router
from app.api.v1.endpoints import workflow_app_credentials as workflow_app_credentials_router
from app.api.v1.endpoints import workflow_app_generic_channels as workflow_app_generic_channels_router
from app.api.v1.endpoints import workflow_app_public as workflow_app_public_router
from app.api.v1.endpoints import workflow_app_assets as workflow_app_assets_router
from app.api.v1.endpoints import maxkb_compat as maxkb_compat_router
from app.api.v1.endpoints import channel_webhooks as channel_webhooks_router
from app.api.v1.endpoints import workflow_copilot as workflow_copilot_router
from app.api.v1.endpoints import workflow_inputs as workflow_inputs_router
from app.api.v1.endpoints import workflows as workflows_router
from app.core.workflow_engine import runner as wf_runner
from app.db.base_class import Base
from app.models.tenant import Tenant, TenantMember
from app.models.user import User


class _AuthState:
    """当前请求的模拟登录用户（测试内手动切换）。"""

    user: User | None = None


def _make_api_env():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    TestingSession = sessionmaker(bind=engine, autocommit=False, autoflush=False, expire_on_commit=False)
    # 导入集中注册表，确保 wf_ 全部表建齐
    import app.models.base as _models_base  # noqa: F401

    Base.metadata.create_all(bind=engine)
    with TestingSession() as db:
        # 工作流租户 = 主系统组织（`Tenant.id`）。用户归属由 `users.tenant_id` 决定，
        # 组织内角色由 `tenant_members` 决定 —— 与主系统同一套（见 workflows.get_tenant_context）。
        # alice：组织1 / owner（平台超管，但**不**因此跨组织）；carol：组织1 / member；
        # bob：组织2 / admin（有管理权，用于验证跨组织仍 404）。
        db.add(Tenant(id=1, name="组织A"))
        db.add(Tenant(id=2, name="组织B"))
        db.add(User(id=1, username="alice", hashed_password="x", is_active=True,
                    is_superuser=True, tenant_id=1))
        db.add(User(id=2, username="bob", hashed_password="x", is_active=True,
                    is_superuser=False, tenant_id=2))
        db.add(User(id=3, username="carol", hashed_password="x", is_active=True,
                    is_superuser=False, tenant_id=1))
        db.add(TenantMember(tenant_id=1, user_id=1, role="owner"))
        db.add(TenantMember(tenant_id=2, user_id=2, role="admin"))
        db.add(TenantMember(tenant_id=1, user_id=3, role="member"))
        db.commit()

    def override_get_db():
        db = TestingSession()
        try:
            yield db
        finally:
            db.close()

    def override_user():
        assert _AuthState.user is not None, "测试未设置登录用户"
        return _AuthState.user

    app = FastAPI()
    app.include_router(workflow_inputs_router.router)
    app.include_router(workflow_copilot_router.router)
    app.include_router(workflow_app_channels_router.router)
    app.include_router(workflow_app_dingtalk_router.router)
    app.include_router(workflow_app_feishu_router.router)
    app.include_router(workflow_app_credentials_router.router)
    app.include_router(workflow_app_generic_channels_router.router)
    app.include_router(channel_webhooks_router.router)
    app.include_router(workflow_apps_router.router)
    app.include_router(workflow_app_public_router.router)
    app.include_router(workflow_app_assets_router.router)
    app.include_router(maxkb_compat_router.router)
    app.include_router(workflows_router.router)
    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_active_user] = override_user

    return SimpleNamespace(
        client=TestClient(app),
        session_factory=TestingSession,
        auth=_AuthState,
        lock=threading.Lock(),
    )


@pytest.fixture
def api_env(monkeypatch):
    """独立 SQLite 环境；runner 的持久化会话工厂替换为测试库。"""
    env = _make_api_env()
    monkeypatch.setattr(wf_runner, "SessionLocal", env.session_factory)
    env.auth.user = None
    return env


@pytest.fixture
def alice_env(api_env):
    """alice（id=1）登录态。多用户测试请直接用 api_env + login_as 切换。"""
    login_as(api_env, 1)
    return api_env


def login_as(env, user_id: int) -> None:
    db = env.session_factory()
    try:
        env.auth.user = db.get(User, user_id)
    finally:
        db.close()


LINEAR_GRAPH = {
    "version": "1.0",
    "nodes": [
        {"id": "start_1", "type": "start", "title": "开始", "position": {"x": 0, "y": 0},
         "data": {"variables": [{"name": "q", "type": "string", "required": True}]}},
        {"id": "code_1", "type": "code", "title": "处理", "position": {"x": 200, "y": 0},
         "data": {
             "language": "python3",
             "code": "def main(variables):\n    return {'v': '处理：' + variables['q']}\n",
             "variables": [{"name": "q", "value": "{{#start_1.q#}}"}],
             "outputs": [{"name": "v", "type": "string", "description": "处理结果"}],
         }},
        {"id": "end_1", "type": "end", "title": "结束", "position": {"x": 400, "y": 0},
         "data": {"outputs": [{"name": "result", "value": "{{#code_1.v#}}"}]}},
    ],
    "edges": [
        {"id": "e1", "source": "start_1", "target": "code_1"},
        {"id": "e2", "source": "code_1", "target": "end_1"},
    ],
    "features": {},
}
