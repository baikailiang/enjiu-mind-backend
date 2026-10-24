"""工作流应用 · 飞书 Channel 机器人接入。"""
from __future__ import annotations

import asyncio
from io import BytesIO
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select

from app.channels import feishu_worker as worker
from app.core.secret_box import decrypt_secret
from app.models.feishu_channel import WfAppFeishuChannel, WfFeishuMessage
from app.models.workflow import WfWorkflowRun
from app.models.workflow_input_asset import WfInputAsset
from app.services import feishu_channel_service as channel_service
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


def _media_graph(*, image: bool = False, document: bool = False) -> dict:
    variables = [{"name": "q", "type": "string", "required": False}]
    if image:
        variables.append({"name": "img", "type": "image", "required": True})
    if document:
        variables.append({"name": "doc", "type": "document", "required": True})
    return _graph(variables, display=False)


def _publish(client, workflow_id: int) -> None:
    res = client.post(f"/workflows/{workflow_id}/publish", json={"note": "test"})
    assert res.status_code == 200, res.text


def _make_app(client, *, name: str = "飞书测试应用", graph: dict | None = None) -> dict:
    wf = client.post(
        "/workflows", json={"name": name, "graph_dsl": graph or _graph()}
    ).json()
    _publish(client, wf["id"])
    return client.post("/apps", json={"workflow_id": wf["id"], "name": name}).json()


def _configure(client, app_id: int, **overrides):
    payload = {
        "feishu_app_id": "cli-test",
        "feishu_app_secret": "secret-123456",
        "input_field": "query",
        "reply_format": "text",
        "is_enabled": True,
    }
    payload.update(overrides)
    return client.put(f"/apps/{app_id}/feishu", json=payload)


def _message(
    message_id: str,
    content: str,
    msg_type: str = "text",
    resources: list | None = None,
):
    return SimpleNamespace(
        message_id=message_id,
        chat_id="oc-1",
        chat_type="p2p",
        sender=SimpleNamespace(open_id="ou-1"),
        sender_name="测试用户",
        body_text=content,
        content_text=content,
        raw_content_type=msg_type,
        resources=resources or [],
    )


class _FakeChannel:
    def __init__(self, download: bytes | None = None):
        self.sent: list[tuple[str, dict, dict]] = []
        self.updated: list[tuple[str, dict]] = []
        self.downloads: list[tuple[str, str, str | None]] = []
        self.download = download

    async def send(self, to, message, opts=None):
        self.sent.append((to, message, opts or {}))
        return SimpleNamespace(
            success=True, message_id=f"om-reply-{len(self.sent)}", error=None
        )

    async def update_card(self, message_id, card):
        self.updated.append((message_id, card))
        return SimpleNamespace(success=True, message_id=message_id, error=None)

    async def download_resource(self, file_key, resource_type="image", message_id=None):
        self.downloads.append((file_key, resource_type, message_id))
        return self.download


def _png_bytes() -> bytes:
    from PIL import Image

    buffer = BytesIO()
    Image.new("RGB", (2, 2), (255, 0, 0)).save(buffer, format="PNG")
    return buffer.getvalue()


