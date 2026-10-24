"""MCP 工具清单 / 工具计数的租户隔离回归。

缺陷背景：`GET /mcp/servers/{id}/tools` 原先只按 `mcp_server_id` 过滤 —— 服务器本身
是按租户取到的，但**工具行可以是别的租户写进来的**（历史夹具、手工脏数据）。表现是
本租户"看得见、选得到"，运行时被 `tool_call` 执行器的租户校验拒绝，而报错文案是
「工具不存在、已失效或不属于当前服务器」，把排查方向引到"没同步 / 服务器挂了"上。

这里把「读得到的」与「执行器认的」钉在同一套口径：
- 非空 `tenant_id` 必须等于当前租户；
- `tenant_id` 为 NULL 视为历史遗留、放行（与 `_execute_mcp` 的判定一致），
  否则会出现"能跑但看不见"的反向错位。
"""
from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.deps import get_db, get_permission_context
from app.api.v1.endpoints import mcp as mcp_router
from app.db.base_class import Base
from app.models.mcp import McpServer, RegisteredTool
from app.services.permission_service import PermissionContext


def _build_env(tenant_id: int = 1):
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Session = sessionmaker(bind=engine, autocommit=False, autoflush=False, expire_on_commit=False)
    import app.models.base as _models_base  # noqa: F401 - 建齐所有表

    Base.metadata.create_all(bind=engine)

    with Session() as db:
        db.add(McpServer(id=16, tenant_id=1, name="本租户服务器", transport="streamable_http",
                         url="https://mcp.example.com/mcp", headers="{}", is_enabled=True))
        db.add(McpServer(id=24, tenant_id=2, name="别家服务器", transport="streamable_http",
                         url="https://mcp.example.com/mcp", headers="{}", is_enabled=True))
        # ① 本租户的正常工具
        db.add(RegisteredTool(id=1, tenant_id=1, mcp_server_id=16, name="S__read_structure",
                              original_name="read_structure", is_active=True))
        # ② 本租户已失效的工具（include_inactive 控制可见性，不涉租户）
        db.add(RegisteredTool(id=2, tenant_id=1, mcp_server_id=16, name="S__old",
                              original_name="old", is_active=False))
        # ③ 跨租户脏数据：挂在 16 名下但属于租户 2 —— 本次修复的核心
        db.add(RegisteredTool(id=3, tenant_id=2, mcp_server_id=16, name="S__leak",
                              original_name="leak", is_active=True))
        # ④ 历史遗留行（tenant_id 为空）：执行器放行，读取侧也必须放行
        db.add(RegisteredTool(id=4, tenant_id=None, mcp_server_id=16, name="S__legacy",
                              original_name="legacy", is_active=True))
        # ⑤ 别家服务器自己的工具
        db.add(RegisteredTool(id=5, tenant_id=2, mcp_server_id=24, name="T2__x",
                              original_name="x", is_active=True))
        db.commit()

    def override_get_db():
        db = Session()
        try:
            yield db
        finally:
            db.close()

    app = FastAPI()
    app.include_router(mcp_router.router)
    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_permission_context] = lambda: PermissionContext(
        user_id=1, tenant_id=tenant_id, is_superuser=True, tenant_role="owner"
    )
    return TestClient(app)


@pytest.fixture
def client():
    return _build_env(tenant_id=1)


def _tool_ids(client: TestClient, server_id: int, **params) -> set[int]:
    resp = client.get(f"/mcp/servers/{server_id}/tools", params=params)
    assert resp.status_code == 200, resp.text
    return {item["id"] for item in resp.json()["items"]}


def test_tool_list_excludes_other_tenant_rows(client):
    """跨租户工具行不能出现在本租户的工具清单里。"""
    ids = _tool_ids(client, 16)
    assert ids == {1, 2, 4}, "本租户工具与历史遗留行应可见，租户 2 的 3 号行必须被挡掉"


def test_tool_list_include_inactive_still_scoped(client):
    """`include_inactive=false` 只影响失效过滤，不能把租户过滤"绕过去"。"""
    ids = _tool_ids(client, 16, include_inactive=False)
    assert ids == {1, 4}


def test_tool_count_matches_visible_rows(client):
    """卡片上的「已同步工具」数量必须和清单对得上（修复前会多算跨租户行）。"""
    resp = client.get("/mcp/servers")
    assert resp.status_code == 200, resp.text
    counts = {item["id"]: item["tool_count"] for item in resp.json()["items"]}
    # 16 号：1 与 4 生效且本租户可见；3 号属租户 2、2 号已失效 → 2 个
    assert counts[16] == 2
    # 服务器列表本身按租户收口：24 号（租户 2）根本不在本租户的列表里
    assert 24 not in counts


def test_tool_list_of_other_tenant_server_is_404():
    """服务器层面仍然按租户收口：别家的服务器直接 404，不泄露"它存在"。"""
    other = _build_env(tenant_id=2)
    resp = other.get("/mcp/servers/16/tools")
    assert resp.status_code == 404
