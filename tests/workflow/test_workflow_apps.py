"""工作流发布应用：管理员创建、成员使用、固定版本。"""
from __future__ import annotations

import pytest

from app.core.workflow_engine import runner as wf_runner
from app.services import workflow_app_service as app_service
from app.services import workflow_memory_service as memory_service
from tests.workflow.conftest import login_as


def _graph(result_prefix: str = "") -> dict:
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
                    "variables": [{"name": "q", "type": "string", "required": True}],
                },
            },
            {
                "id": "end_1",
                "type": "end",
                "title": "结束",
                "position": {"x": 240, "y": 0},
                "data": {
                    "outputs": [
                        {"name": "result", "value": f"{result_prefix}{{{{#start_1.q#}}}}"}
                    ]
                },
            },
        ],
        "edges": [{"id": "e1", "source": "start_1", "target": "end_1"}],
        "features": {},
    }


def _publish(client, workflow_id: int) -> None:
    res = client.post(f"/workflows/{workflow_id}/publish", json={"note": "test"})
    assert res.status_code == 200, res.text


def test_create_app_is_idempotent_per_workflow(alice_env):
    """发布即上线后，应用在发布时就建好了；再次创建应返回同一条记录。

    一个工作流仍然只有一个应用，只是接口从「报错」改成「幂等返回」，
    老的调用方（先发布、再 POST /apps）不需要改。
    """
    client = alice_env.client
    wf = client.post(
        "/workflows", json={"name": "单应用工作流", "graph_dsl": _graph()}
    ).json()
    _publish(client, wf["id"])

    first = client.post("/apps", json={"workflow_id": wf["id"], "name": "第一个"})
    assert first.status_code == 201, first.text
    second = client.post("/apps", json={"workflow_id": wf["id"], "name": "第二个"})
    assert second.status_code == 201, second.text
    assert second.json()["id"] == first.json()["id"]
    assert second.json()["name"] == "第二个"


def test_app_create_pin_member_run_and_refresh(alice_env, monkeypatch):
    monkeypatch.setattr(app_service, "SessionLocal", alice_env.session_factory)
    client = alice_env.client
    wf = client.post(
        "/workflows", json={"name": "应用真机测试", "graph_dsl": _graph()}
    ).json()
    _publish(client, wf["id"])

    created = client.post("/apps", json={"workflow_id": wf["id"], "name": "问一问"})
    assert created.status_code == 201, created.text
    app = created.json()
    assert app["workflow_id"] == wf["id"]
    assert app["version"] == 1
    assert app["inputs"][0]["name"] == "q"
    slug = app["slug"]
    app_id = app["id"]

    # 创建响应就带上来源工作流名（卡片要显示「这个应用跑的是哪条流程」）
    assert app["workflow_name"] == "应用真机测试"

    admin_listed = client.get("/apps?include_disabled=true").json()
    admin_item = next(item for item in admin_listed if item["slug"] == slug)
    assert admin_item["workflow_id"] == wf["id"]
    assert admin_item["workflow_name"] == "应用真机测试"
    assert admin_item["run_as_user_id"] == 1

    login_as(alice_env, 3)  # carol：同组织成员
    listed = client.get("/apps").json()
    member_item = next(item for item in listed if item["slug"] == slug)
    assert member_item["run_as_user_id"] is None
    # 成员拿不到 workflow_id，但来源名字要能看到（卡片上就是这行）
    assert member_item["workflow_name"] == "应用真机测试"
    detail = client.get(f"/apps/{slug}")
    assert detail.status_code == 200, detail.text
    assert detail.json()["name"] == "问一问"
    missing = client.post(f"/apps/{slug}/run", json={"inputs": {}})
    assert missing.status_code == 400
    run = client.post(
        f"/apps/{slug}/run", json={"inputs": {"q": "第一次"}}
    )
    assert run.status_code == 200, run.text
    assert run.json()["status"] == "succeeded"
    assert run.json()["outputs"]["result"] == "第一次"

    # 发布即上线：发布 v2 后，应用自动切到 v2
    login_as(alice_env, 1)
    patched = client.patch(
        f"/workflows/{wf['id']}",
        json={"graph_dsl": _graph("v2-"), "expected_revision": 0},
    )
    assert patched.status_code == 200, patched.text
    _publish(client, wf["id"])

    login_as(alice_env, 3)
    old_run = client.post(f"/apps/{slug}/run", json={"inputs": {"q": "第二次"}})
    assert old_run.status_code == 200, old_run.text
    assert old_run.json()["outputs"]["result"] == "v2-第二次"

    # 再显式同步一次是幂等的：版本仍然是 2
    login_as(alice_env, 1)
    refreshed = client.patch(f"/apps/{app_id}", json={"refresh_version": True})
    assert refreshed.status_code == 200, refreshed.text
    assert refreshed.json()["version"] == 2

    login_as(alice_env, 3)
    new_run = client.post(f"/apps/{slug}/run", json={"inputs": {"q": "第三次"}})
    assert new_run.status_code == 200, new_run.text
    assert new_run.json()["outputs"]["result"] == "v2-第三次"


