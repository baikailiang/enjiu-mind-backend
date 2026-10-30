"""工作流应用 · 钉钉 Stream 机器人接入。"""
from __future__ import annotations

import asyncio
import time
from io import BytesIO
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select

from app.channels import dingtalk_media
from app.channels import dingtalk_worker as worker
from app.core.secret_box import decrypt_secret
from app.models.dingtalk_channel import WfAppDingTalkChannel, WfDingTalkMessage
from app.models.workflow import WfWorkflowRun
from app.models.workflow_input_asset import WfInputAsset
from app.services import dingtalk_channel_service as channel_service
from app.services import workflow_app_service as app_service
from app.services import workflow_input_service
from tests.workflow.conftest import login_as


def _graph(
    variables: list[dict] | None = None,
    *,
    display: bool = True,
) -> dict:
    variables = variables or [{"name": "query", "type": "string", "required": True}]
    outputs = (
        [{"name": "result", "value": "{{#start_1.query#}}"}]
        if display
        else []
    )
    return {
        "version": "1.0",
        "nodes": [
            {
                "id": "start_1",
                "type": "start",
                "title": "开始",
                "position": {"x": 0, "y": 0},
                "data": {"trigger": "user_input", "variables": variables},
            },
            {
                "id": "end_1",
                "type": "end",
                "title": "结束",
                "position": {"x": 240, "y": 0},
                "data": {"outputs": outputs},
            },
        ],
        "edges": [{"id": "e1", "source": "start_1", "target": "end_1"}],
        "features": {},
    }


def _publish(client, workflow_id: int) -> None:
    res = client.post(f"/workflows/{workflow_id}/publish", json={"note": "test"})
    assert res.status_code == 200, res.text


def _make_app(client, *, name: str = "钉钉测试应用", graph: dict | None = None) -> dict:
    wf = client.post(
        "/workflows", json={"name": name, "graph_dsl": graph or _graph()}
    ).json()
    _publish(client, wf["id"])
    app = client.post("/apps", json={"workflow_id": wf["id"], "name": name}).json()
    return app


def _configure(client, app_id: int, **overrides):
    payload = {
        "client_id": "ding-test-client",
        "client_secret": "secret-123456",
        "input_field": "query",
        "reply_format": "text",
        "is_enabled": True,
    }
    payload.update(overrides)
    return client.put(f"/apps/{app_id}/dingtalk", json=payload)


def test_dingtalk_config_encrypts_and_masks_secret(alice_env, monkeypatch):
    monkeypatch.setattr(app_service, "SessionLocal", alice_env.session_factory)
    client = alice_env.client
    app = _make_app(client)

    res = _configure(client, app["id"])
    assert res.status_code == 200, res.text
    data = res.json()
    assert data["configured"] is True
    assert data["client_id"] == "ding-test-client"
    assert data["client_secret_masked"].endswith("3456")
    assert "secret-123456" not in res.text
    assert "client_secret" not in data
    assert data["input_field"] == "query"
    assert data["status"] == "pending"

    with alice_env.session_factory() as db:
        channel = db.scalar(
            select(WfAppDingTalkChannel).where(WfAppDingTalkChannel.app_id == app["id"])
        )
        assert channel is not None
        assert channel.client_secret_encrypted != "secret-123456"
        assert decrypt_secret(channel.client_secret_encrypted) == "secret-123456"

    # 留空密钥只改其它配置，旧密钥保留
    res = _configure(
        client,
        app["id"],
        client_secret=None,
        reply_format="markdown",
        input_field="query",
    )
    assert res.status_code == 200, res.text
    assert res.json()["reply_format"] == "markdown"
    with alice_env.session_factory() as db:
        channel = db.scalar(
            select(WfAppDingTalkChannel).where(WfAppDingTalkChannel.app_id == app["id"])
        )
        assert decrypt_secret(channel.client_secret_encrypted) == "secret-123456"

    # 换 Client ID 必须同时给新 Secret
    res = _configure(client, app["id"], client_id="ding-test-other", client_secret=None)
    assert res.status_code == 400
    assert "Client Secret" in res.text

    # 同一个 Client ID 不能绑定两个应用
    other = _make_app(client, name="另一个应用")
    res = _configure(client, other["id"], client_secret="other-secret")
    assert res.status_code == 409


