"""MaxKB 兼容适配层：包络、鉴权、会话、参数/文件映射、记录接口与 re_chat。"""

from __future__ import annotations

import pytest

from app.services import workflow_app_service as app_service
from app.services import workflow_input_service


@pytest.fixture(autouse=True)
def _use_test_db(alice_env, monkeypatch):
    monkeypatch.setattr(app_service, "SessionLocal", alice_env.session_factory)
    monkeypatch.setattr(workflow_input_service, "SessionLocal", alice_env.session_factory)


def _graph(*, with_domain: bool = False, with_document: bool = False) -> dict:
    variables = [{"name": "q", "type": "string", "required": True}]
    if with_domain:
        variables.append({"name": "domain", "type": "string", "required": True})
    if with_document:
        variables.append({"name": "document", "type": "document", "required": False})
    return {
        "version": "1.0",
        "nodes": [
            {
                "id": "start_1", "type": "start", "title": "开始",
                "position": {"x": 0, "y": 0},
                "data": {"trigger": "user_input", "variables": variables},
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


def _make_app(client, *, name: str, graph: dict) -> dict:
    wf = client.post("/workflows", json={"name": name, "graph_dsl": graph}).json()
    assert client.post(f"/workflows/{wf['id']}/publish", json={"note": "test"}).status_code == 200
    created = client.post("/apps", json={"workflow_id": wf["id"], "name": name})
    assert created.status_code == 201, created.text
    return created.json()


def _token(client, app_id: int) -> str:
    response = client.post(f"/apps/{app_id}/token")
    assert response.status_code == 200, response.text
    return response.json()["token"]


def _headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _data(response) -> dict:
    body = response.json()
    assert body["code"] == 200, body
    return body["data"]


def test_open_profile_and_chat_mapping(alice_env):
    client = alice_env.client
    app = _make_app(client, name="MaxKB 兼容应用", graph=_graph(with_domain=True))
    token = _token(client, app["id"])

    opened = client.get("/chat/api/open", headers=_headers(token))
    assert opened.status_code == 200, opened.text
    chat_id = opened.json()["data"]
    assert chat_id

    profile = client.get("/chat/api/application/profile", headers=_headers(token))
    assert profile.status_code == 200, profile.text
    data = profile.json()["data"]
    assert {field["name"] for field in data["input_fields"]} == {"q", "domain"}
    assert data["type"] == "WORK_FLOW"
    base_node = data["work_flow"]["nodes"][0]
    assert base_node["id"] == "base-node"
    api_fields = base_node["properties"]["api_input_field_list"]
    assert {item["variable"] for item in api_fields} == {"q", "domain"}
    assert data["show_source"] is True

    result = client.post(
        f"/chat/api/chat_message/{chat_id}",
        headers=_headers(token),
        json={"message": "你好", "stream": False, "form_data": {"domain": "教育"}},
    )
    assert result.status_code == 200, result.text
    body = _data(result)
    assert body["chat_id"] == chat_id
    assert body["content"] == "你好"
    assert body["is_end"] is True
    assert body["operate"] is True
    assert "id" in body and body["id"]
    assert body["completion_tokens"] >= 0
    assert body["answer_list"][0]["content"] == "你好"


def test_missing_required_form_data_is_rejected(alice_env):
    client = alice_env.client
    app = _make_app(client, name="MaxKB 必填应用", graph=_graph(with_domain=True))
    token = _token(client, app["id"])
    chat_id = client.get("/chat/api/open", headers=_headers(token)).json()["data"]

    result = client.post(
        f"/chat/api/chat_message/{chat_id}",
        headers=_headers(token),
        json={"message": "你好", "stream": False},
    )
    assert result.status_code == 200
    body = result.json()
    assert body["code"] == 500
    assert "domain" in body["message"]


def test_invalid_api_key_rejected(alice_env):
    response = alice_env.client.get(
        "/chat/api/open", headers={"Authorization": "Bearer not-exist"}
    )
    assert response.status_code == 200
    assert response.json()["code"] == 500


def test_app_scoped_path_and_document_list(alice_env):
    client = alice_env.client
    app = _make_app(client, name="MaxKB 文件应用", graph=_graph(with_document=True))
    token = _token(client, app["id"])
    chat_id = client.get("/chat/api/open", headers=_headers(token)).json()["data"]

    result = client.post(
        f"/chat/api/maxkb-app/chat_message/{chat_id}",
        headers=_headers(token),
        data={"message": "总结文档", "stream": "false"},
        files={"document_list": ("note.txt", b"hello", "text/plain")},
    )
    assert result.status_code == 200, result.text
    assert result.json()["data"]["content"] == "总结文档"


def test_multiple_documents_and_other_list_are_accepted(alice_env):
    client = alice_env.client
    app = _make_app(client, name="MaxKB 多文件应用", graph=_graph(with_document=True))
    token = _token(client, app["id"])
    chat_id = client.get("/chat/api/open", headers=_headers(token)).json()["data"]

    result = client.post(
        f"/chat/api/chat_message/{chat_id}",
        headers=_headers(token),
        data={"message": "比较文档", "stream": "false"},
        files=[
            ("document_list", ("a.txt", b"aaa", "text/plain")),
            ("document_list", ("b.txt", b"bbb", "text/plain")),
            ("other_list", ("c.txt", b"ccc", "text/plain")),
        ],
    )
    assert result.status_code == 200, result.text
    assert result.json()["data"]["content"] == "比较文档"


def _llm_graph() -> dict:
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
                "id": "llm_1", "type": "llm", "title": "回答",
                "position": {"x": 240, "y": 0},
                "data": {
                    "provider": "custom", "model": "test-model",
                    "api_base": "https://example.com/v1", "api_key": "test-key",
                    "prompt": "{{#start_1.q#}}", "is_result": True,
                    "stream": True, "temperature": 0.7, "max_tokens": 64,
                },
            },
            {
                "id": "end_1", "type": "end", "title": "结束",
                "position": {"x": 480, "y": 0},
                "data": {"outputs": [{"name": "result", "value": "{{#llm_1.text#}}"}]},
            },
        ],
        "edges": [
            {"id": "e1", "source": "start_1", "target": "llm_1"},
            {"id": "e2", "source": "llm_1", "target": "end_1"},
        ],
        "features": {},
    }


