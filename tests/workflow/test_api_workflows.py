"""阶段3：工作流 API 集成测试（SQLite 内存库 + 依赖覆写）。"""
import json

import pytest
import yaml

from tests.workflow.conftest import LINEAR_GRAPH, login_as


def create_workflow(client, name="测试工作流", graph=None) -> dict:
    resp = client.post("/workflows", json={
        "name": name, "description": "集成测试", "graph_dsl": graph or LINEAR_GRAPH,
    })
    assert resp.status_code == 200, resp.text
    return resp.json()


def publish(client, workflow_id: int) -> int:
    resp = client.post(f"/workflows/{workflow_id}/publish", json={"note": "测试发布"})
    assert resp.status_code == 200, resp.text
    return resp.json()["version"]


# ---------- CRUD ----------
def test_create_and_get_workflow(alice_env):
    wf = create_workflow(alice_env.client)
    assert wf["name"] == "测试工作流"
    assert wf["graph_dsl"]["nodes"][0]["id"] == "start_1"
    assert wf["version"] == 0 and wf["is_published"] is False

    detail = alice_env.client.get(f"/workflows/{wf['id']}").json()
    assert detail["id"] == wf["id"]

    lst = alice_env.client.get("/workflows").json()
    assert lst["total"] == 1 and lst["items"][0]["id"] == wf["id"]


def test_update_draft_and_invalid_graph(alice_env):
    wf = create_workflow(alice_env.client)
    # 合法更新
    resp = alice_env.client.patch(f"/workflows/{wf['id']}", json={"name": "改名", "icon": "🚀"})
    assert resp.status_code == 200
    assert resp.json()["name"] == "改名"
    # 非法图（环）→ 400
    cyclic = {
        "version": "1.0",
        "nodes": LINEAR_GRAPH["nodes"],
        "edges": LINEAR_GRAPH["edges"] + [{"id": "e3", "source": "code_1", "target": "code_1"}],
        "features": {},
    }
    resp = alice_env.client.patch(f"/workflows/{wf['id']}", json={"graph_dsl": cyclic})
    assert resp.status_code == 400
    assert "循环" in resp.json()["detail"]


# ---------- 并发保护：草稿修订号（expected_revision） ----------
def test_save_rejects_stale_revision(alice_env):
    """整份 PATCH 的护栏：拿着旧快照保存会被 409 拦下，不让它把新改动整份覆盖。

    真实场景：另一个标签页 / 很久没刷新的页面内存里是旧内容，它一保存就把别人的
    改动写回去 —— 而且没有这个校验时是**静默**的，用户只会发现「我刚加的东西没了」。
    """
    wf = create_workflow(alice_env.client)
    rev = alice_env.client.get(f"/workflows/{wf['id']}").json()["revision"]
    assert rev == 0  # 新建即 0

    # ① 版本对得上 → 保存成功，并且服务端 +1
    resp = alice_env.client.patch(
        f"/workflows/{wf['id']}", json={"name": "第一次", "expected_revision": rev})
    assert resp.status_code == 200, resp.text
    assert resp.json()["revision"] == rev + 1

    # ② 另一个页面还拿着旧版本号 → 409，且**内容没被改**
    stale = alice_env.client.patch(
        f"/workflows/{wf['id']}", json={"name": "旧页面覆盖", "expected_revision": rev})
    assert stale.status_code == 409
    assert "别处" in stale.json()["detail"]
    assert alice_env.client.get(f"/workflows/{wf['id']}").json()["name"] == "第一次"

    # ③ 不传 expected_revision（老客户端 / 内部调用）→ 行为与改动前一致
    ok = alice_env.client.patch(f"/workflows/{wf['id']}", json={"name": "不校验"})
    assert ok.status_code == 200
    assert ok.json()["revision"] == rev + 2


def test_rollback_bumps_revision(alice_env):
    """回滚也换了草稿内容 → 同样 +1，否则拿着旧快照的页面一保存就把回滚结果盖回去。"""
    wf = create_workflow(alice_env.client)
    publish(alice_env.client, wf["id"])
    before = alice_env.client.get(f"/workflows/{wf['id']}").json()["revision"]

    resp = alice_env.client.post(f"/workflows/{wf['id']}/versions/1/rollback")
    assert resp.status_code == 200, resp.text
    assert resp.json()["revision"] == before + 1


def test_delete_workflow(alice_env):
    wf = create_workflow(alice_env.client)
    assert alice_env.client.delete(f"/workflows/{wf['id']}").status_code == 200
    assert alice_env.client.get(f"/workflows/{wf['id']}").status_code == 404


