"""P1/P2 编辑预览、应用、多轮和撤销的 API 集成测试。"""
from __future__ import annotations

import json

from app.core import request_limits
from app.services import workflow_copilot_service as service
from tests.workflow.conftest import LINEAR_GRAPH


def _catalog():
    return service._Catalog(
        model=service._CopilotModel(
            name="测试模型",
            vendor="deepseek",
            model_name="deepseek-flash",
            api_base="https://api.deepseek.com/v1",
            api_key="test-key",
        ),
        kb_ids=set(),
        skill_ids=set(),
        tool_ids=set(),
        server_ids=set(),
        resources_text="无",
    )


def _fake_ops(*, current_graph, catalog, current_meta, prompt, **kwargs):
    title = "AI-首轮标题" if "再改" not in prompt else "AI-二轮标题"
    op = {"op": "update_node", "node_id": "code_1", "title": title}
    result = service._apply_ops(
        current_graph=current_graph,
        ops=[op],
        catalog=catalog,
        current_meta=current_meta,
    )
    result.summary = "修改代码节点标题"
    result.prompt_tokens = 10
    result.completion_tokens = 5
    return result


def test_edit_preview_apply_multi_turn_and_undo(alice_env, monkeypatch):
    request_limits.get_copilot_limiter().reset()
    monkeypatch.setattr(service, "SessionLocal", alice_env.session_factory)
    monkeypatch.setattr(service, "_load_catalog", lambda tenant_id, user_id=None: _catalog())

    async def fake_generate_ops(**kwargs):
        return _fake_ops(**kwargs)

    async def fake_agent(**kwargs):
        return _fake_ops(**kwargs)

    monkeypatch.setattr(service, "_generate_ops", fake_generate_ops)
    monkeypatch.setattr(service, "_generate_ops_with_tools", fake_agent)
    client = alice_env.client

    wf = client.post(
        "/workflows",
        json={"name": "P1 编辑测试", "graph_dsl": json.loads(json.dumps(LINEAR_GRAPH))},
    ).json()
    wid = wf["id"]

    created = client.post(
        "/workflows/copilot/sessions",
        json={
            "prompt": "把代码节点标题改一下",
            "mode": "edit",
            "workflow_id": wid,
            "client_session_id": "p1-edit-1",
        },
    )
    assert created.status_code == 200, created.text
    session = created.json()
    sid = session["id"]
    assert session["mode"] == "edit" and session["status"] == "pending"

    with client.stream("POST", f"/workflows/copilot/sessions/{sid}/stream") as stream:
        assert stream.status_code == 200
        text = "".join(stream.iter_text())
    assert "event: graph.preview" in text
    assert "event: session.preview" in text

    preview = client.get(f"/workflows/copilot/sessions/{sid}").json()
    assert preview["status"] == "preview"
    assert preview["working_graph"]["nodes"][1]["title"] == "AI-首轮标题"
    # 预览还没有写进工作流
    assert client.get(f"/workflows/{wid}").json()["revision"] == 0

    applied = client.post(f"/workflows/copilot/sessions/{sid}/apply", json={})
    assert applied.status_code == 200, applied.text
    assert applied.json()["revision"] == 1
    wf_after = client.get(f"/workflows/{wid}").json()
    assert wf_after["graph_dsl"]["nodes"][1]["title"] == "AI-首轮标题"

    # P2：继续一轮修改
    last_seq = client.get(f"/workflows/copilot/sessions/{sid}").json()["last_seq"]
    follow = client.post(
        f"/workflows/copilot/sessions/{sid}/messages",
        json={"prompt": "再改一个标题"},
    )
    assert follow.status_code == 200, follow.text
    follow_session = follow.json()
    assert follow_session["status"] == "pending"
    with client.stream(
        "POST",
        f"/workflows/copilot/sessions/{sid}/stream?after_seq={last_seq}",
    ) as stream:
        assert stream.status_code == 200
        text2 = "".join(stream.iter_text())
    assert "event: graph.preview" in text2
    applied2 = client.post(f"/workflows/copilot/sessions/{sid}/apply", json={})
    assert applied2.status_code == 200
    assert applied2.json()["revision"] == 2

    detail = client.get(f"/workflows/copilot/sessions/{sid}").json()
    assert detail["messages"]
    assert detail["turn_no"] == 2
    assert [(turn["turn_no"], turn["status"]) for turn in detail["turns"]] == [
        (1, "applied"),
        (2, "applied"),
    ]

    # 不能跳过最新一轮直接撤销更早的轮次
    skipped = client.post(f"/workflows/copilot/sessions/{sid}/turns/1/undo")
    assert skipped.status_code == 409, skipped.text

    undo = client.post(f"/workflows/copilot/sessions/{sid}/turns/2/undo")
    assert undo.status_code == 200, undo.text
    assert undo.json()["revision"] == 3
    # 撤销回第一轮 AI 修改后的图
    assert client.get(f"/workflows/{wid}").json()["graph_dsl"]["nodes"][1]["title"] == "AI-首轮标题"

    # 逐轮继续撤销第一轮：revision 会继续前进，但图回到原始草稿
    undo1 = client.post(f"/workflows/copilot/sessions/{sid}/turns/1/undo")
    assert undo1.status_code == 200, undo1.text
    assert undo1.json()["revision"] == 4
    assert client.get(f"/workflows/{wid}").json()["graph_dsl"]["nodes"][1]["title"] == "处理"
    turns = client.get(f"/workflows/copilot/sessions/{sid}").json()["turns"]
    assert [turn["status"] for turn in turns] == ["reverted", "reverted"]