def test_dingtalk_config_permissions_and_delete(alice_env, monkeypatch):
    monkeypatch.setattr(app_service, "SessionLocal", alice_env.session_factory)
    client = alice_env.client
    app = _make_app(client)
    assert _configure(client, app["id"]).status_code == 200

    login_as(alice_env, 3)  # carol：同组织成员
    assert client.get(f"/apps/{app['id']}/dingtalk").status_code == 403
    assert _configure(client, app["id"]).status_code == 403

    login_as(alice_env, 2)  # bob：其它组织管理员
    assert client.get(f"/apps/{app['id']}/dingtalk").status_code == 404

    login_as(alice_env, 1)
    with alice_env.session_factory() as db:
        channel = db.scalar(
            select(WfAppDingTalkChannel).where(WfAppDingTalkChannel.app_id == app["id"])
        )
        db.add(
            WfDingTalkMessage(
                tenant_id=1,
                channel_id=channel.id,
                app_id=app["id"],
                message_id="m-delete",
                content="hi",
            )
        )
        db.commit()

    res = client.delete(f"/apps/{app['id']}/dingtalk")
    assert res.status_code == 200, res.text
    with alice_env.session_factory() as db:
        assert (
            db.scalar(
                select(WfAppDingTalkChannel).where(
                    WfAppDingTalkChannel.app_id == app["id"]
                )
            )
            is None
        )
        assert (
            db.scalar(
                select(WfDingTalkMessage).where(
                    WfDingTalkMessage.message_id == "m-delete"
                )
            )
            is None
        )


def test_deleting_app_removes_dingtalk_channel(alice_env, monkeypatch):
    monkeypatch.setattr(app_service, "SessionLocal", alice_env.session_factory)
    client = alice_env.client
    app = _make_app(client)
    assert _configure(client, app["id"]).status_code == 200
    with alice_env.session_factory() as db:
        channel = db.scalar(
            select(WfAppDingTalkChannel).where(WfAppDingTalkChannel.app_id == app["id"])
        )
        db.add(
            WfDingTalkMessage(
                tenant_id=1,
                channel_id=channel.id,
                app_id=app["id"],
                message_id="m-app-delete",
                content="hi",
            )
        )
        db.commit()

    res = client.delete(f"/apps/{app['id']}")
    assert res.status_code == 200, res.text
    with alice_env.session_factory() as db:
        assert (
            db.scalar(
                select(WfAppDingTalkChannel).where(
                    WfAppDingTalkChannel.app_id == app["id"]
                )
            )
            is None
        )
        assert (
            db.scalar(
                select(WfDingTalkMessage).where(
                    WfDingTalkMessage.message_id == "m-app-delete"
                )
            )
            is None
        )


def test_dingtalk_rejects_unusable_inputs(alice_env, monkeypatch):
    monkeypatch.setattr(app_service, "SessionLocal", alice_env.session_factory)
    client = alice_env.client

    # 第二个必填参数没有默认值，钉钉消息无法提供
    app = _make_app(
        client,
        graph=_graph(
            [
                {"name": "query", "type": "string", "required": True},
                {"name": "lang", "type": "string", "required": True},
            ]
        ),
    )
    res = _configure(client, app["id"])
    assert res.status_code == 400
    assert "lang" in res.text

    # 没有文本输入参数
    app = _make_app(
        client,
        name="没有文本输入",
        graph=_graph([{"name": "count", "type": "number", "required": True}]),
    )
    res = _configure(client, app["id"], client_id="ding-no-string", input_field=None)
    assert res.status_code == 400
    assert "文本输入参数" in res.text

    # 文本参数名填错
    app = _make_app(client, name="参数名校验")
    res = _configure(
        client, app["id"], client_id="ding-bad-field", input_field="missing"
    )
    assert res.status_code == 400
    assert "不是工作流的文本参数" in res.text


def test_dingtalk_test_credentials_endpoint(alice_env, monkeypatch):
    monkeypatch.setattr(app_service, "SessionLocal", alice_env.session_factory)
    client = alice_env.client
    app = _make_app(client)

    assert client.post(f"/apps/{app['id']}/dingtalk/test").status_code == 404
    assert _configure(client, app["id"]).status_code == 200

    monkeypatch.setattr(
        channel_service,
        "verify_credentials",
        lambda client_id, secret: {"ok": True, "message": "Client ID 与 Client Secret 有效"},
    )
    res = client.post(f"/apps/{app['id']}/dingtalk/test")
    assert res.status_code == 200, res.text
    assert res.json() == {"ok": True, "message": "Client ID 与 Client Secret 有效"}