def test_chat_stream_translates_to_maxkb_data_events(alice_env, monkeypatch):
    from app.core.workflow_engine.executors import llm as wf_llm

    async def fake_chat(cfg, messages, **kwargs):
        emit_reasoning = kwargs.get("emit_reasoning")
        if emit_reasoning:
            emit_reasoning("思考")
        delta = kwargs.get("emit_delta")
        if delta:
            delta("回答")
        return "回答", wf_llm.TokenUsage(), "stop"

    monkeypatch.setattr(wf_llm, "chat_completion", fake_chat)
    client = alice_env.client
    app = _make_app(client, name="MaxKB 流式应用", graph=_llm_graph())
    token = _token(client, app["id"])
    chat_id = client.get("/chat/api/open", headers=_headers(token)).json()["data"]

    with client.stream(
        "POST",
        f"/chat/api/chat_message/{chat_id}",
        headers=_headers(token),
        json={"message": "你好", "stream": True},
    ) as response:
        assert response.status_code == 200, response.text
        text = "".join(response.iter_text())

    assert "data:" in text
    assert '"content": "回答"' in text
    assert '"is_end": true' in text
    assert '"operate": true' in text
    assert '"node_id": "llm_1"' in text
    assert '"node_type": "ai-chat-node"' in text
    assert '"usage"' in text
    assert '"reasoning_content": "思考"' in text


def test_chat_response_includes_knowledge_sources(alice_env, monkeypatch):
    from app.api.v1.endpoints import maxkb_compat

    def fake_sources(plan, run_id):
        return [{
            "node_id": "kb_1", "title": "知识库", "kb_id": 26,
            "filename": "a.md", "score": 0.9, "content": "片段",
        }]

    monkeypatch.setattr(maxkb_compat, "_load_knowledge_sources", fake_sources)
    client = alice_env.client
    app = _make_app(client, name="MaxKB 知识来源应用", graph=_graph())
    token = _token(client, app["id"])
    chat_id = client.get("/chat/api/open", headers=_headers(token)).json()["data"]

    result = client.post(
        f"/chat/api/chat_message/{chat_id}",
        headers=_headers(token),
        json={"message": "你好", "stream": False},
    )
    assert result.status_code == 200, result.text
    sources = result.json()["data"]["knowledge_sources"]
    assert sources[0]["filename"] == "a.md"
    assert sources[0]["content"] == "片段"


