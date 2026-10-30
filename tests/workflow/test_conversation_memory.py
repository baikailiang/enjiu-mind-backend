"""工作流应用会话记忆：服务层 + LLM 节点注入 + 入口接入。"""
from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select

from app.channels import dingtalk_worker as worker
from app.core.workflow_engine.executors import llm as wf_llm
from app.models.workflow import WfWorkflowRun
from app.models.workflow_conversation import (
    WfAppConversation,
    WfAppConversationTurn,
)
from app.services import workflow_app_service as app_service
from app.services import workflow_conversation_service as conversation_service


def _llm_graph() -> dict:
    return {
        "version": "1.0",
        "nodes": [
            {
                "id": "start_1",
                "type": "start",
                "title": "开始",
                "position": {"x": 0, "y": 0},
                "data": {
                    "trigger": "user_input",
                    "variables": [
                        {"name": "query", "type": "string", "required": True}
                    ],
                },
            },
            {
                "id": "llm_1",
                "type": "llm",
                "title": "LLM",
                "position": {"x": 240, "y": 0},
                "data": {
                    "provider": "custom",
                    "model": "test-model",
                    "api_base": "https://example.com/v1",
                    "api_key": "test-key",
                    "system_prompt": "你是助手。",
                    "prompt": "{{#start_1.query#}}",
                    "temperature": 0.7,
                    "max_tokens": 256,
                    "timeout": 120,
                    "stream": False,
                },
            },
            {
                "id": "end_1",
                "type": "end",
                "title": "结束",
                "position": {"x": 480, "y": 0},
                "data": {
                    "outputs": [{"name": "result", "value": "{{#llm_1.text#}}"}]
                },
            },
        ],
        "edges": [
            {"id": "e1", "source": "start_1", "target": "llm_1"},
            {"id": "e2", "source": "llm_1", "target": "end_1"},
        ],
        "features": {},
    }


def _publish(client, workflow_id: int) -> None:
    res = client.post(f"/workflows/{workflow_id}/publish", json={"note": "test"})
    assert res.status_code == 200, res.text


def _make_app(client, *, name: str = "会话记忆应用", graph: dict | None = None) -> dict:
    wf = client.post(
        "/workflows", json={"name": name, "graph_dsl": graph or _llm_graph()}
    ).json()
    _publish(client, wf["id"])
    return client.post("/apps", json={"workflow_id": wf["id"], "name": name}).json()


@pytest.fixture
def fake_llm(monkeypatch):
    captured: list[list[dict]] = []

    async def fake_chat(cfg, messages, **kwargs):
        captured.append([dict(message) for message in messages])
        return "回答", wf_llm.TokenUsage(), "stop"

    monkeypatch.setattr(wf_llm, "chat_completion", fake_chat)
    monkeypatch.setattr(
        wf_llm,
        "resolve_llm_config",
        lambda **kwargs: wf_llm.LlmConfig(
            provider="custom",
            model="test-model",
            api_base="https://example.com/v1",
            api_key="test-key",
        ),
    )
    return captured


def test_conversation_service_load_trim_and_idempotency(alice_env):
    with alice_env.session_factory() as db:
        conversation = conversation_service.get_or_create_conversation(
            db,
            tenant_id=1,
            app_id=1,
            workflow_id=1,
            channel=conversation_service.CHANNEL_APP,
            external_key=conversation_service.make_external_key("unit", 1),
            user_id=1,
        )
        same = conversation_service.get_or_create_conversation(
            db,
            tenant_id=1,
            app_id=1,
            workflow_id=1,
            channel=conversation_service.CHANNEL_APP,
            external_key=conversation_service.make_external_key("unit", 1),
            user_id=1,
        )
        assert same.id == conversation.id

        for index in range(1, 4):
            conversation_service.record_turn_for_run(
                db,
                conversation_id=conversation.id,
                run_id=1000 + index,
                user_content=f"问题{index}",
                assistant_content=f"回答{index}",
            )
        # 重复 run_id 不会重复写
        conversation_service.record_turn_for_run(
            db,
            conversation_id=conversation.id,
            run_id=1003,
            user_content="问题3",
            assistant_content="回答3",
        )
        # 失败轮次不进入历史
        conversation_service.record_turn_for_run(
            db,
            conversation_id=conversation.id,
            run_id=2000,
            user_content="失败问题",
            assistant_content="失败回答",
            status="failed",
        )

        history = conversation_service.load_history(db, conversation.id, max_turns=2)
        assert history == [
            {"role": "user", "content": "问题2"},
            {"role": "assistant", "content": "回答2"},
            {"role": "user", "content": "问题3"},
            {"role": "assistant", "content": "回答3"},
        ]
        assert (
            db.scalar(
                select(func.count())
                .select_from(WfAppConversationTurn)
                .where(WfAppConversationTurn.conversation_id == conversation.id)
            )
            == 4
        )