def _message(message_id: str, content: str, msg_type: str = "text"):
    return SimpleNamespace(
        message_id=message_id,
        conversation_id="conv-1",
        conversation_type="2",
        sender_id="sender-1",
        sender_staff_id="staff-1",
        sender_nick="测试用户",
        message_type=msg_type,
        text=SimpleNamespace(content=content),
        session_webhook="https://oapi.dingtalk.com/robot/sendBySession?session=x",
        session_webhook_expired_time=int((time.time() + 3600) * 1000),
    )


def test_dingtalk_message_runs_workflow_dedupes_and_replies(alice_env, monkeypatch):
    monkeypatch.setattr(app_service, "SessionLocal", alice_env.session_factory)
    monkeypatch.setattr(worker, "SessionLocal", alice_env.session_factory)
    client = alice_env.client
    app = _make_app(client)
    assert _configure(client, app["id"]).status_code == 200

    with alice_env.session_factory() as db:
        channel = db.scalar(
            select(WfAppDingTalkChannel).where(WfAppDingTalkChannel.app_id == app["id"])
        )
        channel_id = channel.id

    sent: list[tuple[str, str, str]] = []

    async def fake_send(message, text, reply_format, app_name):
        sent.append((text, reply_format, app_name))

    monkeypatch.setattr(worker, "_send_reply", fake_send)

    asyncio.run(worker.handle_message(channel_id, _message("msg-1", "你好")))
    assert sent == [("你好", "text", "钉钉测试应用")]

    with alice_env.session_factory() as db:
        run = db.scalar(
            select(WfWorkflowRun).where(WfWorkflowRun.app_id == app["id"])
        )
        assert run is not None
        assert run.trigger == "dingtalk"
        assert run.source == "published"
        assert run.inputs == {"query": "你好"}
        assert run.outputs == {"result": "你好"}
        assert run.created_by == 1
        row = db.scalar(
            select(WfDingTalkMessage).where(WfDingTalkMessage.message_id == "msg-1")
        )
        assert row.status == "replied"
        assert row.run_id == run.id
        assert row.reply_text == "你好"
        channel = db.get(WfAppDingTalkChannel, channel_id)
        assert channel.last_message_at is not None

    # 同一条 messageId 重投：不重复运行、不重复回复
    asyncio.run(worker.handle_message(channel_id, _message("msg-1", "你好")))
    with alice_env.session_factory() as db:
        assert (
            db.scalar(
                select(func.count())
                .select_from(WfWorkflowRun)
                .where(WfWorkflowRun.app_id == app["id"])
            )
            == 1
        )
        assert (
            db.scalar(
                select(func.count())
                .select_from(WfDingTalkMessage)
                .where(WfDingTalkMessage.channel_id == channel_id)
            )
            == 1
        )
    assert len(sent) == 1

    # markdown 回复格式
    assert _configure(client, app["id"], client_secret=None, reply_format="markdown").status_code == 200
    asyncio.run(worker.handle_message(channel_id, _message("msg-2", "第二句")))
    assert sent[-1] == ("第二句", "markdown", "钉钉测试应用")

    # 非文本消息给出明确提示
    asyncio.run(worker.handle_message(channel_id, _message("msg-3", "", msg_type="picture")))
    assert sent[-1][0] == "请发送文字、图片或文件。"


def test_dingtalk_format_and_webhook_guard():
    assert worker.format_reply({"answer": "A", "result": "B"}) == "A"
    assert worker.format_reply({"result": "B"}) == "B"
    assert '"a": 1' in worker.format_reply({"a": 1, "b": 2})
    assert worker.format_reply({"a": 1, "b": 2}, markdown=True).startswith("```json")

    assert worker._safe_webhook("https://oapi.dingtalk.com/robot/sendBySession?x=1")
    assert worker._safe_webhook("https://api.dingtalk.com/x")
    assert worker._safe_webhook("http://oapi.dingtalk.com/x") is None
    assert worker._safe_webhook("https://evil.example.com/x") is None

    expired = _message("m-expired", "x")
    expired.session_webhook_expired_time = int(time.time() * 1000) - 1
    assert worker._reply_url(expired) is None