def test_non_admin_cannot_create_or_manage_app(alice_env, monkeypatch):
    monkeypatch.setattr(app_service, "SessionLocal", alice_env.session_factory)
    client = alice_env.client
    wf = client.post(
        "/workflows", json={"name": "应用权限测试", "graph_dsl": _graph()}
    ).json()
    _publish(client, wf["id"])
    login_as(alice_env, 3)
    res = client.post("/apps", json={"workflow_id": wf["id"]})
    assert res.status_code == 403


def test_disabled_app_cannot_issue_token(alice_env, monkeypatch):
    monkeypatch.setattr(app_service, "SessionLocal", alice_env.session_factory)
    client = alice_env.client
    wf = client.post(
        "/workflows", json={"name": "停用应用测试", "graph_dsl": _graph()}
    ).json()
    _publish(client, wf["id"])
    app = client.post("/apps", json={"workflow_id": wf["id"]}).json()
    disabled = client.patch(f"/apps/{app['id']}", json={"is_enabled": False})
    assert disabled.status_code == 200, disabled.text
    assert client.post(f"/apps/{app['id']}/token").status_code == 409


def test_daily_quota_limits_app_runs(alice_env, monkeypatch):
    monkeypatch.setattr(app_service, "SessionLocal", alice_env.session_factory)
    client = alice_env.client
    wf = client.post(
        "/workflows", json={"name": "配额应用测试", "graph_dsl": _graph()}
    ).json()
    _publish(client, wf["id"])
    app = client.post("/apps", json={"workflow_id": wf["id"]}).json()
    limited = client.patch(
        f"/apps/{app['id']}", json={"daily_run_limit": 1}
    )
    assert limited.status_code == 200, limited.text
    assert limited.json()["daily_run_limit"] == 1

    first = client.post(f"/apps/{app['slug']}/run", json={"inputs": {"q": "第一次"}})
    assert first.status_code == 200, first.text
    second = client.post(f"/apps/{app['slug']}/run", json={"inputs": {"q": "第二次"}})
    assert second.status_code == 429, second.text


def test_daily_quota_is_authoritative_at_run_row_creation(alice_env):
    """建 run 行之前必须自己判额度，这是唯一没有并发缝隙的位置。

    应用层的 `_preflight_daily_quota` 只查不写：两个并发请求能同时读到同一个
    旧计数、双双放行。所以权威判定和 INSERT 必须在同一个会话里、由 `start_run`
    在 `_START_LOCK` 临界区内一起做完。上面那个 API 用例即使漏掉这条也照样过
    （预检会先返回 429），因此这里直接打 `_db_create_run` 把新逻辑钉住。
    """
    def create() -> int:
        return wf_runner._db_create_run(
            1,  # tenant_id
            1,  # workflow_id
            1,  # user_id
            "published",
            "api",
            {},
            2,
            None,  # workflow_version_id
            None,  # payload_scope
            app_id=7,
            daily_run_limit=1,
        )

    assert create() > 0
    with pytest.raises(wf_runner.AppDailyRunLimitError) as exc_info:
        create()
    assert exc_info.value.limit == 1


