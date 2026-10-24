"""
MCP 服务器管理接口。

定位：MCP 是**工具来源**，本文件只管「服务器配置的增删改查 + 测试连接 + 同步工具」。
工具本身落在注册表（tools 表）。**当前阶段注册表只做登记与展示，工作流 / Agent 运行时
尚未消费它**（接入属后续阶段）；本文件同样不碰工作流。

权限分两档：
- **读**（列出服务器、工具清单）→ 所有**登录用户**都能看：他们需要知道"有哪些工具可用"；
- **写**（增删改、测试连接、同步工具）→ **组织管理员**（超管或本组织 owner/admin）。

只读响应里请求头一律**掩码**（见 mcp_client.mask_headers），普通用户看不到令牌明文。
"""
from typing import Annotated, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.api.deps import OrgAdminDep, PermissionDep, get_db
from app.models.mcp import (
    MCP_STATUS_CONNECTED,
    MCP_STATUS_ERROR,
    MCP_STATUS_UNKNOWN,
    McpServer,
    RegisteredTool,
)
from app.services import mcp_client
from app.schemas.mcp import (
    McpRefreshResult,
    McpServerCreate,
    McpServerListResponse,
    McpServerOut,
    McpServerUpdate,
    McpTestResult,
    McpToolListResponse,
    McpToolOut,
)

router = APIRouter(prefix="/mcp", tags=["MCP"])


# ── 工具函数 ────────────────────────────────────────────────────────────────


def _http_for_error(exc: mcp_client.McpClientError) -> HTTPException:
    """把 McpClientError 映射成合适的 HTTP 状态与可读文案。"""
    code = exc.code
    if code == "MCP_SDK_MISSING":
        return HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="服务端未安装 MCP SDK，无法连接外部服务器（请联系运维安装 mcp 包）。",
        )
    if code in ("MCP_CONFIG_INVALID", "MCP_URL_BLOCKED"):
        return HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    # 连接失败 / 超时 / 远端报错 → 502（上游问题，不是请求方错）
    return HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc))


def _get_server(db: Session, server_id: int, tenant_id: Optional[int]) -> McpServer:
    """按租户取服务器，取不到 404（不泄露"它属于别的租户"）。"""
    server = db.scalar(
        select(McpServer).where(McpServer.id == server_id, McpServer.tenant_id == tenant_id)
    )
    if server is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="MCP 服务器不存在")
    return server


def _assert_enabled(server: McpServer, action: str) -> None:
    """停用的服务器不参与任何一次真实连接：否则开关只是个装饰。"""
    if not server.is_enabled:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"该 MCP 服务器已停用，请先启用后再{action}",
        )


def _assert_name_free(db: Session, name: str, tenant_id: Optional[int], *, exclude_id: Optional[int] = None) -> None:
    stmt = select(McpServer.id).where(McpServer.tenant_id == tenant_id, McpServer.name == name)
    if exclude_id is not None:
        stmt = stmt.where(McpServer.id != exclude_id)
    if db.scalar(stmt) is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"已存在同名 MCP 服务器「{name}」",
        )


def _tool_tenant_scope(tenant_id: Optional[int]):
    """工具行的租户可见性条件 —— 必须与执行器 `_execute_mcp` 完全同口径。

    执行器对工具行的判定是「`tenant_id` 非空且不等于当前租户 → 拒绝」，也就是把
    NULL 当作历史遗留放行。读取侧只要和它不一致，就会出现两种错位：

    - **只按服务器过滤**（修复前的状态）：别的租户手工写进来的工具行会被本租户
      看到、选中，运行时再被拒 —— 用户拿到的报错是「工具不存在、已失效或不属于
      当前服务器」，排查方向被引到"没同步/服务器挂了"上；
    - **只按严格相等过滤**：`tenant_id` 为 NULL 的历史行会变成"能跑但看不见"，
      节点面板反而误报「原工具已失效，请重新选择」。

    因此这里刻意保留 NULL 放行：读得到的，就是执行器认的。
    """
    if tenant_id is None:
        return RegisteredTool.tenant_id.is_(None)
    return or_(RegisteredTool.tenant_id == tenant_id, RegisteredTool.tenant_id.is_(None))


def _count_tools(db: Session, server: McpServer) -> int:
    """服务器卡片上的「已同步工具」数量 —— 与工具清单同一套过滤，数字才对得上。"""
    return int(
        db.scalar(
            select(func.count()).select_from(RegisteredTool).where(
                RegisteredTool.mcp_server_id == server.id,
                RegisteredTool.is_active.is_(True),
                _tool_tenant_scope(server.tenant_id),
            )
        )
        or 0
    )