def _media_graph(*, image: bool = False, document: bool = False) -> dict:
    variables = [{"name": "q", "type": "string", "required": False}]
    if image:
        variables.append({"name": "img", "type": "image", "required": True})
    if document:
        variables.append({"name": "doc", "type": "document", "required": True})
    return _graph(variables, display=False)


def _png_bytes() -> bytes:
    from PIL import Image

    buffer = BytesIO()
    Image.new("RGB", (2, 2), (255, 0, 0)).save(buffer, format="PNG")
    return buffer.getvalue()


def _picture_message(message_id: str, codes: list[str]):
    message = _message(message_id, "", msg_type="picture")
    message.get_image_list = lambda: codes
    message.get_text_list = lambda: []
    return message


def test_dingtalk_image_message_maps_asset(alice_env, monkeypatch):
    monkeypatch.setattr(app_service, "SessionLocal", alice_env.session_factory)
    monkeypatch.setattr(worker, "SessionLocal", alice_env.session_factory)
    monkeypatch.setattr(dingtalk_media, "SessionLocal", alice_env.session_factory)
    monkeypatch.setattr(workflow_input_service, "SessionLocal", alice_env.session_factory)
    client = alice_env.client
    app = _make_app(client, name="钉钉图片输入", graph=_media_graph(image=True))
    res = _configure(
        client,
        app["id"],
        client_id="ding-image",
        input_field="q",
        image_field="img",
    )
    assert res.status_code == 200, res.text

    with alice_env.session_factory() as db:
        channel_id = db.scalar(
            select(WfAppDingTalkChannel.id).where(
                WfAppDingTalkChannel.app_id == app["id"]
            )
        )

    png = _png_bytes()

    async def fake_download(client, attachment, message_id):
        assert attachment.kind == "image"
        return png, "image/png", "a.png"

    sent: list[str] = []

    async def fake_send(message, text, reply_format, app_name):
        sent.append(text)

    monkeypatch.setattr(dingtalk_media, "download_media", fake_download)
    monkeypatch.setattr(worker, "_send_reply", fake_send)

    asyncio.run(
        worker.handle_message(
            channel_id,
            _picture_message("msg-image", ["code-image"]),
            client=SimpleNamespace(),
        )
    )

    with alice_env.session_factory() as db:
        run = db.scalar(
            select(WfWorkflowRun).where(WfWorkflowRun.app_id == app["id"])
        )
        asset = db.scalar(select(WfInputAsset).order_by(WfInputAsset.id.desc()))
        assert asset is not None
        assert run.inputs == {"img": f"asset://{asset.id}"}
        row = db.scalar(
            select(WfDingTalkMessage).where(
                WfDingTalkMessage.message_id == "msg-image"
            )
        )
        assert row.status == "replied", row.error_message
        assert "[图片 x1]" in row.content
    assert sent


def test_dingtalk_file_message_maps_asset(alice_env, monkeypatch):
    monkeypatch.setattr(app_service, "SessionLocal", alice_env.session_factory)
    monkeypatch.setattr(worker, "SessionLocal", alice_env.session_factory)
    monkeypatch.setattr(dingtalk_media, "SessionLocal", alice_env.session_factory)
    monkeypatch.setattr(workflow_input_service, "SessionLocal", alice_env.session_factory)
    client = alice_env.client
    app = _make_app(client, name="钉钉文件输入", graph=_media_graph(document=True))
    res = _configure(
        client,
        app["id"],
        client_id="ding-doc",
        input_field="q",
        document_field="doc",
    )
    assert res.status_code == 200, res.text

    with alice_env.session_factory() as db:
        channel_id = db.scalar(
            select(WfAppDingTalkChannel.id).where(
                WfAppDingTalkChannel.app_id == app["id"]
            )
        )

    async def fake_download(client, attachment, message_id):
        assert attachment.kind == "document"
        return b"hello file", "text/plain", "notes.txt"

    async def fake_send(message, text, reply_format, app_name):
        return None

    monkeypatch.setattr(dingtalk_media, "download_media", fake_download)
    monkeypatch.setattr(worker, "_send_reply", fake_send)

    asyncio.run(
        worker.handle_message(
            channel_id,
            _message("msg-file", "", msg_type="file"),
            client=SimpleNamespace(),
            raw_data={
                "msgtype": "file",
                "content": {"downloadCode": "code-doc", "fileName": "notes.txt"},
            },
        )
    )

    with alice_env.session_factory() as db:
        run = db.scalar(
            select(WfWorkflowRun).where(WfWorkflowRun.app_id == app["id"])
        )
        asset = db.scalar(select(WfInputAsset).order_by(WfInputAsset.id.desc()))
        assert asset is not None
        assert run.inputs == {"doc": f"asset://{asset.id}"}
        row = db.scalar(
            select(WfDingTalkMessage).where(
                WfDingTalkMessage.message_id == "msg-file"
            )
        )
        assert row.status == "replied", row.error_message
        assert "[文件 notes.txt]" in row.content