def test_feishu_config_encrypts_and_masks_secret(alice_env, monkeypatch):
    monkeypatch.setattr(app_service, "SessionLocal", alice_env.session_factory)
    client = alice_env.client
    app = _make_app(client)

    res = _configure(client, app["id"])
    assert res.status_code == 200, res.text
    data = res.json()
    assert data["configured"] is True
    assert data["feishu_app_id"] == "cli-test"
    assert data["feishu_app_secret_masked"].endswith("3456")
    assert "secret-123456" not in res.text
    assert "feishu_app_secret" not in data
    assert data["input_field"] == "query"
    assert data["status"] == "pending"

    with alice_env.session_factory() as db:
        channel = db.scalar(
            select(WfAppFeishuChannel).where(WfAppFeishuChannel.app_id == app["id"])
        )
        assert channel is not None
        assert channel.feishu_app_secret_encrypted != "secret-123456"
        assert decrypt_secret(channel.feishu_app_secret_encrypted) == "secret-123456"

    # 留空密钥只改其它配置，旧密钥保留
    res = _configure(
        client,
        app["id"],
        feishu_app_secret=None,
        reply_format="markdown",
    )
    assert res.status_code == 200, res.text
    assert res.json()["reply_format"] == "markdown"

    # 换 App ID 必须同时给新 Secret
    res = _configure(
        client, app["id"], feishu_app_id="cli-other", feishu_app_secret=None
    )
    assert res.status_code == 400
    assert "App Secret" in res.text

    # 同一个 App ID 不能绑定两个应用
    other = _make_app(client, name="另一个飞书应用")
    res = _configure(client, other["id"], feishu_app_secret="other-secret")
    assert res.status_code == 409

    overview = client.get(f"/apps/{app['id']}/channels")
    assert overview.status_code == 200, overview.text
    channels = {row["key"]: row for row in overview.json()}
    assert channels["feishu"]["enabled"] is True

    login_as(alice_env, 3)  # carol：同组织成员
    assert client.get(f"/apps/{app['id']}/feishu").status_code == 403


def test_feishu_test_credentials_endpoint(alice_env, monkeypatch):
    monkeypatch.setattr(app_service, "SessionLocal", alice_env.session_factory)
    client = alice_env.client
    app = _make_app(client)

    assert client.post(f"/apps/{app['id']}/feishu/test").status_code == 404
    assert _configure(client, app["id"]).status_code == 200

    monkeypatch.setattr(
        channel_service,
        "verify_credentials",
        lambda app_id, secret: {"ok": True, "message": "App ID 与 App Secret 有效"},
    )
    res = client.post(f"/apps/{app['id']}/feishu/test")
    assert res.status_code == 200, res.text
    assert res.json() == {"ok": True, "message": "App ID 与 App Secret 有效"}


def test_feishu_message_runs_workflow_dedupes_and_replies(alice_env, monkeypatch):
    monkeypatch.setattr(app_service, "SessionLocal", alice_env.session_factory)
    monkeypatch.setattr(worker, "SessionLocal", alice_env.session_factory)
    client = alice_env.client
    app = _make_app(client)
    assert _configure(client, app["id"]).status_code == 200

    with alice_env.session_factory() as db:
        channel = db.scalar(
            select(WfAppFeishuChannel).where(WfAppFeishuChannel.app_id == app["id"])
        )
        channel_id = channel.id

    channel = _FakeChannel()
    asyncio.run(worker.handle_message(channel_id, channel, _message("om-1", "你好")))
    assert channel.sent[-1][1] == {"text": "你好"}
    assert channel.sent[-1][2]["reply_to"] == "om-1"

    with alice_env.session_factory() as db:
        run = db.scalar(
            select(WfWorkflowRun).where(WfWorkflowRun.app_id == app["id"])
        )
        assert run is not None
        assert run.trigger == "feishu"
        assert run.source == "published"
        assert run.inputs == {"query": "你好"}
        assert run.outputs == {"result": "你好"}
        row = db.scalar(
            select(WfFeishuMessage).where(WfFeishuMessage.message_id == "om-1")
        )
        assert row.status == "replied"
        assert row.run_id == run.id
        assert row.reply_text == "你好"
        channel_row = db.get(WfAppFeishuChannel, channel_id)
        assert channel_row.last_message_at is not None

    # 同一条 messageId 重投：不重复运行、不重复回复
    asyncio.run(worker.handle_message(channel_id, channel, _message("om-1", "你好")))
    with alice_env.session_factory() as db:
        assert (
            db.scalar(
                select(func.count())
                .select_from(WfWorkflowRun)
                .where(WfWorkflowRun.app_id == app["id"])
            )
            == 1
        )
    assert len(channel.sent) == 1

    # markdown 回复格式
    assert (
        _configure(client, app["id"], feishu_app_secret=None, reply_format="markdown")
        .status_code
        == 200
    )
    asyncio.run(worker.handle_message(channel_id, channel, _message("om-2", "第二句")))
    assert channel.sent[-1][1] == {"markdown": "第二句"}

    # 非文本消息给出明确提示
    asyncio.run(
        worker.handle_message(
            channel_id, channel, _message("om-3", "", msg_type="sticker")
        )
    )
    assert channel.sent[-1][1] == {"text": "目前支持文本、图片和文件消息。"}


