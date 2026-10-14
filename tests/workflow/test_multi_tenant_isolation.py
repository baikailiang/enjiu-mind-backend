"""阶段3：多租户隔离集成测试。

**租户 = 主系统组织（`Tenant.id`）**：工作流模块不再自建租户，用户归属由
`users.tenant_id` 决定、组织内角色由 `tenant_members` 决定（见 `workflows.get_tenant_context`）。

夹具（见 conftest）：alice = 组织1 / owner（平台超管，但不跨组织）；
carol = 组织1 / member；bob = 组织2 / admin（有管理权，用于验证跨组织仍 404）。

注意：所有用例共享同一个 api_env（同一个 SQLite 库），通过 login_as 切换用户。
"""

from tests.workflow.conftest import LINEAR_GRAPH, login_as


def _publish_and_run(env, workflow_id: int) -> int:
    assert env.client.post(f"/workflows/{workflow_id}/publish", json={"note": ""}).status_code == 200
    resp = env.client.post(f"/workflows/{workflow_id}/run", json={"inputs": {"q": "隔离"}})
    assert resp.status_code == 200
    return resp.json()["id"]


def test_tenant_context_comes_from_org(api_env):
    """当前租户上下文 = 主系统组织：alice→组织1/owner，bob→组织2/admin。"""
    login_as(api_env, 1)
    me_a = api_env.client.get("/workflows/tenant/current").json()
    assert me_a["id"] == 1
    assert me_a["role"] == "owner"

    login_as(api_env, 2)
    me_b = api_env.client.get("/workflows/tenant/current").json()
    assert me_b["id"] == 2
    assert me_b["role"] == "admin"
    assert me_b["id"] != me_a["id"]


def test_cross_tenant_isolation(api_env):
    """alice 在组织1 建工作流；bob（组织2，有管理权）访问一律 404（不暴露存在性）。"""
    login_as(api_env, 1)
    wf = api_env.client.post("/workflows", json={"name": "A的工作流", "graph_dsl": LINEAR_GRAPH}).json()
    run_id = _publish_and_run(api_env, wf["id"])

    login_as(api_env, 2)
    assert api_env.client.get("/workflows").json()["total"] == 0
    assert api_env.client.get(f"/workflows/{wf['id']}").status_code == 404
    assert api_env.client.get(f"/workflows/{wf['id']}/runs/{run_id}").status_code == 404
    assert api_env.client.get(f"/workflows/{wf['id']}/runs").status_code == 404
    assert api_env.client.get(f"/workflows/{wf['id']}/versions").status_code == 404
    assert api_env.client.get(f"/workflows/{wf['id']}/export").status_code == 404
    assert api_env.client.get(f"/workflows/{wf['id']}/nodes/start_1/upstream-vars").status_code == 404

    # 越权写操作同样 404（bob 在自己的组织里是 admin，管理权不是拒绝理由）
    assert api_env.client.patch(f"/workflows/{wf['id']}", json={"name": "篡改"}).status_code == 404
    assert api_env.client.delete(f"/workflows/{wf['id']}").status_code == 404
    assert api_env.client.post(f"/workflows/{wf['id']}/publish", json={"note": ""}).status_code == 404

    # 越权 SSE 启动也被拒
    resp = api_env.client.post(f"/workflows/{wf['id']}/run/stream", json={"inputs": {"q": "x"}, "source": "draft"})
    assert resp.status_code == 404


def test_x_tenant_id_hint_is_ignored(api_env):
    """`X-Tenant-Id` 只是提示值：伪造它不越权，权威值以 `users.tenant_id` 为准。

    （改动前这里是 403 —— 工作流模块查自己的成员表；归一后由主系统解析，
    提示头在用户已落库租户时被完全忽略。）
    """
    login_as(api_env, 2)  # bob 属于组织2
    api_env.client.headers["X-Tenant-Id"] = "1"  # 冒充组织1
    try:
        me = api_env.client.get("/workflows/tenant/current").json()
        assert me["id"] == 2, "伪造的 X-Tenant-Id 不应生效"
        assert api_env.client.get("/workflows").json()["total"] == 0
    finally:
        api_env.client.headers.pop("X-Tenant-Id", None)


def test_same_tenant_members_share_workflows(api_env):
    """同组织成员共享工作流：carol（组织1 / member）可见、可发布，但无管理权（删除 403）。"""
    login_as(api_env, 1)
    wf = api_env.client.post("/workflows", json={"name": "共享工作流", "graph_dsl": LINEAR_GRAPH}).json()

    login_as(api_env, 3)  # carol：组织1 的 member
    lst = api_env.client.get("/workflows").json()
    assert lst["total"] == 1 and lst["items"][0]["id"] == wf["id"]
    assert api_env.client.post(f"/workflows/{wf['id']}/publish", json={"note": ""}).status_code == 200
    # member 无管理权：删除被拒
    assert api_env.client.delete(f"/workflows/{wf['id']}").status_code == 403


def test_run_records_scoped_by_tenant(api_env):
    """运行记录同样按组织隔离：同组织可见，跨组织 404。"""
    login_as(api_env, 1)
    wf = api_env.client.post("/workflows", json={"name": "运行隔离", "graph_dsl": LINEAR_GRAPH}).json()
    run_id = _publish_and_run(api_env, wf["id"])

    # 同组织成员可见
    login_as(api_env, 3)
    detail = api_env.client.get(f"/workflows/{wf['id']}/runs/{run_id}")
    assert detail.status_code == 200
    assert detail.json()["outputs"] == {"result": "处理：隔离"}

    # 跨组织看不到
    login_as(api_env, 2)
    assert api_env.client.get(f"/workflows/{wf['id']}/runs/{run_id}").status_code == 404