def test_dingtalk_card_reply_uses_card_update(alice_env, monkeypatch):
    monkeypatch.setattr(app_service, "SessionLocal", alice_env.session_factory)
    monkeypatch.setattr(worker, "SessionLocal", alice_env.session_factory)
    client = alice_env.client
    app = _make_app(client, name="钉钉卡片")
    assert _configure(
        client, app["id"], client_id="ding-card", reply_format="card"
    ).status_code == 200

    with alice_env.session_factory() as db:
        channel_id = db.scalar(
            select(WfAppDingTalkChannel.id).where(
                WfAppDingTalkChannel.app_id == app["id"]
            )
        )

    created: list[tuple[str, str]] = []
    updated: list[tuple[str, bool, bool]] = []
    sent: list[str] = []

    async def fake_create(client, message, title, markdown):
        created.append((title, markdown))
        return object()

    async def fake_update(card, markdown, *, finalize=False, error=False):
        updated.append((markdown, finalize, error))

    async def fake_send(message, text, reply_format, app_name):
        sent.append(text)

    monkeypatch.setattr(worker, "create_card", fake_create)
    monkeypatch.setattr(worker, "update_card", fake_update)
    monkeypatch.setattr(worker, "_send_reply", fake_send)

    asyncio.run(
        worker.handle_message(
            channel_id,
            _message("msg-card", "卡片结果"),
            client=SimpleNamespace(),
        )
    )

    assert created and "正在处理" in created[0][1]
    assert updated and "卡片结果" in updated[-1][0]
    assert updated[-1][1] is True
    assert updated[-1][2] is False
    assert sent == []


def test_consume_run_events_filters_stream_node():
    class _Handle:
        def __init__(self):
            self.queue = asyncio.Queue()

    handle = _Handle()
    for event_type, payload in [
        ("node.delta", {"node_id": "llm_1", "delta": "A"}),
        ("node.delta", {"node_id": "llm_2", "delta": "忽略"}),
        ("node.delta", {"node_id": "llm_1", "delta": "B"}),
        ("workflow.completed", {}),
    ]:
        handle.queue.put_nowait(SimpleNamespace(type=event_type, payload=payload))

    collected: list[str] = []

    async def run():
        async def on_delta(delta):
            collected.append(delta)

        await worker._consume_run_events(handle, "llm_1", on_delta)

    asyncio.run(run())
    assert collected == ["A", "B"]


def test_consume_run_events_auto_selects_executed_candidate():
    class _Handle:
        def __init__(self):
            self.queue = asyncio.Queue()

    handle = _Handle()
    for node_id, delta in [
        ("llm_other", "忽略"),
        ("llm_2", "A"),
        ("llm_1", "忽略"),
        ("llm_2", "B"),
    ]:
        handle.queue.put_nowait(
            SimpleNamespace(type="node.delta", payload={"node_id": node_id, "delta": delta})
        )
    handle.queue.put_nowait(SimpleNamespace(type="workflow.completed", payload={}))

    collected: list[str] = []

    async def run():
        async def on_delta(delta):
            collected.append(delta)

        await worker._consume_run_events(
            handle,
            None,
            on_delta,
            candidates=[
                {"id": "llm_1", "title": "分支一"},
                {"id": "llm_2", "title": "分支二"},
            ],
        )

    asyncio.run(run())
    assert collected == ["A", "B"]


