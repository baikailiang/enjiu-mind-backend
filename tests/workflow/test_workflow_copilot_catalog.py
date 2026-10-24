"""Copilot 资源目录：知识库按用户可见范围，技能/MCP 仍按租户。"""
from __future__ import annotations

from types import SimpleNamespace

from app.models.knowledge import KnowledgeBase
from app.services import workflow_copilot_service as service
from tests.workflow.conftest import alice_env


def _fake_model(db, model_type, *, tenant_id=None):
    return SimpleNamespace(
        name="测试模型",
        vendor="deepseek",
        model_name="deepseek-flash",
        api_base="https://api.deepseek.com/v1",
        api_key="test-key",
    )


def test_catalog_filters_kbs_by_current_user_visibility(alice_env, monkeypatch):
    monkeypatch.setattr(service, "SessionLocal", alice_env.session_factory)
    monkeypatch.setattr(service, "get_default_model", _fake_model)
    with alice_env.session_factory() as db:
        db.add_all(
            [
                KnowledgeBase(
                    id=301, name="公开库", description="", tenant_id=1,
                    visibility="PUBLIC_TENANT", owner_id=1,
                ),
                KnowledgeBase(
                    id=302, name="Alice私有库", description="", tenant_id=1,
                    visibility="PRIVATE", owner_id=1,
                ),
                KnowledgeBase(
                    id=303, name="Carol私有库", description="", tenant_id=1,
                    visibility="PRIVATE", owner_id=3,
                ),
                KnowledgeBase(
                    id=304, name="别家库", description="", tenant_id=2,
                    visibility="PUBLIC_TENANT", owner_id=2,
                ),
            ]
        )
        db.commit()

    carol = service._load_catalog(1, 3)  # 同组织成员
    assert carol.kb_ids == {301, 303}
    assert "Alice私有库" not in carol.resources_text
    assert "Carol私有库" in carol.resources_text

    alice = service._load_catalog(1, 1)  # 超管，本租户全可见
    assert alice.kb_ids == {301, 302, 303}

    bob = service._load_catalog(2, 2)  # 另一租户
    assert bob.kb_ids == {304}

    anonymous = service._load_catalog(1, None)
    assert anonymous.kb_ids == set()