def test_app_run_carries_history(alice_env, monkeypatch, fake_llm):
    monkeypatch.setattr(app_service, "SessionLocal", alice_env.session_factory)
    client = alice_env.client
    app = _make_app(client)

    first = client.post(
        f"/apps/{app['slug']}/run", json={"inputs": {"query": "第一问"}}
    )
    assert first.status_code == 200, first.text
    assert first.json()["outputs"] == {"result": "回答"}

    second = client.post(
        f"/apps/{app['slug']}/run", json={"inputs": {"query": "第二问"}}
    )
    assert second.status_code == 200, second.text

    assert fake_llm == [
        [
            {"role": "system", "content": "你是助手。"},
            {"role": "user", "content": "第一问"},
        ],
        [
            {"role": "system", "content": "你是助手。"},
            {"role": "user", "content": "第一问"},
            {"role": "assistant", "content": "回答"},
            {"role": "user", "content": "第二问"},
        ],
    ]
    with alice_env.session_factory() as db:
        conversation = db.scalar(select(WfAppConversation))
        assert conversation is not None
        turns = list(
            db.scalars(
                select(WfAppConversationTurn).order_by(WfAppConversationTurn.id)
            ).all()
        )
        assert [turn.user_content for turn in turns] == ["第一问", "第二问"]
        run = db.scalar(
            select(WfWorkflowRun).order_by(WfWorkflowRun.id.desc())
        )
        assert run is not None
        assert run.conversation_id == conversation.id


def test_app_run_carries_history_without_node_flag(alice_env, monkeypatch, fake_llm):
    """节点上不再有开关：只要有 LLM 节点，就自动带短期历史。"""
    monkeypatch.setattr(app_service, "SessionLocal", alice_env.session_factory)
    client = alice_env.client
    app = _make_app(client, name="默认记忆应用", graph=_llm_graph())

    for question in ("第一问", "第二问"):
        res = client.post(
            f"/apps/{app['slug']}/run", json={"inputs": {"query": question}}
        )
        assert res.status_code == 200, res.text

    assert fake_llm[0] == [
        {"role": "system", "content": "你是助手。"},
        {"role": "user", "content": "第一问"},
    ]
    assert fake_llm[1] == [
        {"role": "system", "content": "你是助手。"},
        {"role": "user", "content": "第一问"},
        {"role": "assistant", "content": "回答"},
        {"role": "user", "content": "第二问"},
    ]
    with alice_env.session_factory() as db:
        assert db.scalar(select(func.count()).select_from(WfAppConversation)) == 1
        run = db.scalar(
            select(WfWorkflowRun).order_by(WfWorkflowRun.id.desc())
        )
        assert run is not None
        assert run.conversation_id is not None


def test_public_invoke_carries_history(alice_env, monkeypatch, fake_llm):
    monkeypatch.setattr(app_service, "SessionLocal", alice_env.session_factory)
    client = alice_env.client
    app = _make_app(client, name="公开会话应用")
    token = client.post(f"/apps/{app['id']}/token").json()["token"]

    first = client.post(
        f"/public/apps/{token}/invoke?conversation_id=session-1",
        json={"inputs": {"query": "第一问"}},
    )
    assert first.status_code == 200, first.text
    second = client.post(
        f"/public/apps/{token}/invoke?conversation_id=session-1",
        json={"inputs": {"query": "第二问"}},
    )
    assert second.status_code == 200, second.text

    assert fake_llm[1] == [
        {"role": "system", "content": "你是助手。"},
        {"role": "user", "content": "第一问"},
        {"role": "assistant", "content": "回答"},
        {"role": "user", "content": "第二问"},
    ]
    with alice_env.session_factory() as db:
        # SQLite 测试库复用同一连接：后台回写任务在另一个线程提交后，
        # 先结束当前事务，确保这里读到最新快照。
        db.rollback()
        conversation = db.scalar(
            select(WfAppConversation).where(
                WfAppConversation.channel == conversation_service.CHANNEL_PUBLIC
            )
        )
        assert conversation is not None
        assert (
            db.scalar(
                select(func.count())
                .select_from(WfAppConversationTurn)
                .where(WfAppConversationTurn.conversation_id == conversation.id)
            )
            == 2
        )


