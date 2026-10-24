"""运行正文（inputs/outputs/节点正文）的数据权限回归测试。"""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.models.knowledge import KnowledgeBase
from app.models.workflow import WfWorkflowRun
from app.models.workflow_input_asset import WfInputAsset
from app.services import permission_service
from app.services import workflow_run_access as access
from tests.workflow.conftest import LINEAR_GRAPH, login_as


def _ctx(user_id: int, *, tenant_id: int = 1, superuser: bool = False, scopes=()):
    return permission_service.PermissionContext(
        user_id=user_id,
        tenant_id=tenant_id,
        is_superuser=superuser,
        org_scopes=frozenset(scopes),
        tenant_role="member",
    )


@pytest.fixture()
def db_env():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Session = sessionmaker(bind=engine, expire_on_commit=False)
    import app.models.base  # noqa: F401

    from app.db.base_class import Base

    Base.metadata.create_all(bind=engine)
    with Session() as db:
        db.add(
            KnowledgeBase(
                id=101,
                name="公开库",
                description="",
                tenant_id=1,
                visibility="PUBLIC_TENANT",
                owner_id=11,
            )
        )
        db.add(
            KnowledgeBase(
                id=102,
                name="私有库",
                description="",
                tenant_id=1,
                visibility="PRIVATE",
                owner_id=11,
            )
        )
        db.add(
            KnowledgeBase(
                id=103,
                name="班级库",
                description="",
                tenant_id=1,
                visibility="SCOPE",
                scope_id=5,
                owner_id=11,
            )
        )
        db.add(
            WfInputAsset(
                id=7,
                tenant_id=1,
                workflow_id=1,
                uploader_id=11,
                kind="document",
                original_name="a.txt",
                content_type="text/plain",
                size_bytes=1,
                sha256="x",
                storage_key="run-payload-test-7",
                expires_at=datetime.now() + timedelta(hours=1),
            )
        )
        db.add(
            WfInputAsset(
                id=8,
                tenant_id=1,
                workflow_id=1,
                uploader_id=12,
                kind="document",
                original_name="b.txt",
                content_type="text/plain",
                size_bytes=1,
                sha256="y",
                storage_key="run-payload-test-8",
                expires_at=datetime.now() + timedelta(hours=1),
            )
        )
        db.commit()
    return Session


def test_db_create_run_persists_payload_scope(db_env, monkeypatch):
    from app.core.workflow_engine import runner

    monkeypatch.setattr(runner, "SessionLocal", db_env)
    scope = {"version": 1, "kb_ids": [15], "asset_ids": [], "unknown": False}
    run_id = runner._db_create_run(
        1, 1, 11, "draft", "debug", {"q": "x"}, 1, None, scope
    )
    with db_env() as db:
        run = db.get(WfWorkflowRun, run_id)
        assert run is not None
        assert run.payload_scope_json == scope
        assert run.created_by == 11


def _run(**kwargs) -> WfWorkflowRun:
    values = {
        "tenant_id": 1,
        "workflow_id": 1,
        "created_by": 11,
        "status": "succeeded",
        "trigger": "debug",
        "source": "draft",
        "elapsed_time": 0.0,
        "node_count": 0,
        "inputs": {"secret": "payload"},
        "outputs": {"secret": "payload"},
        "payload_scope_json": {
            "version": 1,
            "kb_ids": [],
            "asset_ids": [],
            "unknown": False,
        },
    }
    values.update(kwargs)
    return WfWorkflowRun(**values)


def test_collect_payload_scope_scans_kb_subgraphs_and_files():
    graph = {
        "version": "1.0",
        "nodes": [
            {"id": "kb_1", "type": "knowledge_retrieval", "data": {"kb_id": 15}},
            {
                "id": "loop_1",
                "type": "iteration",
                "data": {
                    "subgraph": {
                        "nodes": [
                            {
                                "id": "kb_2",
                                "type": "knowledge_retrieval",
                                "data": {"kb_id": "16"},
                            }
                        ]
                    }
                },
            },
        ],
        "edges": [],
        "features": {},
    }
    scope = access.collect_payload_scope(
        graph,
        {"doc": {"asset_id": 7, "kind": "document", "ref": "asset://7"}},
    )
    assert scope["kb_ids"] == [15, 16]
    assert scope["asset_ids"] == [7]
    assert scope["unknown"] is False


@pytest.mark.asyncio
async def test_no_controlled_source_payload_is_tenant_visible(db_env):
    with db_env() as db:
        run = _run()
        db.add(run)
        db.commit()
        assert access.can_view_run_payload(db, run, _ctx(12)) is True


def test_private_kb_requires_current_visibility_for_other_viewers(db_env):
    with db_env() as db:
        run = _run(
            payload_scope_json={
                "version": 1,
                "kb_ids": [102],
                "asset_ids": [],
                "unknown": False,
            }
        )
        db.add(run)
        db.commit()
        # 触发人始终可以看正文；同租户其他人需要当前仍能读这个私有库。
        assert access.can_view_run_payload(db, run, _ctx(11)) is True
        assert access.can_view_run_payload(db, run, _ctx(12)) is False
        assert access.can_view_run_payload(db, run, _ctx(19, superuser=True)) is True


