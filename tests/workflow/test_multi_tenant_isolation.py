"""阶段3：多租户隔离集成测试（模拟租户 A / 租户 B 互访，断言 403/404）。

注意：所有用例共享同一个 api_env（同一个 SQLite 库），通过 login_as 切换用户。
"""
import json

from tests.workflow.conftest import LINEAR_GRAPH, login_as


def _publish_and_run(env, workflow_id: int) -> int:
    assert env.client.post(f"/workflows/{workflow_id}/publish", json={"note": ""}).status_code == 200
    resp = env.client.post(f"/workflows/{workflow_id}/run", json={"inputs": {"q": "隔离"}})
    assert resp.status_code == 200
    return resp.json()["id"]


def test_tenant_auto_provision_and_isolation(api_env):
    # alice 自动开通租户 A 并创建工作流
    login_as(api_env, 1)
    me_a = api_env.client.get("/workflows/tenant/current").json()
    assert me_a["role"] == "owner"
    wf = api_env.client.post("/workflows", json={"name": "A的私有工作流", "graph_dsl": LINEAR_GRAPH}).json()
    run_id = _publish_and_run(api_env, wf["id"])

    # bob 自动开通租户 B：列表为空，访问 A 的资源一律 404
    login_as(api_env, 2)
    me_b = api_env.client.get("/workflows/tenant/current").json()
    assert me_b["id"] != me_a["id"]
    assert api_env.client.get("/workflows").json()["total"] == 0
    assert api_env.client.get(f"/workflows/{wf['id']}").status_code == 404
    assert api_env.client.get(f"/workflows/{wf['id']}/runs/{run_id}").status_code == 404
    assert api_env.client.get(f"/workflows/{wf['id']}/runs").status_code == 404
    assert api_env.client.get(f"/workflows/{wf['id']}/versions").status_code == 404
    assert api_env.client.get(f"/workflows/{wf['id']}/export").status_code == 404
    assert api_env.client.get(f"/workflows/{wf['id']}/nodes/start_1/upstream-vars").status_code == 404

    # 越权写操作同样 404（不暴露存在性）
    assert api_env.client.patch(f"/workflows/{wf['id']}", json={"name": "篡改"}).status_code == 404
    assert api_env.client.delete(f"/workflows/{wf['id']}").status_code == 404
    assert api_env.client.post(f"/workflows/{wf['id']}/publish", json={"note": ""}).status_code == 404

    # 越权 SSE 启动也被拒
    resp = api_env.client.post(f"/workflows/{wf['id']}/run/stream", json={"inputs": {"q": "x"}, "source": "draft"})
    assert resp.status_code == 404


def test_x_tenant_id_spoofing_blocked(api_env):
    login_as(api_env, 1)
    me_a = api_env.client.get("/workflows/tenant/current").json()

    # bob 冒充 X-Tenant-Id 访问 A 的租户 → 403
    login_as(api_env, 2)
    api_env.client.headers["X-Tenant-Id"] = str(me_a["id"])
    try:
        resp = api_env.client.get("/workflows")
        assert resp.status_code == 403, resp.text
        resp2 = api_env.client.get("/workflows/tenant/current")
        assert resp2.status_code == 403
    finally:
        api_env.client.headers.pop("X-Tenant-Id", None)


def test_member_sharing_via_switch(api_env):
    login_as(api_env, 1)
    wf = api_env.client.post("/workflows", json={"name": "共享工作流", "graph_dsl": LINEAR_GRAPH}).json()
    me_a = api_env.client.get("/workflows/tenant/current").json()

    # bob 不是成员时切换 → 403
    login_as(api_env, 2)
    api_env.client.headers["X-Tenant-Id"] = str(me_a["id"])
    try:
        assert api_env.client.get("/workflows").status_code == 403
    finally:
        api_env.client.headers.pop("X-Tenant-Id", None)

    # alice 把 bob 加进租户 A
    login_as(api_env, 1)
    resp = api_env.client.post("/workflows/tenant/members", json={"username": "bob", "role": "member"})
    assert resp.status_code == 200, resp.text

    # bob 切换到租户 A 后可见；成员可发布/查看，但管理受限
    login_as(api_env, 2)
    api_env.client.headers["X-Tenant-Id"] = str(me_a["id"])
    try:
        lst = api_env.client.get("/workflows").json()
        assert lst["total"] == 1 and lst["items"][0]["id"] == wf["id"]
        assert api_env.client.post(f"/workflows/{wf['id']}/publish", json={"note": ""}).status_code == 200
        assert api_env.client.get("/workflows/tenant/members").status_code == 200
        add = api_env.client.post("/workflows/tenant/members", json={"username": "alice", "role": "member"})
        assert add.status_code == 403
        # 成员不能删除工作流
        assert api_env.client.delete(f"/workflows/{wf['id']}").status_code == 403
    finally:
        api_env.client.headers.pop("X-Tenant-Id", None)


def test_owner_cannot_be_removed_and_unknown_user(api_env):
    login_as(api_env, 1)
    members = api_env.client.get("/workflows/tenant/members").json()
    owner_member_id = members[0]["id"]
    # 移除 owner → 400
    assert api_env.client.delete(f"/workflows/tenant/members/{owner_member_id}").status_code == 400
    # 添加不存在的用户 → 404
    resp = api_env.client.post("/workflows/tenant/members", json={"username": "ghost", "role": "member"})
    assert resp.status_code == 404


def test_run_records_scoped_by_tenant(api_env):
    login_as(api_env, 1)
    wf = api_env.client.post("/workflows", json={"name": "运行隔离", "graph_dsl": LINEAR_GRAPH}).json()
    run_id = _publish_and_run(api_env, wf["id"])
    me_a = api_env.client.get("/workflows/tenant/current").json()

    # 先让 bob 开通自己的默认租户 B，再邀请进租户 A
    login_as(api_env, 2)
    api_env.client.get("/workflows/tenant/current")
    login_as(api_env, 1)
    api_env.client.post("/workflows/tenant/members", json={"username": "bob", "role": "member"})

    # bob 作为成员在租户 A 内可见运行记录
    login_as(api_env, 2)
    api_env.client.headers["X-Tenant-Id"] = str(me_a["id"])
    try:
        detail = api_env.client.get(f"/workflows/{wf['id']}/runs/{run_id}")
        assert detail.status_code == 200
        assert detail.json()["outputs"] == {"result": "处理：隔离"}
    finally:
        api_env.client.headers.pop("X-Tenant-Id", None)

    # bob 回到自己租户后看不到
    assert api_env.client.get(f"/workflows/{wf['id']}/runs/{run_id}").status_code == 404