def test_load_knowledge_sources_reads_node_execution(alice_env):
    from app.models.workflow import WfNodeExecution, WfWorkflowRun

    client = alice_env.client
    app = _make_app(client, name="MaxKB 节点来源应用", graph=_graph())
    token = _token(client, app["id"])
    chat_id = client.get("/chat/api/open", headers=_headers(token)).json()["data"]
    body = client.post(
        f"/chat/api/chat_message/{chat_id}",
        headers=_headers(token),
        json={"message": "你好", "stream": False},
    ).json()["data"]
    run_id = int(body["run_id"])

    with alice_env.session_factory() as db:
        run = db.get(WfWorkflowRun, run_id)
        assert run is not None
        db.add(WfNodeExecution(
            tenant_id=run.tenant_id,
            run_id=run_id,
            node_id="kb_1",
            node_type="knowledge_retrieval",
            title="知识库检索",
            sequence=1,
            status="succeeded",
            outputs={"results": [
                {"text": "命中片段", "filename": "b.md", "score": 0.75, "kb_id": 26},
                {"text": "", "filename": "empty.md"},
            ]},
        ))
        db.commit()
        sources = app_service.load_run_knowledge_sources(
            db, tenant_id=run.tenant_id, app_id=run.app_id, run_id=run_id
        )
    assert sources == [{
        "node_id": "kb_1", "title": "知识库检索", "kb_id": 26,
        "filename": "b.md", "score": 0.75, "content": "命中片段",
    }]


def test_historical_record_detail_and_list(alice_env):
    client = alice_env.client
    app = _make_app(client, name="MaxKB 记录应用", graph=_graph())
    token = _token(client, app["id"])
    chat_id = client.get("/chat/api/open", headers=_headers(token)).json()["data"]
    first = client.post(
        f"/chat/api/chat_message/{chat_id}",
        headers=_headers(token),
        json={"message": "第一问", "stream": False},
    ).json()["data"]
    record_id = first["id"]
    assert record_id

    detail = client.get(
        f"/chat/api/historical_conversation/{chat_id}/record/{record_id}",
        headers=_headers(token),
    )
    assert detail.status_code == 200, detail.text
    data = detail.json()["data"]
    assert data["id"] == record_id
    assert data["problem_text"] == "第一问"
    assert data["answer_text"] == "第一问"
    assert data["knowledge_list"] == []
    assert data["paragraph_list"] == []
    assert any(item["type"] == "start-node" for item in data["execution_details"])

    listing = client.get(
        f"/chat/api/historical_conversation_record/{chat_id}",
        headers=_headers(token),
    )
    assert listing.status_code == 200, listing.text
    page = listing.json()["data"]
    assert page["total"] == 1
    assert page["records"][0]["id"] == record_id


def test_re_chat_reuses_record_id_and_replaces_turn(alice_env):
    client = alice_env.client
    app = _make_app(client, name="MaxKB 重跑应用", graph=_graph())
    token = _token(client, app["id"])
    chat_id = client.get("/chat/api/open", headers=_headers(token)).json()["data"]
    first = client.post(
        f"/chat/api/chat_message/{chat_id}",
        headers=_headers(token),
        json={"message": "第一问", "stream": False},
    ).json()["data"]
    record_id = first["id"]

    rerun = client.post(
        f"/chat/api/chat_message/{chat_id}",
        headers=_headers(token),
        json={"message": "第二问", "stream": False, "re_chat": True, "chat_record_id": record_id},
    )
    assert rerun.status_code == 200, rerun.text
    rerun_data = rerun.json()["data"]
    assert rerun_data["id"] == record_id
    assert rerun_data["content"] == "第二问"

    detail = client.get(
        f"/chat/api/historical_conversation/{chat_id}/record/{record_id}",
        headers=_headers(token),
    ).json()["data"]
    assert detail["problem_text"] == "第二问"

    listing = client.get(
        f"/chat/api/historical_conversation_record/{chat_id}",
        headers=_headers(token),
    ).json()["data"]
    assert listing["total"] == 1


