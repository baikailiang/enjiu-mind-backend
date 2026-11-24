"""Team P1：可组队 Agent 目录的校验。"""

from __future__ import annotations

import asyncio
import json

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db.base_class import Base
from app.models.agent_definition import AgentDefinition  # noqa: F401
from app.core.workflow_engine.executors.llm import LlmConfig
from app.services import agent_definition_service, team_router_service
from app.services import team_agent_catalog as catalog


def _session():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(bind=engine)
    return sessionmaker(bind=engine)()


def test_lists_published_team_agents():
    items = catalog.list_team_agents()
    assert {item["id"] for item in items} == {
        "industry-analyst",
        "program-builder",
        "student-growth",
    }
    assert all(item["name"] and item["description"] for item in items)
    assert all("write_scopes" in item and "tools" in item for item in items)
    industry = next(item for item in items if item["id"] == "industry-analyst")
    assert industry["write_scopes"] == ["research/"]


def test_resolve_deduplicates_and_rejects_unknown():
    selected = catalog.resolve_team_agents(
        ["industry-analyst", "industry-analyst", "program-builder"]
    )
    assert [item["id"] for item in selected] == ["industry-analyst", "program-builder"]

    with pytest.raises(ValueError, match="不可加入团队"):
        catalog.resolve_team_agents(["not-exist"])
    with pytest.raises(ValueError, match="至少选择"):
        catalog.resolve_team_agents([])


def test_team_config_contains_selected_personas(monkeypatch):
    from app.api.v1.endpoints.agent_tasks import _team_config
    from app.core.config import settings

    db = _session()
    agent_definition_service.ensure_seed(db, 1)
    cfg = _team_config(db, 1, ["industry-analyst", "program-builder"])
    assert cfg["enabled"] is True
    assert cfg["lead_id"] == "team-lead"
    assert [m["id"] for m in cfg["members"]] == ["industry-analyst", "program-builder"]
    assert all(m["persona"] for m in cfg["members"])
    assert cfg["members"][0]["write_scopes"] == ["research/"]
    assert cfg["members"][0]["tools"]
    assert cfg["members"][0]["output_contract"]["format"] == "markdown"
    db.close()

    monkeypatch.setattr(settings, "AGENT_TEAM_ENGINE_URL", "http://team.test:9004")
    monkeypatch.setattr(settings, "AGENT_TEAM_ENGINE_TOKEN", "team-token")
    from app.api.v1.endpoints.agent_tasks import _team_target_or_503

    target = _team_target_or_503()
    assert target.base_url == "http://team.test:9004"
    assert target.token == "team-token"
    assert target.agent_id == "team-agent"


def test_semantic_router_uses_model_choice(monkeypatch):
    db = _session()
    agent_definition_service.ensure_seed(db, 1)
    team_router_service._cache.clear()

    async def fake_chat(llm, messages, **kwargs):
        return (
            json.dumps({
                "use_team": True,
                "members": ["industry-analyst", "program-builder"],
                "reason": "需要产业研究与专业建设协作",
                "confidence": 0.9,
            }),
            None,
            "stop",
        )

    monkeypatch.setattr(team_router_service, "chat_completion", fake_chat)
    llm = LlmConfig(
        provider="deepseek", model="x", api_base="http://x", api_key="k"
    )
    decision = asyncio.run(team_router_service.decide_team(
        db, 1, "一个复杂任务", llm
    ))
    assert decision is not None
    assert decision["member_ids"] == ["industry-analyst", "program-builder"]
    assert "协作" in decision["reason"]
    db.close()


def test_semantic_router_returns_none_when_model_says_single(monkeypatch):
    db = _session()
    agent_definition_service.ensure_seed(db, 1)
    team_router_service._cache.clear()

    async def fake_chat(llm, messages, **kwargs):
        return (
            json.dumps({"use_team": False, "members": [], "reason": "简单任务"}),
            None,
            "stop",
        )

    monkeypatch.setattr(team_router_service, "chat_completion", fake_chat)
    llm = LlmConfig(
        provider="deepseek", model="x", api_base="http://x", api_key="k"
    )
    assert asyncio.run(team_router_service.decide_team(
        db, 1, "简单任务", llm
    )) is None
    db.close()


def test_definition_crud_publish_and_resolve():
    db = _session()
    agent_definition_service.ensure_seed(db, 1)
    row = agent_definition_service.create_definition(db, 1, 7, {
        "slug": "course-analyst",
        "name": "课程分析 Agent",
        "role": "课程评估",
        "description": "分析课程矩阵",
        "system_prompt": "你是课程分析顾问。",
        "tools": ["kb_search", "str_replace_editor"],
        "write_scopes": ["courses/"],
    })
    assert row.status == "draft"
    agent_definition_service.publish_definition(db, row, 7)
    members = agent_definition_service.resolve_team_members(
        db, 1, ["industry-analyst", "course-analyst"]
    )
    assert [item["id"] for item in members] == ["industry-analyst", "course-analyst"]
    agent_definition_service.disable_definition(db, row, 7)
    with pytest.raises(ValueError, match="不可加入团队"):
        agent_definition_service.resolve_team_members(db, 1, ["course-analyst"])
    db.close()


def test_team_config_rejects_overlapping_write_scopes():
    from app.api.v1.endpoints.agent_tasks import _team_config
    from fastapi import HTTPException

    db = _session()
    agent_definition_service.ensure_seed(db, 1)
    first = agent_definition_service.create_definition(db, 1, 7, {
        "slug": "writer-a",
        "name": "写手 A",
        "system_prompt": "你是写手。",
        "tools": ["str_replace_editor"],
        "write_scopes": ["research/"],
    })
    second = agent_definition_service.create_definition(db, 1, 7, {
        "slug": "writer-b",
        "name": "写手 B",
        "system_prompt": "你是写手。",
        "tools": ["str_replace_editor"],
        "write_scopes": ["research/industry/"],
    })
    agent_definition_service.publish_definition(db, first, 7)
    agent_definition_service.publish_definition(db, second, 7)
    with pytest.raises(HTTPException) as exc:
        _team_config(db, 1, ["writer-a", "writer-b"])
    assert exc.value.status_code == 400
    assert "写入范围重叠" in exc.value.detail
    db.close()
