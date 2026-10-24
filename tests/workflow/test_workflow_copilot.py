"""工作流 AI 编排：计划规范化、引用校验、会话创建与 SSE 提交。"""
from __future__ import annotations

import pytest

from app.core import request_limits
from app.services import workflow_copilot_service as copilot


def _catalog() -> copilot._Catalog:
    return copilot._Catalog(
        model=copilot._CopilotModel(
            name="DeepSeek · deepseek-flash",
            vendor="deepseek",
            model_name="deepseek-flash",
            api_base="https://api.deepseek.com/v1",
            api_key="test-key",
        ),
        kb_ids={15},
        skill_ids=set(),
        tool_ids=set(),
        server_ids=set(),
        resources_text="知识库：\n- kb_id=15 name=测试库\n默认 LLM：provider=deepseek model=deepseek-flash",
    )


def _raw_plan(llm_prompt: str = "根据资料回答：{{#kb_1.context#}}"):
    return {
        "name": "知识库问答",
        "description": "问答流程",
        "icon": "📚",
        "nodes": [
            {
                "id": "start_1",
                "type": "start",
                "title": "开始",
                "data": {
                    "trigger": "user_input",
                    "variables": [{"name": "query", "type": "string", "required": True}],
                },
            },
            {
                "id": "kb_1",
                "type": "knowledge_retrieval",
                "title": "检索",
                "data": {"kb_id": 15, "query": "{{#start_1.query#}}"},
            },
            {
                "id": "llm_1",
                "type": "llm",
                "title": "回答",
                "data": {"prompt": llm_prompt, "api_key": "must-not-survive"},
            },
            {"id": "end_1", "type": "end", "title": "结束", "data": {"outputs": []}},
        ],
        "edges": [
            {"id": "e1", "source": "start_1", "target": "kb_1"},
            {"id": "e2", "source": "kb_1", "target": "llm_1"},
            {"id": "e3", "source": "llm_1", "target": "end_1"},
        ],
        "features": {},
    }


def test_normalize_plan_fills_model_layout_and_defaults():
    dsl = copilot._normalize_plan(_raw_plan(), _catalog(), "需求")
    llm = next(node for node in dsl["nodes"] if node["id"] == "llm_1")
    assert llm["data"]["provider"] == "deepseek"
    assert llm["data"]["model"] == "deepseek-flash"
    assert llm["data"]["model_type"] == "llm"
    assert "api_key" not in llm["data"]
    assert next(node for node in dsl["nodes"] if node["id"] == "end_1")["data"]["outputs"]
    assert all("position" in node for node in dsl["nodes"])
    positions = {node["id"]: node["position"]["x"] for node in dsl["nodes"]}
    assert positions["start_1"] < positions["kb_1"] < positions["llm_1"] < positions["end_1"]


def test_normalize_plan_rejects_wrong_upstream_variable():
    with pytest.raises(copilot.CopilotError) as exc:
        copilot._normalize_plan(
            _raw_plan("根据资料回答：{{#kb_1.text#}}"), _catalog(), "需求"
        )
    assert "kb_1.text" in str(exc.value)
    assert "kb_1.context" in str(exc.value)


def test_normalize_plan_rejects_unknown_knowledge_base():
    raw = _raw_plan()
    raw["nodes"][1]["data"]["kb_id"] = 999
    with pytest.raises(copilot.CopilotError) as exc:
        copilot._normalize_plan(raw, _catalog(), "需求")
    assert "知识库 999" in str(exc.value)


def test_extract_json_accepts_fenced_output():
    text = '说明\n```json\n{"nodes":[],"edges":[]}\n```\n结束'
    assert copilot._extract_json(text) == {"nodes": [], "edges": []}


def test_create_and_get_copilot_session(client_env):
    client = client_env.client
    request_limits.get_copilot_limiter().reset()
    resp = client.post(
        "/workflows/copilot/sessions",
        json={"prompt": "创建一个问答工作流", "client_session_id": "cop-test-create"},
    )
    assert resp.status_code == 200, resp.text
    session = resp.json()
    assert session["status"] == "pending"
    assert session["workflow_id"] > 0

    detail = client.get(f"/workflows/copilot/sessions/{session['id']}")
    assert detail.status_code == 200
    assert detail.json()["prompt"] == "创建一个问答工作流"

    wf = client.get(f"/workflows/{session['workflow_id']}")
    assert wf.status_code == 200
    assert wf.json()["graph_dsl"]["nodes"][0]["type"] == "start"