def test_scope_kb_requires_org_key_for_other_viewers(db_env):
    with db_env() as db:
        run = _run(
            payload_scope_json={
                "version": 1,
                "kb_ids": [103],
                "asset_ids": [],
                "unknown": False,
            }
        )
        db.add(run)
        db.commit()
        assert access.can_view_run_payload(db, run, _ctx(12, scopes=(5,))) is True
        assert access.can_view_run_payload(db, run, _ctx(12)) is False


def test_uploaded_asset_requires_uploader_for_other_viewers(db_env):
    with db_env() as db:
        run = _run(
            payload_scope_json={
                "version": 1,
                "kb_ids": [],
                "asset_ids": [7],
                "unknown": False,
            }
        )
        db.add(run)
        db.commit()
        assert access.can_view_run_payload(db, run, _ctx(11)) is True
        assert access.can_view_run_payload(db, run, _ctx(12)) is False
        assert access.can_view_run_payload(db, run, _ctx(19, superuser=True)) is True


def test_uploaded_asset_uploader_can_view_other_viewers_payload(db_env):
    with db_env() as db:
        run = _run(
            payload_scope_json={
                "version": 1,
                "kb_ids": [],
                "asset_ids": [8],
                "unknown": False,
            }
        )
        db.add(run)
        db.commit()
        assert access.can_view_run_payload(db, run, _ctx(12)) is True
        assert access.can_view_run_payload(db, run, _ctx(13)) is False


def test_unknown_scope_is_conservative(db_env):
    with db_env() as db:
        run = _run(
            payload_scope_json={
                "version": 1,
                "kb_ids": [],
                "asset_ids": [],
                "unknown": True,
            }
        )
        db.add(run)
        db.commit()
        assert access.can_view_run_payload(db, run, _ctx(11)) is True
        assert access.can_view_run_payload(db, run, _ctx(12)) is False


def test_legacy_scope_is_conservative(db_env):
    with db_env() as db:
        run = _run(payload_scope_json=None)
        db.add(run)
        db.commit()
        assert access.can_view_run_payload(db, run, _ctx(11)) is True
        assert access.can_view_run_payload(db, run, _ctx(12)) is False
        assert access.can_view_run_payload(db, run, _ctx(19, superuser=True)) is True


def test_trigger_keeps_historical_payload_after_kb_visibility_changes(db_env):
    with db_env() as db:
        run = _run(
            created_by=12,
            payload_scope_json={
                "version": 1,
                "kb_ids": [102],
                "asset_ids": [],
                "unknown": False,
            },
        )
        db.add(run)
        db.commit()
        # 当前策略明确包含“触发人”；即使库后来不可见，仍保留自己的历史运行正文。
        assert access.can_view_run_payload(db, run, _ctx(12)) is True
        assert access.can_view_run_payload(db, run, _ctx(13)) is False


def test_run_detail_and_logs_are_gated_for_other_tenant_member(alice_env):
    env = alice_env
    with env.session_factory() as db:
        db.add(
            KnowledgeBase(
                id=201,
                name="私有库-API",
                description="",
                tenant_id=1,
                visibility="PRIVATE",
                owner_id=1,
            )
        )
        db.commit()
    wf = env.client.post(
        "/workflows", json={"name": "运行正文权限测试", "graph_dsl": LINEAR_GRAPH}
    ).json()
    with env.session_factory() as db:
        run = _run(
            tenant_id=1,
            workflow_id=wf["id"],
            created_by=1,
            inputs={"query": "来自运行输入的正文"},
            outputs={"answer": "来自运行输出的正文"},
            error_message="错误信息里可能夹带正文",
            payload_scope_json={
                "version": 1,
                "kb_ids": [201],
                "asset_ids": [],
                "unknown": False,
            },
        )
        db.add(run)
        db.commit()
        run_id = run.id

    login_as(env, 3)  # carol：同组织普通成员，不是该运行触发人
    detail = env.client.get(f"/workflows/{wf['id']}/runs/{run_id}")
    assert detail.status_code == 200
    body = detail.json()
    assert body["payload_visible"] is False
    assert body["created_by"] == 1
    assert body["inputs"] is None and body["outputs"] is None
    assert body["error_message"] is None
    logs = env.client.get(f"/workflows/{wf['id']}/runs/{run_id}/logs")
    assert logs.status_code == 403
    listed = env.client.get(f"/workflows/{wf['id']}/runs").json()["items"]
    assert listed[0]["payload_visible"] is False
    assert listed[0]["created_by"] == 1
    assert listed[0]["error_message"] is None

    login_as(env, 1)  # 触发人（同时也是超管）可看
    detail = env.client.get(f"/workflows/{wf['id']}/runs/{run_id}").json()
    assert detail["payload_visible"] is True
    assert detail["inputs"] == {"query": "来自运行输入的正文"}
    assert detail["outputs"] == {"answer": "来自运行输出的正文"}
    assert detail["error_message"] == "错误信息里可能夹带正文"
    logs = env.client.get(f"/workflows/{wf['id']}/runs/{run_id}/logs")
    assert logs.status_code == 200