def test_dingtalk_media_field_validation(alice_env, monkeypatch):
    monkeypatch.setattr(app_service, "SessionLocal", alice_env.session_factory)
    client = alice_env.client
    app = _make_app(
        client,
        name="钉钉媒体映射校验",
        graph=_media_graph(image=True, document=True),
    )
    bad = _configure(
        client,
        app["id"],
        client_id="ding-bad-media",
        input_field="q",
        image_field="doc",
    )
    assert bad.status_code == 400
    assert "图片输入参数" in bad.text

    auto_selected = _configure(
        client,
        app["id"],
        client_id="ding-missing-media",
        input_field="q",
    )
    assert auto_selected.status_code == 200, auto_selected.text
    assert auto_selected.json()["image_field"] == "img"
    assert auto_selected.json()["document_field"] == "doc"


def test_dingtalk_channel_overview(alice_env, monkeypatch):
    monkeypatch.setattr(app_service, "SessionLocal", alice_env.session_factory)
    client = alice_env.client
    app = _make_app(client, name="钉钉测试消息")
    assert _configure(client, app["id"], client_id="ding-message").status_code == 200

    overview = client.get(f"/apps/{app['id']}/channels")
    assert overview.status_code == 200, overview.text
    channels = {row["key"]: row for row in overview.json()}
    assert set(channels) == {"share", "embed", "api", "dingtalk", "feishu", "wecom_bot"}
    assert channels["dingtalk"]["enabled"] is True
    assert channels["feishu"]["enabled"] is False
    assert channels["wecom_bot"]["enabled"] is False
    assert channels["share"]["enabled"] is False

    assert client.post(f"/apps/{app['id']}/token").status_code == 200
    overview = client.get(f"/apps/{app['id']}/channels")
    channels = {row["key"]: row for row in overview.json()}
    assert channels["share"]["enabled"] is True
    assert channels["api"]["enabled"] is True

    login_as(alice_env, 3)
    assert client.get(f"/apps/{app['id']}/channels").status_code == 403


def test_text_auto_selection_does_not_prioritize_q():
    fields = [
        {"name": "q", "type": "string", "required": False},
        {"name": "query", "type": "string", "required": True},
    ]
    assert channel_service.pick_input_field(fields, None) == "query"
    assert (
        channel_service.pick_input_field(
            [{"name": "q", "type": "string", "required": True}], None
        )
        == "q"
    )


def test_dingtalk_missing_document_message_is_actionable(alice_env, monkeypatch):
    monkeypatch.setattr(app_service, "SessionLocal", alice_env.session_factory)
    client = alice_env.client
    app = _make_app(
        client,
        name="钉钉缺少文档提示",
        graph=_media_graph(document=True),
    )
    assert _configure(
        client,
        app["id"],
        client_id="ding-missing-doc",
        input_field="q",
        document_field="doc",
    ).status_code == 200

    with alice_env.session_factory() as db:
        channel = db.scalar(
            select(WfAppDingTalkChannel).where(
                WfAppDingTalkChannel.app_id == app["id"]
            )
        )
        with pytest.raises(HTTPException) as caught:
            app_service.prepare_channel_invoke(db, channel=channel, text="你好")

    detail = str(caught.value.detail)
    assert (
        detail
        == "还需要上传文档。请在钉钉里发送对应的文件消息；只发文字无法运行。"
    )
    assert "缺少必填输入" not in detail
    assert "检查图片/文件输入映射" not in detail


def test_download_media_accepts_http_temporary_url(monkeypatch):
    class _Meta:
        status_code = 200

        @staticmethod
        def json():
            return {"downloadUrl": "http://wukong.example/file?sig=1"}

    class _Download:
        status_code = 200
        headers = {
            "content-type": "text/plain",
            "content-disposition": 'attachment; filename="notes.txt"',
        }

        async def aiter_bytes(self):
            yield b"hello"

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    class _Http:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, *args, **kwargs):
            return _Meta()

        def stream(self, *args, **kwargs):
            return _Download()

    async def _no_guard(url: str) -> None:
        return None

    monkeypatch.setattr(
        dingtalk_media.httpx, "AsyncClient", lambda **kwargs: _Http()
    )
    monkeypatch.setattr(dingtalk_media, "_guard_private_host", _no_guard)

    client = SimpleNamespace(
        get_access_token=lambda: "token-1",
        credential=SimpleNamespace(client_id="ding-test"),
    )
    attachment = SimpleNamespace(kind="document", download_code="download-code")

    data, content_type, filename = asyncio.run(
        dingtalk_media.download_media(client, attachment, "msg-http")
    )

    assert data == b"hello"
    assert content_type == "text/plain"
    assert filename == "notes.txt"