def test_re_chat_unknown_record_is_rejected(alice_env):
    client = alice_env.client
    app = _make_app(client, name="MaxKB 重跑校验应用", graph=_graph())
    token = _token(client, app["id"])
    chat_id = client.get("/chat/api/open", headers=_headers(token)).json()["data"]
    result = client.post(
        f"/chat/api/chat_message/{chat_id}",
        headers=_headers(token),
        json={"message": "你好", "stream": False, "re_chat": True, "chat_record_id": "not-exist"},
    )
    assert result.status_code == 200
    body = result.json()
    assert body["code"] == 500
    assert "record" in body["message"].lower() or "不存在" in body["message"]


def test_openai_completions_block(alice_env):
    client = alice_env.client
    app = _make_app(client, name="OpenAI 兼容应用", graph=_graph())
    token = _token(client, app["id"])

    result = client.post(
        f"/chat/api/{app['id']}/chat/completions",
        headers=_headers(token),
        json={"messages": [{"role": "user", "content": "你好"}]},
    )
    assert result.status_code == 200, result.text
    body = result.json()
    assert body["object"] == "chat.completion"
    assert body["id"]
    assert body["choices"][0]["message"]["role"] == "assistant"
    assert body["choices"][0]["message"]["content"] == "你好"
    assert body["choices"][0]["finish_reason"] == "stop"
    assert body["choices"][0]["chat_id"]
    assert body["usage"]["total_tokens"] >= 0


def test_openai_completions_unscoped_stream(alice_env, monkeypatch):
    from app.core.workflow_engine.executors import llm as wf_llm

    async def fake_chat(cfg, messages, **kwargs):
        emit_reasoning = kwargs.get("emit_reasoning")
        if emit_reasoning:
            emit_reasoning("思考")
        delta = kwargs.get("emit_delta")
        if delta:
            delta("回答")
        return "回答", wf_llm.TokenUsage(), "stop"

    monkeypatch.setattr(wf_llm, "chat_completion", fake_chat)
    client = alice_env.client
    app = _make_app(client, name="OpenAI 流式应用", graph=_llm_graph())
    token = _token(client, app["id"])

    with client.stream(
        "POST",
        "/chat/api/chat/completions",
        headers=_headers(token),
        json={"messages": [{"role": "user", "content": "你好"}], "stream": True},
    ) as response:
        assert response.status_code == 200, response.text
        text = "".join(response.iter_text())

    assert '"object": "chat.completion.chunk"' in text
    assert '"content": "回答"' in text
    assert '"finish_reason": "stop"' in text
    assert '"reasoning_content": "思考"' in text
    assert "[DONE]" not in text


def test_openai_completions_requires_messages(alice_env):
    client = alice_env.client
    app = _make_app(client, name="OpenAI 校验应用", graph=_graph())
    token = _token(client, app["id"])
    result = client.post(
        f"/chat/api/{app['id']}/chat/completions",
        headers=_headers(token),
        json={"messages": []},
    )
    assert result.status_code == 400
    assert result.json()["error"]["message"]


def test_reasoning_in_block_record_and_openai(alice_env, monkeypatch):
    from app.core.workflow_engine.executors import llm as wf_llm

    async def fake_chat(cfg, messages, **kwargs):
        emit_reasoning = kwargs.get("emit_reasoning")
        if emit_reasoning:
            emit_reasoning("思考")
        delta = kwargs.get("emit_delta")
        if delta:
            delta("回答")
        return "回答", wf_llm.TokenUsage(), "stop"

    monkeypatch.setattr(wf_llm, "chat_completion", fake_chat)
    client = alice_env.client
    app = _make_app(client, name="MaxKB 思考应用", graph=_llm_graph())
    token = _token(client, app["id"])
    chat_id = client.get("/chat/api/open", headers=_headers(token)).json()["data"]

    block = client.post(
        f"/chat/api/chat_message/{chat_id}",
        headers=_headers(token),
        json={"message": "你好", "stream": False},
    ).json()["data"]
    assert block["answer_list"][0]["reasoning_content"] == "思考"

    record = client.get(
        f"/chat/api/historical_conversation/{chat_id}/record/{block['id']}",
        headers=_headers(token),
    ).json()["data"]
    assert record["answer_text_list"][0]["reasoning_content"] == "思考"

    openai_block = client.post(
        f"/chat/api/{app['id']}/chat/completions",
        headers=_headers(token),
        json={"messages": [{"role": "user", "content": "你好"}]},
    ).json()
    assert openai_block["choices"][0]["message"]["reasoning_content"] == "思考"
    assert openai_block["choices"][0]["message"]["content"] == "回答"