def _file_graph() -> dict:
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
                        {"name": "doc", "type": "document", "required": True}
                    ],
                },
            },
            {
                "id": "end_1",
                "type": "end",
                "title": "结束",
                "position": {"x": 240, "y": 0},
                "data": {
                    "outputs": [
                        {"name": "result", "value": "{{#start_1.doc#}}"}
                    ]
                },
            },
        ],
        "edges": [{"id": "e1", "source": "start_1", "target": "end_1"}],
        "features": {},
    }


def _stream_graph() -> dict:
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
                    "variables": [{"name": "q", "type": "string", "required": True}],
                },
            },
            {
                "id": "llm_1",
                "type": "llm",
                "title": "模型",
                "position": {"x": 240, "y": 0},
                "data": {
                    "provider": "custom",
                    "model": "test-model",
                    "api_base": "http://mock.local/v1",
                    "api_key": "test-key",
                    "prompt": "{{#start_1.q#}}",
                    "stream": True,
                    "is_result": True,
                },
            },
            {
                "id": "end_1",
                "type": "end",
                "title": "结束",
                "position": {"x": 480, "y": 0},
                "data": {
                    "outputs": [
                        {"name": "result", "value": "{{#llm_1.text#}}"}
                    ]
                },
            },
        ],
        "edges": [
            {"id": "e1", "source": "start_1", "target": "llm_1"},
            {"id": "e2", "source": "llm_1", "target": "end_1"},
        ],
        "features": {},
    }


def _branch_stream_graph() -> dict:
    """两个互斥分支，每个分支一个最终结果节点；A 分支前面还有一个中间 LLM。"""
    llm = {
        "provider": "custom",
        "model": "test-model",
        "api_base": "http://mock.local/v1",
        "api_key": "test-key",
        "prompt": "{{#start_1.q#}}",
        "stream": True,
    }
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
                        {"name": "q", "type": "string", "required": True},
                        {"name": "branch", "type": "string", "required": True},
                    ],
                },
            },
            {
                "id": "if_1",
                "type": "if_else",
                "title": "判断器",
                "position": {"x": 180, "y": 0},
                "data": {
                    "cases": [
                        {
                            "id": "a",
                            "title": "分支 A",
                            "logical": "and",
                            "conditions": [
                                {
                                    "left": "{{#start_1.branch#}}",
                                    "operator": "eq",
                                    "right": "a",
                                }
                            ],
                        }
                    ]
                },
            },
            {
                "id": "llm_middle",
                "type": "llm",
                "title": "中间处理",
                "position": {"x": 360, "y": -80},
                "data": {**llm, "is_result": False},
            },
            {
                "id": "llm_a",
                "type": "llm",
                "title": "分支 A 最终",
                "position": {"x": 540, "y": -80},
                "data": {**llm, "is_result": True},
            },
            {
                "id": "llm_b",
                "type": "llm",
                "title": "分支 B 最终",
                "position": {"x": 360, "y": 80},
                "data": {**llm, "is_result": True},
            },
            {
                "id": "end_a",
                "type": "end",
                "title": "结束 A",
                "position": {"x": 720, "y": -80},
                "data": {
                    "outputs": [{"name": "result", "value": "{{#llm_a.text#}}"}]
                },
            },
            {
                "id": "end_b",
                "type": "end",
                "title": "结束 B",
                "position": {"x": 540, "y": 80},
                "data": {
                    "outputs": [{"name": "result", "value": "{{#llm_b.text#}}"}]
                },
            },
        ],
        "edges": [
            {"id": "e1", "source": "start_1", "target": "if_1"},
            {
                "id": "e2",
                "source": "if_1",
                "target": "llm_middle",
                "sourceHandle": "case-a",
            },
            {"id": "e3", "source": "llm_middle", "target": "llm_a"},
            {"id": "e4", "source": "llm_a", "target": "end_a"},
            {
                "id": "e5",
                "source": "if_1",
                "target": "llm_b",
                "sourceHandle": "else",
            },
            {"id": "e6", "source": "llm_b", "target": "end_b"},
        ],
        "features": {},
    }