def test_feishu_image_message_maps_asset(alice_env, monkeypatch):
    monkeypatch.setattr(app_service, "SessionLocal", alice_env.session_factory)
    monkeypatch.setattr(worker, "SessionLocal", alice_env.session_factory)
    monkeypatch.setattr(workflow_input_service, "SessionLocal", alice_env.session_factory)
    client = alice_env.client
    app = _make_app(client, name="飞书图片输入", graph=_media_graph(image=True))
    res = _configure(
        client,
        app["id"],
        feishu_app_id="cli-image",
        input_field="q",
        image_field="img",
    )
    assert res.status_code == 200, res.text

    with alice_env.session_factory() as db:
        channel_id = db.scalar(
            select(WfAppFeishuChannel.id).where(WfAppFeishuChannel.app_id == app["id"])
        )

    channel = _FakeChannel(download=_png_bytes())
    asyncio.run(
        worker.handle_message(
            channel_id,
            channel,
            _message(
                "om-image",
                "",
                msg_type="image",
                resources=[
                    SimpleNamespace(type="image", file_key="img-key", file_name=None)
                ],
            ),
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
            select(WfFeishuMessage).where(WfFeishuMessage.message_id == "om-image")
        )
        assert row.status == "replied", row.error_message
        assert "[图片 x1]" in row.content
    assert channel.downloads == [("img-key", "image", "om-image")]
    assert channel.sent


def test_feishu_card_reply_sends_card(alice_env, monkeypatch):
    monkeypatch.setattr(app_service, "SessionLocal", alice_env.session_factory)
    monkeypatch.setattr(worker, "SessionLocal", alice_env.session_factory)
    client = alice_env.client
    app = _make_app(client, name="飞书卡片")
    assert (
        _configure(client, app["id"], feishu_app_id="cli-card", reply_format="card")
        .status_code
        == 200
    )

    with alice_env.session_factory() as db:
        channel_id = db.scalar(
            select(WfAppFeishuChannel.id).where(WfAppFeishuChannel.app_id == app["id"])
        )

    channel = _FakeChannel()
    asyncio.run(worker.handle_message(channel_id, channel, _message("om-card", "卡片结果")))

    assert channel.updated == []
    assert channel.sent
    payload = channel.sent[-1][1]
    assert payload["card"]["schema"] == "2.0"
    assert payload["card"]["body"]["elements"][0]["content"] == "卡片结果"


def test_feishu_stream_filters_target_node():
    class _Stream:
        def __init__(self):
            self.initial = ""
            self.appended: list[str] = []

        async def set_content(self, text):
            self.initial = text

        async def append(self, chunk):
            self.appended.append(chunk)

    class _StreamChannel:
        def __init__(self):
            self.stream_controller = None

        async def stream(self, to, spec, opts=None):
            controller = _Stream()
            self.stream_controller = controller
            await spec["markdown"](controller)
            return SimpleNamespace(message_id="om-card", success=True)

    class _Handle:
        def __init__(self):
            self.queue = asyncio.Queue()
            self.finished = asyncio.Event()
            self.stopped = False

        def stop(self):
            self.stopped = True

    async def run():
        handle = _Handle()
        for event_type, payload in [
            ("node.delta", {"node_id": "llm_1", "delta": "A"}),
            ("node.delta", {"node_id": "llm_2", "delta": "忽略"}),
            ("node.delta", {"node_id": "llm_1", "delta": "B"}),
            ("workflow.completed", {}),
        ]:
            handle.queue.put_nowait(SimpleNamespace(type=event_type, payload=payload))
        channel = _StreamChannel()
        result, text, timed_out = await worker._run_stream(
            channel,
            _message("om-stream", ""),
            handle,
            SimpleNamespace(stream_node_id="llm_1"),
            5,
        )
        return channel, result, text, timed_out

    channel, result, text, timed_out = asyncio.run(run())
    assert text == "AB"
    assert timed_out is False
    assert result.message_id == "om-card"
    assert channel.stream_controller.initial.startswith("正在处理")
    assert channel.stream_controller.appended == ["A", "B"]


def test_feishu_delete_channel_and_app_cleanup(alice_env, monkeypatch):
    monkeypatch.setattr(app_service, "SessionLocal", alice_env.session_factory)
    client = alice_env.client
    app = _make_app(client)
    assert _configure(client, app["id"], feishu_app_id="cli-delete").status_code == 200

    with alice_env.session_factory() as db:
        channel = db.scalar(
            select(WfAppFeishuChannel).where(WfAppFeishuChannel.app_id == app["id"])
        )
        db.add(
            WfFeishuMessage(
                tenant_id=1,
                channel_id=channel.id,
                app_id=app["id"],
                message_id="om-delete",
                content="hi",
            )
        )
        db.commit()

    res = client.delete(f"/apps/{app['id']}/feishu")
    assert res.status_code == 200, res.text
    with alice_env.session_factory() as db:
        assert (
            db.scalar(
                select(WfAppFeishuChannel).where(WfAppFeishuChannel.app_id == app["id"])
            )
            is None
        )
        assert (
            db.scalar(
                select(WfFeishuMessage).where(WfFeishuMessage.message_id == "om-delete")
            )
            is None
        )

    # 重新配置后删除应用，渠道与消息一并清理
    assert _configure(client, app["id"], feishu_app_id="cli-delete-app").status_code == 200
    with alice_env.session_factory() as db:
        channel = db.scalar(
            select(WfAppFeishuChannel).where(WfAppFeishuChannel.app_id == app["id"])
        )
        db.add(
            WfFeishuMessage(
                tenant_id=1,
                channel_id=channel.id,
                app_id=app["id"],
                message_id="om-app-delete",
                content="hi",
            )
        )
        db.commit()

    assert client.delete(f"/apps/{app['id']}").status_code == 200
    with alice_env.session_factory() as db:
        assert (
            db.scalar(
                select(WfAppFeishuChannel).where(WfAppFeishuChannel.app_id == app["id"])
            )
            is None
        )
        assert (
            db.scalar(
                select(WfFeishuMessage).where(
                    WfFeishuMessage.message_id == "om-app-delete"
                )
            )
            is None
        )


def test_feishu_missing_media_mapping_is_actionable(alice_env, monkeypatch):
    monkeypatch.setattr(app_service, "SessionLocal", alice_env.session_factory)
    client = alice_env.client
    app = _make_app(client, name="飞书缺少文档提示", graph=_media_graph(document=True))
    assert (
        _configure(
            client,
            app["id"],
            feishu_app_id="cli-missing-doc",
            input_field="q",
            document_field="doc",
        ).status_code
        == 200
    )

    with alice_env.session_factory() as db:
        channel = db.scalar(
            select(WfAppFeishuChannel).where(WfAppFeishuChannel.app_id == app["id"])
        )
        with pytest.raises(HTTPException) as caught:
            app_service.prepare_channel_invoke(
                db, channel=channel, text="你好", channel_label="飞书"
            )

    detail = str(caught.value.detail)
    assert detail == "还需要上传文档。请在飞书里发送对应的文件消息；只发文字无法运行。"