# ---------- 版本 / 发布 / 回滚 ----------
def test_publish_versions_and_rollback(alice_env):
    wf = create_workflow(alice_env.client)
    v1 = publish(alice_env.client, wf["id"])
    assert v1 == 1

    # 修改草稿再发布
    graph2 = json.loads(json.dumps(LINEAR_GRAPH))
    graph2["nodes"][1]["title"] = "处理V2"
    resp = alice_env.client.patch(f"/workflows/{wf['id']}", json={"graph_dsl": graph2})
    assert resp.json()["is_published"] is False  # 草稿分叉
    v2 = publish(alice_env.client, wf["id"])
    assert v2 == 2

    versions = alice_env.client.get(f"/workflows/{wf['id']}/versions").json()
    assert [v["version"] for v in versions] == [2, 1]

    # 回滚到 v1
    resp = alice_env.client.post(f"/workflows/{wf['id']}/versions/1/rollback")
    assert resp.status_code == 200
    detail = resp.json()
    assert detail["is_published"] is False
    assert detail["graph_dsl"]["nodes"][1]["title"] == "处理"

    # 空草稿发布 → 400
    wf2 = create_workflow(alice_env.client, name="空图", graph={"version": "1.0", "nodes": LINEAR_GRAPH["nodes"], "edges": LINEAR_GRAPH["edges"], "features": {}})
    publish(alice_env.client, wf2["id"])


def test_publish_requires_manage_role(api_env):
    login_as(api_env, 3)  # carol：组织 1 的普通成员
    wf = create_workflow(api_env.client)
    resp = api_env.client.post(f"/workflows/{wf['id']}/publish", json={"note": "member"})
    assert resp.status_code == 403
    assert "管理员" in resp.json()["detail"]


def test_publish_rejects_stale_version_and_revision(alice_env):
    wf = create_workflow(alice_env.client)
    assert publish(alice_env.client, wf["id"]) == 1

    stale_version = alice_env.client.post(
        f"/workflows/{wf['id']}/publish",
        json={"note": "", "expected_version": 0},
    )
    assert stale_version.status_code == 409
    assert "新版本" in stale_version.json()["detail"]

    stale_revision = alice_env.client.post(
        f"/workflows/{wf['id']}/publish",
        json={"note": "", "expected_revision": 999},
    )
    assert stale_revision.status_code == 409
    assert "草稿" in stale_revision.json()["detail"]


def test_published_run_records_version_id(alice_env):
    wf = create_workflow(alice_env.client)
    publish(alice_env.client, wf["id"])
    version_id = alice_env.client.get(f"/workflows/{wf['id']}/versions").json()[0]["id"]

    run = alice_env.client.post(
        f"/workflows/{wf['id']}/run",
        json={"inputs": {"q": "hi"}, "source": "published"},
    )
    assert run.status_code == 200, run.text
    assert run.json()["workflow_version_id"] == version_id

    draft_run = alice_env.client.post(
        f"/workflows/{wf['id']}/run",
        json={"inputs": {"q": "hi"}, "source": "draft"},
    )
    assert draft_run.status_code == 200, draft_run.text
    assert draft_run.json()["workflow_version_id"] is None


def test_version_detail_and_export_redact_secrets(alice_env):
    graph = json.loads(json.dumps(LINEAR_GRAPH))
    graph["nodes"][1]["data"]["api_key"] = "sk-should-not-leak"
    graph["nodes"][1]["data"]["headers"] = {
        "Authorization": "Bearer secret-token",
        "X-Trace": "ok",
    }
    wf = create_workflow(alice_env.client, graph=graph)
    publish(alice_env.client, wf["id"])

    detail = alice_env.client.get(f"/workflows/{wf['id']}/versions/1")
    assert detail.status_code == 200, detail.text
    dumped = json.dumps(detail.json(), ensure_ascii=False)
    assert "sk-should-not-leak" not in dumped
    assert "secret-token" not in dumped
    assert "***" in dumped

    exported = alice_env.client.get(f"/workflows/{wf['id']}/export", params={"format": "json"})
    assert exported.status_code == 200, exported.text
    assert "sk-should-not-leak" not in exported.text
    assert "secret-token" not in exported.text

    # 数据库原始版本仍保留，回滚不能因为展示脱敏而丢配置。
    rolled_back = alice_env.client.post(f"/workflows/{wf['id']}/versions/1/rollback")
    assert rolled_back.status_code == 200
    assert rolled_back.json()["graph_dsl"]["nodes"][1]["data"]["api_key"] == "sk-should-not-leak"