def _prepare_public_app(alice_env, graph: dict, name: str) -> tuple[object, dict, str]:
    client = alice_env.client
    wf = client.post("/workflows", json={"name": name, "graph_dsl": graph}).json()
    _publish(client, wf["id"])
    app = client.post("/apps", json={"workflow_id": wf["id"], "name": name}).json()
    bound = client.patch(f"/apps/{app['id']}", json={"run_as_user_id": 3})
    assert bound.status_code == 200, bound.text
    issued = client.post(f"/apps/{app['id']}/token")
    assert issued.status_code == 200, issued.text
    return wf, app, issued.json()["token"]


def _mock_streaming_llm(monkeypatch, chunks=("你", "好")) -> None:
    import json

    import httpx

    from app.core.workflow_engine.executors import llm as llm_mod

    lines = [
        f"data: {json.dumps({'choices': [{'delta': {'content': chunk}}]}, ensure_ascii=False)}\n\n"
        for chunk in chunks
    ]
    lines.append(
        'data: {"choices": [{"delta": {}, "finish_reason": "stop"}],'
        ' "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5}}\n\n'
    )
    lines.append("data: [DONE]\n\n")
    sse = "".join(lines).encode("utf-8")
    transport = httpx.MockTransport(lambda request: httpx.Response(200, content=sse))
    real_client = httpx.AsyncClient

    def factory(*args, **kwargs):
        kwargs.pop("transport", None)
        return real_client(transport=transport, *args, **kwargs)

    monkeypatch.setattr(llm_mod.httpx, "AsyncClient", factory)


def test_resolve_mode_auto_follows_is_result_branch():
    graph = _branch_stream_graph()
    mode, target, candidates = app_service._resolve_invoke_mode(graph, "auto", None)
    assert mode == "stream"
    assert target is None
    assert {item["id"] for item in candidates} == {"llm_a", "llm_b"}

    # 没有任何最终结果节点时不再回退旧规则
    no_result = _branch_stream_graph()
    for node in no_result["nodes"]:
        if node["id"] in {"llm_a", "llm_b"}:
            node["data"].pop("is_result", None)
    mode, target, _ = app_service._resolve_invoke_mode(no_result, "auto", None)
    assert (mode, target) == ("json", None)
    with pytest.raises(Exception) as exc:
        app_service._resolve_invoke_mode(no_result, "stream", None)
    assert getattr(exc.value, "status_code", None) == 400


def test_public_invoke_json_execution_identity_and_revoke(alice_env, monkeypatch):
    monkeypatch.setattr(app_service, "SessionLocal", alice_env.session_factory)
    client = alice_env.client
    wf, app, token = _prepare_public_app(alice_env, _graph(), "公开单请求应用")

    public = client.get(f"/public/apps/{token}")
    assert public.status_code == 200, public.text
    assert public.json()["inputs"][0]["name"] == "q"
    assert public.json()["stream_nodes"] == []

    result = client.post(
        f"/public/apps/{token}/invoke", json={"inputs": {"q": "单请求运行"}}
    )
    assert result.status_code == 200, result.text
    assert "application/json" in result.headers["content-type"]
    body = result.json()
    assert body["status"] == "succeeded"
    assert body["outputs"]["result"] == "单请求运行"

    # 旧异步入口必须整体下线
    for path in ("runs", "webhook", "inputs"):
        old = client.post(f"/public/apps/{token}/{path}", json={"inputs": {}})
        assert old.status_code == 404, (path, old.status_code, old.text)

    audit = client.get(f"/apps/{app['id']}/runs")
    assert audit.status_code == 200, audit.text
    assert {item["trigger"] for item in audit.json()} == {"api"}
    assert {item["created_by"] for item in audit.json()} == {3}

    no_stream = client.post(
        f"/public/apps/{token}/invoke?mode=stream",
        json={"inputs": {"q": "不应流式"}},
    )
    assert no_stream.status_code == 400, no_stream.text

    revoked = client.delete(f"/apps/{app['id']}/token")
    assert revoked.status_code == 200, revoked.text
    assert revoked.json()["access_token"] is None
    assert client.get(f"/public/apps/{token}").status_code == 404