def test_stream_commits_final_graph(alice_env, monkeypatch):
    from app.services import workflow_copilot_service as service

    request_limits.get_copilot_limiter().reset()
    monkeypatch.setattr(service, "SessionLocal", alice_env.session_factory)
    monkeypatch.setattr(service, "_load_catalog", lambda tenant_id, user_id=None: _catalog())

    async def fake_plan(prompt, catalog):
        return service._PlanResult(dsl=service._normalize_plan(_raw_plan(), catalog, prompt))

    monkeypatch.setattr(service, "_generate_plan", fake_plan)

    async def _no_skeleton(*_args, **_kwargs):
        # 本用例验证的是「全量生成 → 事件 → 落库」；骨架阶段会真的调模型，这里桩掉。
        return None

    monkeypatch.setattr(service, "_generate_skeleton", _no_skeleton)
    client = alice_env.client
    resp = client.post(
        "/workflows/copilot/sessions",
        json={"prompt": "创建一个知识库问答工作流", "client_session_id": "cop-test-stream"},
    )
    assert resp.status_code == 200, resp.text
    session = resp.json()
    sid, wid = session["id"], session["workflow_id"]

    with client.stream("POST", f"/workflows/copilot/sessions/{sid}/stream") as stream:
        assert stream.status_code == 200, stream.read().decode("utf-8", "replace")
        text = "".join(stream.iter_text())
    assert "event: graph.node" in text
    assert "event: graph.committed" in text
    assert "event: session.done" in text

    detail = client.get(f"/workflows/copilot/sessions/{sid}").json()
    assert detail["status"] == "committed"
    wf = client.get(f"/workflows/{wid}").json()
    assert wf["revision"] == 1
    assert [node["id"] for node in wf["graph_dsl"]["nodes"]] == [
        "start_1", "kb_1", "llm_1", "end_1"
    ]
    assert wf["graph_dsl"]["nodes"][2]["data"]["model"] == "deepseek-flash"


