"""显示设置扩展、MinIO 素材上传、执行详情与对话分享。"""
from __future__ import annotations

import pytest

from app.services import workflow_app_asset_service as asset_service
from app.services import workflow_app_service as app_service
from app.services import workflow_input_service
from app.services.storage.local import LocalStorage
from app.models.workflow import WfNodeExecution, WfWorkflowRun


@pytest.fixture(autouse=True)
def _use_test_db(alice_env, monkeypatch):
    monkeypatch.setattr(app_service, "SessionLocal", alice_env.session_factory)
    monkeypatch.setattr(workflow_input_service, "SessionLocal", alice_env.session_factory)


@pytest.fixture()
def local_storage(tmp_path, monkeypatch):
    store = LocalStorage(tmp_path)
    monkeypatch.setattr(asset_service, "get_storage", lambda: store)
    return store


def _graph() -> dict:
    return {
        "version": "1.0",
        "nodes": [
            {
                "id": "start_1", "type": "start", "title": "开始",
                "position": {"x": 0, "y": 0},
                "data": {"trigger": "user_input", "variables": [
                    {"name": "q", "type": "string", "required": True}
                ]},
            },
            {
                "id": "end_1", "type": "end", "title": "结束",
                "position": {"x": 240, "y": 0},
                "data": {"outputs": [{"name": "result", "value": "{{#start_1.q#}}"}]},
            },
        ],
        "edges": [{"id": "e1", "source": "start_1", "target": "end_1"}],
        "features": {},
    }


def _make_app(client, name: str) -> tuple[dict, str]:
    wf = client.post("/workflows", json={"name": name, "graph_dsl": _graph()}).json()
    assert client.post(f"/workflows/{wf['id']}/publish", json={"note": "t"}).status_code == 200
    app = client.post("/apps", json={"workflow_id": wf["id"], "name": name})
    assert app.status_code == 201, app.text
    token = client.post(f"/apps/{app.json()['id']}/token").json()["token"]
    return app.json(), token


def _patch(client, app_id: int, **fields):
    response = client.patch(f"/apps/{app_id}", json=fields)
    assert response.status_code == 200, response.text
    return response.json()


PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 64


def test_display_ext_fields_roundtrip(alice_env):
    client = alice_env.client
    app, token = _make_app(client, "显示扩展应用")
    _patch(
        client,
        app["id"],
        header_text_color="#001122",
        locale="en-US",
        show_user_avatar=False,
        show_assistant_avatar=False,
        float_position={"side": "left", "offsetX": 40, "vside": "top", "offsetY": 12},
        float_draggable=True,
        show_execution_detail=True,
        guide_image_url="/x/guide.png",
        show_guide_image=True,
        allow_share_conversation=True,
    )
    data = client.get(f"/public/apps/{token}").json()
    assert data["header_text_color"] == "#001122"
    assert data["locale"] == "en-US"
    assert data["show_user_avatar"] is False
    assert data["show_assistant_avatar"] is False
    assert data["float_position"] == {
        "side": "left", "offsetX": 40, "vside": "top", "offsetY": 12,
    }
    assert data["float_draggable"] is True
    assert data["show_execution_detail"] is True
    assert data["guide_image_url"] == "/x/guide.png"
    assert data["show_guide_image"] is True
    assert data["allow_share_conversation"] is True


def test_display_validation(alice_env):
    client = alice_env.client
    app, _ = _make_app(client, "显示校验应用")
    bad_color = client.patch(f"/apps/{app['id']}", json={"header_text_color": "red"})
    assert bad_color.status_code == 400
    bad_side = client.patch(
        f"/apps/{app['id']}",
        json={"float_position": {"side": "middle", "offsetX": 10, "vside": "bottom", "offsetY": 10}},
    )
    assert bad_side.status_code == 400
    # 偏移越界被收敛到 0-500，而不是报错
    ok = client.patch(
        f"/apps/{app['id']}",
        json={"float_position": {"side": "right", "offsetX": 9999, "vside": "bottom", "offsetY": -5}},
    )
    assert ok.status_code == 200
    assert ok.json()["float_position"]["offsetX"] == 500
    assert ok.json()["float_position"]["offsetY"] == 0