def test_public_invoke_multipart_file_in_same_request(alice_env, monkeypatch):
    from app.services import workflow_input_service

    monkeypatch.setattr(app_service, "SessionLocal", alice_env.session_factory)
    monkeypatch.setattr(workflow_input_service, "SessionLocal", alice_env.session_factory)
    client = alice_env.client
    _, _, token = _prepare_public_app(alice_env, _file_graph(), "公开文件单请求应用")

    result = client.post(
        f"/public/apps/{token}/invoke",
        data={"inputs": "{}"},
        files={"doc": ("note.txt", b"hello single step", "text/plain")},
    )
    assert result.status_code == 200, result.text
    body = result.json()
    assert body["status"] == "succeeded", body
    assert body["outputs"]["result"]["name"] == "note.txt"
    assert body["outputs"]["result"]["size"] == len(b"hello single step")

    missing = client.post(
        f"/public/apps/{token}/invoke", json={"inputs": {}}
    )
    assert missing.status_code == 400, missing.text

    as_json = client.post(
        f"/public/apps/{token}/invoke",
        json={"inputs": {"doc": "asset://1"}},
    )
    assert as_json.status_code == 400, as_json.text
    assert "multipart/form-data" in as_json.json()["detail"]


def test_public_invoke_streams_llm_answer(alice_env, monkeypatch):
    import httpx

    from app.core.workflow_engine.executors import llm as llm_mod

    monkeypatch.setattr(app_service, "SessionLocal", alice_env.session_factory)
    sse = (
        'data: {"choices": [{"delta": {"content": "你"}}]}\n\n'
        'data: {"choices": [{"delta": {"content": "好"}}]}\n\n'
        'data: {"choices": [{"delta": {}, "finish_reason": "stop"}],'
        ' "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5}}\n\n'
        "data: [DONE]\n\n"
    ).encode("utf-8")
    transport = httpx.MockTransport(lambda request: httpx.Response(200, content=sse))
    real_client = httpx.AsyncClient

    def factory(*args, **kwargs):
        kwargs.pop("transport", None)
        return real_client(transport=transport, *args, **kwargs)

    monkeypatch.setattr(llm_mod.httpx, "AsyncClient", factory)

    client = alice_env.client
    _, app, token = _prepare_public_app(alice_env, _stream_graph(), "公开流式应用")
    assert app["stream_nodes"] == [{"id": "llm_1", "title": "模型"}]
    meta = client.get(f"/public/apps/{token}").json()
    assert meta["stream_nodes"] == [{"id": "llm_1", "title": "模型"}]

    with client.stream(
        "POST",
        f"/public/apps/{token}/invoke",
        json={"inputs": {"q": "hi"}},
    ) as response:
        assert response.status_code == 200, response.text
        assert "text/event-stream" in response.headers["content-type"]
        text = "".join(response.iter_text())

    assert "event: run.started" in text
    assert "event: answer.delta" in text
    assert '"chunk": "你"' in text
    assert '"chunk": "好"' in text
    assert "event: run.completed" in text
    assert '"result": "你好"' in text


def test_public_invoke_auto_follows_branch_without_stream_node_id(alice_env, monkeypatch):
    monkeypatch.setattr(app_service, "SessionLocal", alice_env.session_factory)
    _mock_streaming_llm(monkeypatch)
    client = alice_env.client
    _, app, token = _prepare_public_app(
        alice_env, _branch_stream_graph(), "分支自动流式应用"
    )

    assert {item["id"] for item in app["stream_nodes"]} == {"llm_a", "llm_b"}
    meta = client.get(f"/public/apps/{token}").json()
    assert {item["id"] for item in meta["stream_nodes"]} == {"llm_a", "llm_b"}

    with client.stream(
        "POST",
        f"/public/apps/{token}/invoke?mode=stream",
        json={"inputs": {"q": "hi", "branch": "a"}},
    ) as response:
        assert response.status_code == 200, response.text
        assert "text/event-stream" in response.headers["content-type"]
        text = "".join(response.iter_text())

    assert '"node_id": "llm_a"' in text
    assert "event: answer.started" in text
    assert "event: answer.delta" in text
    # 中间 LLM 也开了输出给用户，但它不是最终结果，不能混进用户流。
    assert '"node_id": "llm_middle"' not in text
    assert '"node_id": "llm_b"' not in text
    assert '"answer_node_id": "llm_a"' in text
    assert '"result": "你好"' in text

    # 不传 mode 时默认 auto，同样自动跟随另一条分支
    with client.stream(
        "POST",
        f"/public/apps/{token}/invoke",
        json={"inputs": {"q": "hi", "branch": "b"}},
    ) as response:
        assert response.status_code == 200, response.text
        assert "text/event-stream" in response.headers["content-type"]
        text = "".join(response.iter_text())
    assert '"node_id": "llm_b"' in text
    assert '"node_id": "llm_a"' not in text
    assert '"answer_node_id": "llm_b"' in text
    assert '"result": "你好"' in text