def test_create_turn_emits_skeleton_before_full_graph(alice_env, monkeypatch):
    """两段式：先发骨架（data 为空）占住画布，再用全量图覆盖成最终配置。

    这里直接驱动 `_run_create_turn` 并把 `_emit` 换成内存收集，而不是读 SSE：
    测试库是单连接共享的 SQLite（StaticPool），SSE 读线程与事件写线程共用
    同一条 DBAPI 连接时事务会互相踩踏，偶发丢事件行，断言就不确定了；
    进程内收集事件顺序与「事件是否落库」无关，是这段逻辑最直接的观测点。
    """
    import asyncio

    from app.services import workflow_copilot_service as service

    request_limits.get_copilot_limiter().reset()
    monkeypatch.setattr(service, "SessionLocal", alice_env.session_factory)

    emitted: list[tuple[str, dict]] = []

    async def fake_emit(session_id, event_type, data):
        emitted.append((event_type, dict(data)))

    async def fake_skeleton(prompt, catalog):
        return service._normalize_skeleton(
            {
                "name": "知识库问答",
                "description": "两段式骨架",
                "icon": "🤖",
                "nodes": [
                    {"id": "start_1", "type": "start", "title": "开始"},
                    {"id": "kb_1", "type": "knowledge_retrieval", "title": "检索"},
                    {"id": "llm_1", "type": "llm", "title": "回答"},
                    {"id": "end_1", "type": "end", "title": "结束"},
                ],
                "edges": [
                    {"id": "e1", "source": "start_1", "target": "kb_1"},
                    {"id": "e2", "source": "kb_1", "target": "llm_1"},
                    {"id": "e3", "source": "llm_1", "target": "end_1"},
                ],
            },
            prompt,
        )

    async def fake_plan(prompt, catalog, skeleton=None):
        assert skeleton is not None, "骨架应作为约束传给第二段"
        return service._PlanResult(dsl=service._normalize_plan(_raw_plan(), catalog, prompt))

    monkeypatch.setattr(service, "_emit", fake_emit)
    monkeypatch.setattr(service, "_generate_skeleton", fake_skeleton)
    monkeypatch.setattr(service, "_generate_plan_with_skeleton", fake_plan)

    client = alice_env.client
    resp = client.post(
        "/workflows/copilot/sessions",
        json={"prompt": "创建一个知识库问答工作流", "client_session_id": "cop-test-skeleton"},
    )
    assert resp.status_code == 200, resp.text
    session = resp.json()
    sid, wid = session["id"], session["workflow_id"]

    snapshot = service._session_snapshot(sid)
    assert snapshot is not None
    asyncio.run(service._run_create_turn(snapshot, _catalog()))

    types = [event_type for event_type, _ in emitted]
    node_slots = [index for index, event_type in enumerate(types) if event_type == "graph.node"]
    assert len(node_slots) == 8, f"骨架 4 个 + 全量 4 个节点都应发 graph.node，实际 {len(node_slots)}"
    skeleton_nodes = [emitted[index][1]["node"] for index in node_slots[:4]]
    full_nodes = [emitted[index][1]["node"] for index in node_slots[4:8]]
    assert [n["id"] for n in skeleton_nodes] == [n["id"] for n in full_nodes]
    # 骨架不带 data，全量带 data —— 这两段就是「先画形状、再填配置」
    assert all(not (n.get("data") or {}) for n in skeleton_nodes)
    assert all((n.get("data") or {}) for n in full_nodes)

    # 顺序：骨架节点/连线 → copilot.plan（整份计划落定）→ 全量节点
    plan_at = types.index("copilot.plan")
    assert all(index < plan_at for index in node_slots[:4]), "骨架节点必须先于 copilot.plan 发出"
    assert all(index > plan_at for index in node_slots[4:8]), "全量节点必须在 copilot.plan 之后发出"
    skeleton_edges = [i for i, t in enumerate(types) if t == "graph.edge"][:3]
    assert all(index < plan_at for index in skeleton_edges)
    # 骨架之后还有一次 copilot.status(applying)，前端据此切到「正在落画布」
    assert types[plan_at + 1] == "copilot.status"
    assert types[-2:] == ["graph.committed", "session.done"]

    detail = client.get(f"/workflows/copilot/sessions/{sid}").json()
    assert detail["status"] == "committed"
    wf = client.get(f"/workflows/{wid}").json()
    assert [node["id"] for node in wf["graph_dsl"]["nodes"]] == [
        "start_1", "kb_1", "llm_1", "end_1"
    ]
    assert wf["graph_dsl"]["nodes"][2]["data"]["model"] == "deepseek-flash"


@pytest.fixture
def client_env(alice_env):
    return alice_env


# ---------- P1/P2 ----------

def test_apply_ops_supports_incremental_edit_and_scope():
    current = {
        "version": "1.0",
        "nodes": [
            {"id": "start_1", "type": "start", "title": "开始",
             "data": {"trigger": "user_input", "variables": [{"name": "q", "type": "string"}]}},
            {"id": "llm_1", "type": "llm", "title": "回答",
             "data": {"provider": "deepseek", "model": "deepseek-flash", "model_type": "llm", "prompt": "{{#start_1.q#}}"}},
            {"id": "end_1", "type": "end", "title": "结束", "data": {"outputs": [{"name": "result", "value": "{{#llm_1.text#}}"}]}},
        ],
        "edges": [
            {"id": "e1", "source": "start_1", "target": "llm_1"},
            {"id": "e2", "source": "llm_1", "target": "end_1"},
        ],
        "features": {},
    }
    result = copilot._apply_ops(
        current_graph=current,
        ops=[{"op": "update_node", "node_id": "llm_1", "data_patch": {"prompt": "新提示 {{#start_1.q#}}"}}],
        catalog=_catalog(),
        current_meta={"name": "旧", "description": "", "icon": "🧩"},
        scope_node_id="llm_1",
    )
    assert result.graph["name"] == "旧"
    llm = next(node for node in result.graph["nodes"] if node["id"] == "llm_1")
    assert llm["data"]["prompt"] == "新提示 {{#start_1.q#}}"
    assert result.ops[0]["op"] == "update_node"

    with pytest.raises(copilot.CopilotError) as exc:
        copilot._apply_ops(
            current_graph=current,
            ops=[{"op": "update_node", "node_id": "end_1", "data_patch": {"outputs": []}}],
            catalog=_catalog(),
            current_meta={"name": "旧", "description": "", "icon": "🧩"},
            scope_node_id="llm_1",
        )
    assert "不能修改其他节点" in str(exc.value)