def test_upload_asset_and_public_read(alice_env, local_storage):
    client = alice_env.client
    app, token = _make_app(client, "素材上传应用")
    uploaded = client.post(
        f"/apps/{app['id']}/assets",
        data={"purpose": "logo"},
        files={"file": ("logo.png", PNG, "image/png")},
    )
    assert uploaded.status_code == 200, uploaded.text
    url = uploaded.json()["url"]
    assert url.startswith("/api/v1/public/app-assets/workflow-apps/")
    assert uploaded.json()["content_type"] == "image/png"

    # 只有保存后才生效
    assert client.get(f"/public/apps/{token}").json()["logo_url"] == ""

    asset_path = f"/public/app-assets/{url.split('/public/app-assets/', 1)[1]}"
    read = client.get(asset_path)
    assert read.status_code == 200
    assert read.headers["content-type"] == "image/png"
    assert read.content == PNG

    _patch(client, app["id"], logo_url=url)
    assert client.get(f"/public/apps/{token}").json()["logo_url"] == url

    # 替换后旧对象被清理
    second = client.post(
        f"/apps/{app['id']}/assets",
        data={"purpose": "logo"},
        files={"file": ("logo2.png", PNG, "image/png")},
    )
    assert second.status_code == 200
    _patch(client, app["id"], logo_url=second.json()["url"])
    assert client.get(asset_path).status_code == 404


def test_upload_rejects_svg_and_oversize(alice_env, local_storage):
    client = alice_env.client
    app, _ = _make_app(client, "素材校验应用")
    svg = client.post(
        f"/apps/{app['id']}/assets",
        data={"purpose": "logo"},
        files={"file": ("logo.svg", b"<svg onload=alert(1)></svg>", "image/svg+xml")},
    )
    assert svg.status_code == 400
    big = client.post(
        f"/apps/{app['id']}/assets",
        data={"purpose": "logo"},
        files={"file": ("big.png", PNG + b"0" * (10 * 1024 * 1024), "image/png")},
    )
    assert big.status_code == 413
    unknown = client.post(
        f"/apps/{app['id']}/assets",
        data={"purpose": "avatar"},
        files={"file": ("logo.png", PNG, "image/png")},
    )
    assert unknown.status_code == 400


def test_execution_steps_follow_switch(alice_env):
    client = alice_env.client
    app, token = _make_app(client, "执行详情应用")
    _patch(client, app["id"], show_execution_detail=False)
    body = client.post(
        f"/public/apps/{token}/invoke?mode=json&conversation_id=c-steps",
        json={"inputs": {"q": "你好"}},
    ).json()
    assert body["execution_steps"] == []

    run_id = int(body["run_id"])
    with alice_env.session_factory() as db:
        run = db.get(WfWorkflowRun, run_id)
        db.add(WfNodeExecution(
            tenant_id=run.tenant_id,
            run_id=run_id,
            node_id="start_1",
            node_type="start",
            title="开始",
            sequence=1,
            status="succeeded",
            elapsed_time=0.25,
        ))
        db.commit()

    _patch(client, app["id"], show_execution_detail=True)
    messages = client.get(
        f"/public/apps/{token}/messages?conversation_id=c-steps"
    ).json()["messages"]
    steps = [m for m in messages if m["role"] == "assistant"][0]["execution_steps"]
    assert any(step["title"] == "开始" and step["elapsed_ms"] == 250 for step in steps)
    assert all("node_id" not in step for step in steps)


def test_conversation_share_lifecycle(alice_env):
    client = alice_env.client
    app, token = _make_app(client, "对话分享应用")
    _patch(client, app["id"], allow_share_conversation=True)
    invoked = client.post(
        f"/public/apps/{token}/invoke?mode=json&conversation_id=share-1",
        json={"inputs": {"q": "分享内容"}},
    )
    assert invoked.status_code == 200, invoked.text

    created = client.post(
        f"/public/apps/{token}/shares",
        json={"conversation_id": "share-1"},
    )
    assert created.status_code == 200, created.text
    share_token = created.json()["share_token"]
    assert created.json()["share_url"] == f"/share/c/{share_token}"

    shared = client.get(f"/public/apps/shares/{share_token}")
    assert shared.status_code == 200, shared.text
    payload = shared.json()
    assert payload["app"]["name"] == "对话分享应用"
    contents = [item["content"] for item in payload["messages"]]
    assert "分享内容" in contents
    assert any(item["role"] == "assistant" for item in payload["messages"])

    # 关闭开关后链接立即失效
    _patch(client, app["id"], allow_share_conversation=False)
    assert client.get(f"/public/apps/shares/{share_token}").status_code == 404

    # 未开启时也不允许生成
    denied = client.post(
        f"/public/apps/{token}/shares",
        json={"conversation_id": "share-1"},
    )
    assert denied.status_code == 403