def test_cannot_run_unpublished(alice_env):
    wf = create_workflow(alice_env.client)
    resp = alice_env.client.post(f"/workflows/{wf['id']}/run", json={"inputs": {"q": "hi"}})
    assert resp.status_code == 400
    assert "尚未发布" in resp.json()["detail"]


# ---------- 阻塞运行 ----------
def test_blocking_run_published(alice_env):
    wf = create_workflow(alice_env.client)
    publish(alice_env.client, wf["id"])
    resp = alice_env.client.post(f"/workflows/{wf['id']}/run", json={"inputs": {"q": "你好"}})
    assert resp.status_code == 200, resp.text
    run = resp.json()
    assert run["status"] == "succeeded"
    assert run["outputs"] == {"result": "处理：你好"}
    assert run["total_tokens"] == 0
    assert run["elapsed_time"] > 0
    assert len(run["node_executions"]) == 3
    by_node = {n["node_id"]: n for n in run["node_executions"]}
    assert by_node["code_1"]["status"] == "succeeded"
    assert by_node["code_1"]["outputs"] == {"v": "处理：你好"}

    # 运行记录可查
    runs = alice_env.client.get(f"/workflows/{wf['id']}/runs").json()
    assert runs["total"] == 1
    detail = alice_env.client.get(f"/workflows/{wf['id']}/runs/{run['id']}").json()
    assert detail["outputs"] == {"result": "处理：你好"}


def test_blocking_run_draft_source(alice_env):
    wf = create_workflow(alice_env.client)
    resp = alice_env.client.post(f"/workflows/{wf['id']}/run", json={"inputs": {"q": "草稿"}, "source": "draft"})
    assert resp.status_code == 200
    assert resp.json()["outputs"] == {"result": "处理：草稿"}


def test_run_missing_required_input(alice_env):
    wf = create_workflow(alice_env.client)
    publish(alice_env.client, wf["id"])
    resp = alice_env.client.post(f"/workflows/{wf['id']}/run", json={"inputs": {}})
    assert resp.status_code == 200
    run = resp.json()
    assert run["status"] == "failed"
    assert "必填" in run["error_message"]


# ---------- SSE 流式运行 ----------
def _collect_sse(client, method: str, url: str, **kwargs) -> list[tuple[str, dict]]:
    events = []
    with client.stream(method, url, **kwargs) as resp:
        assert resp.status_code == 200, resp.read()
        event_name = None
        for line in resp.iter_lines():
            if line.startswith("event:"):
                event_name = line.split(":", 1)[1].strip()
            elif line.startswith("data:") and event_name:
                events.append((event_name, json.loads(line.split(":", 1)[1].strip())))
                event_name = None
    return events


def test_sse_stream_post(alice_env):
    wf = create_workflow(alice_env.client)
    events = _collect_sse(
        alice_env.client, "POST", f"/workflows/{wf['id']}/run/stream",
        json={"inputs": {"q": "流式"}, "source": "draft"},
    )
    names = [name for name, _ in events]
    assert names[0] == "workflow.started"
    assert names[-1] == "workflow.completed"
    assert names.count("node.started") == 3
    assert names.count("node.completed") == 3
    # 节点级载荷完整
    started = [d for n, d in events if n == "node.started"]
    assert {d["node_id"] for d in started} == {"start_1", "code_1", "end_1"}
    completed = {d["node_id"]: d for n, d in events if n == "node.completed"}
    assert completed["end_1"]["status"] == "succeeded"
    final = events[-1][1]
    assert final["outputs"] == {"result": "处理：流式"}

    # 运行记录已落库
    runs = alice_env.client.get(f"/workflows/{wf['id']}/runs").json()
    assert runs["total"] == 1
    assert runs["items"][0]["trigger"] == "debug"


def test_sse_stream_get_eventsource_style(alice_env):
    wf = create_workflow(alice_env.client)
    events = _collect_sse(
        alice_env.client, "GET", f"/workflows/{wf['id']}/run/stream",
        params={"inputs": json.dumps({"q": "GET"}, ensure_ascii=False), "source": "draft"},
    )
    assert events[-1][0] == "workflow.completed"
    assert events[-1][1]["outputs"] == {"result": "处理：GET"}


def test_sse_invalid_inputs(alice_env):
    wf = create_workflow(alice_env.client)
    resp = alice_env.client.get(f"/workflows/{wf['id']}/run/stream", params={"inputs": "not-json"})
    assert resp.status_code == 400