def _parse_headers(raw: Optional[str]) -> dict:
    import json

    try:
        value = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    if not isinstance(value, dict):
        return {}
    return {str(k): str(v) for k, v in value.items()}


def _merge_headers(existing: Optional[str], incoming: Optional[dict]) -> dict:
    """合并请求头：入参里等于**掩码**的值表示"没改"，保留库里旧值（避免把令牌写成掩码）。"""
    old = _parse_headers(existing)
    if incoming is None:
        return old
    merged: dict = {}
    for key, value in incoming.items():
        if value == mcp_client.HEADER_MASK and key in old:
            merged[key] = old[key]
        else:
            merged[key] = value
    return merged


def _to_out(db: Session, server: McpServer) -> McpServerOut:
    return McpServerOut(
        id=server.id,
        name=server.name,
        transport=server.transport,
        url=server.url,
        command=server.command or None,
        args=mcp_client.server_args(server),
        headers=mcp_client.mask_headers(mcp_client.server_headers(server)),
        auth_type=server.auth_type,
        is_enabled=server.is_enabled,
        status=server.status,
        last_error=server.last_error,
        last_sync_at=server.last_sync_at,
        tool_count=_count_tools(db, server),
        created_at=server.created_at,
        updated_at=server.updated_at,
    )


def _apply_config(server: McpServer, data: McpServerCreate | McpServerUpdate, *, creating: bool) -> None:
    """把入参写进模型（创建与编辑共用）。headers 的合并规则见 _merge_headers。"""
    import json

    if data.name is not None:
        server.name = data.name.strip()
    if data.transport is not None:
        server.transport = data.transport
    if data.url is not None:
        server.url = data.url.strip() or None
    if data.command is not None:
        server.command = data.command.strip() or None
    if data.args is not None:
        server.args = json.dumps(data.args, ensure_ascii=False) if data.args else None
    if data.auth_type is not None:
        server.auth_type = data.auth_type
    # headers：先合并（保住被掩码的旧值），再叠加 token（token 优先覆盖鉴权头）
    merged = _merge_headers(server.headers, data.headers)
    merged = mcp_client.apply_auth(merged, server.auth_type, getattr(data, "token", None), getattr(data, "header_name", None))
    server.headers = json.dumps(merged, ensure_ascii=False)
    if data.is_enabled is not None:
        server.is_enabled = data.is_enabled


def _validate_transport_config(server: McpServer, *, is_superuser: bool) -> None:
    if server.transport == "stdio":
        if not is_superuser:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="stdio 传输只会执行本机命令，仅平台超管可配置。",
            )
        if not (server.command or "").strip():
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="stdio 传输必须填写命令")
    else:
        url = (server.url or "").strip()
        if not url.startswith(("http://", "https://")):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="请填写完整的 http(s) 地址",
            )
        try:
            mcp_client.guard_url_sync(url)
        except mcp_client.McpClientError as exc:
            raise _http_for_error(exc) from exc


# ── 端点 ────────────────────────────────────────────────────────────────────


@router.get("/servers", response_model=McpServerListResponse, summary="MCP 服务器列表")
def list_servers(
    db: Annotated[Session, Depends(get_db)],
    ctx: PermissionDep,
) -> McpServerListResponse:
    servers = list(
        db.scalars(
            select(McpServer)
            .where(McpServer.tenant_id == ctx.tenant_id)
            .order_by(McpServer.id.desc())
        )
    )
    return McpServerListResponse(
        items=[_to_out(db, s) for s in servers], total=len(servers)
    )


@router.post(
    "/servers",
    response_model=McpServerOut,
    status_code=status.HTTP_201_CREATED,
    summary="新增 MCP 服务器",
)
def create_server(
    payload: McpServerCreate,
    db: Annotated[Session, Depends(get_db)],
    ctx: OrgAdminDep,
) -> McpServerOut:
    _assert_name_free(db, payload.name.strip(), ctx.tenant_id)
    server = McpServer(tenant_id=ctx.tenant_id, owner_id=ctx.user_id, status=MCP_STATUS_UNKNOWN)
    _apply_config(server, payload, creating=True)
    _validate_transport_config(server, is_superuser=ctx.is_superuser)
    db.add(server)
    db.commit()
    db.refresh(server)
    return _to_out(db, server)