def test_public_invoke_without_conversation_still_captures_long_memory(
    alice_env, monkeypatch, fake_llm
):
    """公开 API 不传 conversation_id：没有短期会话，但长期记忆仍然沉淀。"""
    from app.services import workflow_memory_service as memory_service

    monkeypatch.setattr(app_service, "SessionLocal", alice_env.session_factory)
    captured: list[tuple[tuple, dict]] = []
    monkeypatch.setattr(
        memory_service,
        "schedule_turn_capture",
        lambda *args, **kwargs: captured.append((args, kwargs)),
    )
    client = alice_env.client
    app = _make_app(client, name="公开无会话应用")
    token = client.post(f"/apps/{app['id']}/token").json()["token"]

    res = client.post(
        f"/public/apps/{token}/invoke",
        json={"inputs": {"query": "只有一轮"}},
    )
    assert res.status_code == 200, res.text

    with alice_env.session_factory() as db:
        db.rollback()
        assert db.scalar(select(func.count()).select_from(WfAppConversation)) == 0
    assert len(captured) == 1
    args, kwargs = captured[0]
    assert args[0] == 1
    assert kwargs["task_id"] == f"workflow:{app['workflow_id']}"
    assert kwargs["channel"] == conversation_service.CHANNEL_PUBLIC
    assert kwargs["user_text"] == "只有一轮"
    assert kwargs["assistant_text"] == "回答"


def _dingtalk_message(message_id: str, content: str):
    return SimpleNamespace(
        message_id=message_id,
        conversation_id="conv-1",
        conversation_type="2",
        sender_id="sender-1",
        sender_staff_id="staff-1",
        sender_nick="测试用户",
        message_type="text",
        text=SimpleNamespace(content=content),
        session_webhook="https://oapi.dingtalk.com/robot/sendBySession?session=x",
        session_webhook_expired_time=int((time.time() + 3600) * 1000),
    )


def test_dingtalk_channel_carries_history(alice_env, monkeypatch, fake_llm):
    monkeypatch.setattr(app_service, "SessionLocal", alice_env.session_factory)
    monkeypatch.setattr(worker, "SessionLocal", alice_env.session_factory)
    client = alice_env.client
    app = _make_app(client, name="钉钉会话应用")
    configured = client.put(
        f"/apps/{app['id']}/dingtalk",
        json={
            "client_id": "ding-conv-client",
            "client_secret": "secret-123456",
            "input_field": "query",
            "reply_format": "text",
            "is_enabled": True,
        },
    )
    assert configured.status_code == 200, configured.text
    # 渠道 ID 从配置接口的数据库行读取
    from app.models.dingtalk_channel import WfAppDingTalkChannel

    with alice_env.session_factory() as db:
        channel_id = db.scalar(
            select(WfAppDingTalkChannel.id).where(
                WfAppDingTalkChannel.app_id == app["id"]
            )
        )
    assert channel_id is not None

    sent: list[str] = []

    async def fake_send(message, text, reply_format, app_name):
        sent.append(text)

    monkeypatch.setattr(worker, "_send_reply", fake_send)

    asyncio.run(worker.handle_message(channel_id, _dingtalk_message("msg-1", "第一问")))
    asyncio.run(worker.handle_message(channel_id, _dingtalk_message("msg-2", "第二问")))

    assert fake_llm[1] == [
        {"role": "system", "content": "你是助手。"},
        {"role": "user", "content": "第一问"},
        {"role": "assistant", "content": "回答"},
        {"role": "user", "content": "第二问"},
    ]
    assert sent == ["回答", "回答"]
    with alice_env.session_factory() as db:
        conversation = db.scalar(
            select(WfAppConversation).where(
                WfAppConversation.channel == conversation_service.CHANNEL_DINGTALK
            )
        )
        assert conversation is not None
        assert (
            db.scalar(
                select(func.count())
                .select_from(WfAppConversationTurn)
                .where(WfAppConversationTurn.conversation_id == conversation.id)
            )
            == 2
        )