def test_app_memory_management_endpoints(alice_env, monkeypatch):
    client = alice_env.client
    wf = client.post(
        "/workflows", json={"name": "记忆管理应用", "graph_dsl": _graph()}
    ).json()
    _publish(client, wf["id"])
    created = client.post("/apps", json={"workflow_id": wf["id"], "name": "记忆应用"})
    assert created.status_code == 201, created.text
    app_id = created.json()["id"]
    task_id = f"workflow:{wf['id']}"
    seen: dict[str, tuple] = {}

    async def fake_list(tenant_id, user_id, *, task_id="", limit=100):
        seen["list"] = (tenant_id, user_id, task_id)
        return [
            {
                "id": "m1",
                "memory": "用户是老师",
                "created_at": "2026-10-27T10:00:00",
                "metadata": {
                    "type": "profile",
                    "scope": "user",
                    "confidence": 0.9,
                },
            },
            {
                "id": "m2",
                "memory": "方案不能写薪资要求",
                "created_at": "2026-10-27T11:00:00",
                "metadata": {
                    "type": "constraint",
                    "scope": "task",
                    "task_id": task_id,
                    "confidence": 0.55,
                    "entity": "人才培养方案",
                    "status": "active",
                    "conflict": True,
                    "revision": 2,
                    "source": "user_confirmed",
                },
            },
        ]

    async def fake_update(tenant_id, user_id, memory_id, *, content, task_id=""):
        seen["update"] = (tenant_id, user_id, memory_id, content, task_id)
        return True

    async def fake_delete(tenant_id, user_id, memory_id, *, task_id=""):
        seen["delete"] = (tenant_id, user_id, memory_id, task_id)
        return True

    async def fake_resolve(tenant_id, user_id, memory_id, *, task_id=""):
        seen["resolve"] = (tenant_id, user_id, memory_id, task_id)
        return True

    monkeypatch.setattr(memory_service, "enabled", lambda: True)
    monkeypatch.setattr(memory_service, "list_memories", fake_list)
    monkeypatch.setattr(memory_service, "update_memory", fake_update)
    monkeypatch.setattr(memory_service, "delete_memory", fake_delete)
    monkeypatch.setattr(memory_service, "resolve_conflict", fake_resolve)

    listed = client.get(f"/apps/{app_id}/memories")
    assert listed.status_code == 200, listed.text
    items = listed.json()
    assert [item["id"] for item in items] == ["m1", "m2"]
    assert items[1]["type_label"] == "约束与要求"
    assert items[1]["entity"] == "人才培养方案"
    assert items[1]["uncertain"] is True
    assert items[1]["conflict"] is True
    assert items[1]["revision"] == 2
    assert items[1]["source"] == "user_confirmed"
    assert seen["list"] == (1, 1, task_id)

    updated = client.patch(
        f"/apps/{app_id}/memories/m2", json={"content": "方案里不能写薪资要求"}
    )
    assert updated.status_code == 200, updated.text
    assert seen["update"] == (1, 1, "m2", "方案里不能写薪资要求", task_id)

    resolved = client.post(f"/apps/{app_id}/memories/m2/resolve")
    assert resolved.status_code == 200, resolved.text
    assert seen["resolve"] == (1, 1, "m2", task_id)

    deleted = client.delete(f"/apps/{app_id}/memories/m2")
    assert deleted.status_code == 200, deleted.text
    assert seen["delete"] == (1, 1, "m2", task_id)