# ---------- 单节点试跑 ----------
def test_single_node_test(alice_env):
    resp = alice_env.client.post("/workflows/nodes/test", json={
        "node_type": "template",
        "data": {"template": "收到：{{ msg }}", "variables": [{"name": "msg", "value": "hi"}]},
        "inputs": {},
    })
    assert resp.status_code == 200
    result = resp.json()
    assert result["status"] == "succeeded"
    assert result["outputs"] == {"output": "收到：hi"}
    assert result["elapsed_time"] >= 0


def test_single_node_test_code(alice_env):
    resp = alice_env.client.post("/workflows/nodes/test", json={
        "node_type": "code",
        "data": {"language": "python3", "code": "def main(variables):\n    return {'n': 1 + 1}\n"},
        "inputs": {},
    })
    assert resp.json()["outputs"] == {"n": 2}


def test_single_node_test_llm_missing_key(alice_env):
    resp = alice_env.client.post("/workflows/nodes/test", json={
        "node_type": "llm",
        "data": {"provider": "nosuch", "model": "m", "prompt": "hi"},
        "inputs": {},
    })
    body = resp.json()
    assert body["status"] == "failed"
    assert "API Key" in body["error"]


def test_single_node_unknown_type(alice_env):
    resp = alice_env.client.post("/workflows/nodes/test", json={"node_type": "quantum", "data": {}})
    assert resp.status_code == 400


# ---------- DSL 导入导出 ----------
def test_export_import_roundtrip(alice_env):
    wf = create_workflow(alice_env.client)
    publish(alice_env.client, wf["id"])

    yml = alice_env.client.get(f"/workflows/{wf['id']}/export", params={"format": "yaml"}).text
    doc = yaml.safe_load(yml)
    assert doc["kind"] == "enjiu-workflow"
    assert doc["app"]["name"] == "测试工作流"
    assert len(doc["workflow"]["nodes"]) == 3

    js = json.loads(alice_env.client.get(f"/workflows/{wf['id']}/export", params={"format": "json"}).text)
    assert js["workflow"]["edges"][0]["source"] == "start_1"

    # YAML 导入 → 新工作流
    resp = alice_env.client.post("/workflows/import", json={"dsl": yml, "name": "导入副本"})
    assert resp.status_code == 200, resp.text
    imported = resp.json()
    assert imported["id"] != wf["id"]
    assert imported["name"] == "导入副本"
    assert len(imported["graph_dsl"]["nodes"]) == 3

    # JSON 导入
    resp = alice_env.client.post("/workflows/import", json={"dsl": json.dumps(js)})
    assert resp.status_code == 200

    # 坏 DSL → 400
    resp = alice_env.client.post("/workflows/import", json={"dsl": "nodes: []"})
    assert resp.status_code == 400


# ---------- 上游变量 ----------
def test_upstream_vars(alice_env):
    graph = json.loads(json.dumps(LINEAR_GRAPH))
    graph["nodes"].insert(2, {
        "id": "template_1", "type": "template", "title": "模板", "position": {"x": 300, "y": 0},
        "data": {"template": "{{ v }}", "variables": []},
    })
    graph["edges"] = [
        {"id": "e1", "source": "start_1", "target": "code_1"},
        {"id": "e2", "source": "code_1", "target": "template_1"},
        {"id": "e3", "source": "template_1", "target": "end_1"},
    ]
    wf = create_workflow(alice_env.client, graph=graph)
    resp = alice_env.client.get(f"/workflows/{wf['id']}/nodes/end_1/upstream-vars")
    assert resp.status_code == 200
    sources = {s["node_id"] for s in resp.json()}
    assert sources == {"start_1", "code_1", "template_1"}
    code_vars = next(s for s in resp.json() if s["node_id"] == "code_1")["variables"]
    assert code_vars and code_vars[0]["name"] == "v"


def test_upstream_vars_unknown_node(alice_env):
    wf = create_workflow(alice_env.client)
    assert alice_env.client.get(f"/workflows/{wf['id']}/nodes/ghost/upstream-vars").status_code == 404


# ---------- 停止 ----------
def test_stop_finished_run_returns_404(alice_env):
    wf = create_workflow(alice_env.client)
    resp = alice_env.client.post(f"/workflows/{wf['id']}/run", json={"inputs": {"q": "x"}, "source": "draft"})
    run_id = resp.json()["id"]
    assert alice_env.client.post(f"/workflows/{wf['id']}/runs/{run_id}/stop").status_code == 404