@router.put("/servers/{server_id}", response_model=McpServerOut, summary="编辑 MCP 服务器")
def update_server(
    server_id: int,
    payload: McpServerUpdate,
    db: Annotated[Session, Depends(get_db)],
    ctx: OrgAdminDep,
) -> McpServerOut:
    server = _get_server(db, server_id, ctx.tenant_id)
    if payload.name is not None:
        _assert_name_free(db, payload.name.strip(), ctx.tenant_id, exclude_id=server.id)
    _apply_config(server, payload, creating=False)
    _validate_transport_config(server, is_superuser=ctx.is_superuser)
    db.commit()
    db.refresh(server)
    return _to_out(db, server)


@router.delete(
    "/servers/{server_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="删除 MCP 服务器",
)
def delete_server(
    server_id: int,
    db: Annotated[Session, Depends(get_db)],
    ctx: OrgAdminDep,
) -> None:
    server = _get_server(db, server_id, ctx.tenant_id)
    # 级联把该服务器的工具置为失效，而**不物理删除** —— 保护工作流的历史引用，
    # 重新添加同名服务器并同步即可复活（与设计文档「删除服务器」一致）。
    for row in db.scalars(select(RegisteredTool).where(RegisteredTool.mcp_server_id == server.id)):
        row.is_active = False
    db.delete(server)
    db.commit()


@router.post("/servers/{server_id}/test", response_model=McpTestResult, summary="测试 MCP 连接")
def test_server(
    server_id: int,
    db: Annotated[Session, Depends(get_db)],
    ctx: OrgAdminDep,
) -> McpTestResult:
    server = _get_server(db, server_id, ctx.tenant_id)
    _assert_enabled(server, "测试连接")
    try:
        server_info, tools = mcp_client.test_server_sync(server)
    except mcp_client.McpClientError as exc:
        server.status = MCP_STATUS_ERROR
        server.last_error = str(exc)
        db.commit()
        raise _http_for_error(exc) from exc
    server.status = MCP_STATUS_CONNECTED
    server.last_error = None
    db.commit()
    return McpTestResult(
        ok=True,
        message=f"连接成功，发现 {len(tools)} 个工具",
        server_info=server_info,
        tool_count=len(tools),
        tool_names=[t.name for t in tools],
    )


@router.post("/servers/{server_id}/refresh", response_model=McpRefreshResult, summary="同步工具清单")
def refresh_server(
    server_id: int,
    db: Annotated[Session, Depends(get_db)],
    ctx: OrgAdminDep,
) -> McpRefreshResult:
    server = _get_server(db, server_id, ctx.tenant_id)
    _assert_enabled(server, "同步工具")
    try:
        stats = mcp_client.refresh_tools_sync(db, server)
    except mcp_client.McpClientError as exc:
        raise _http_for_error(exc) from exc
    return McpRefreshResult(
        added=stats.added,
        updated=stats.updated,
        deactivated=stats.deactivated,
        total=stats.total,
        message=f"同步完成：新增 {stats.added}、更新 {stats.updated}、失效 {stats.deactivated}",
    )


@router.get(
    "/servers/{server_id}/tools",
    response_model=McpToolListResponse,
    summary="已同步工具清单",
)
def list_server_tools(
    server_id: int,
    db: Annotated[Session, Depends(get_db)],
    ctx: PermissionDep,
    include_inactive: bool = Query(default=True, description="是否包含已失效工具"),
) -> McpToolListResponse:
    import json

    server = _get_server(db, server_id, ctx.tenant_id)
    # 服务器已按租户取到，但工具行还要再过一次租户：`mcp_server_id` 只说明"挂在哪台
    # 服务器下"，不说明"属于谁"。漏掉这一条，跨租户的工具行就会出现在本租户的
    # 下拉里（看得见、选得到、跑不通），见 _tool_tenant_scope 的说明。
    stmt = select(RegisteredTool).where(
        RegisteredTool.mcp_server_id == server.id,
        _tool_tenant_scope(ctx.tenant_id),
    )
    if not include_inactive:
        stmt = stmt.where(RegisteredTool.is_active.is_(True))
    rows = list(db.scalars(stmt.order_by(RegisteredTool.name)))
    items = []
    for row in rows:
        try:
            schema = json.loads(row.input_schema or "{}")
        except (TypeError, ValueError):
            schema = {}
        if not isinstance(schema, dict):
            schema = {}
        items.append(
            McpToolOut(
                id=row.id,
                server_id=row.mcp_server_id,
                name=row.name,
                original_name=row.original_name,
                description=row.description or "",
                input_schema=schema,
                is_active=row.is_active,
                synced_at=row.synced_at,
            )
        )
    return McpToolListResponse(items=items, total=len(items))
