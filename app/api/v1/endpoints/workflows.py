"""
工作流多租户 API（/api/v1/workflows）。

路由声明顺序注意：静态段（tenant/nodes/import）必须声明在 /{workflow_id} 之前。
"""
import asyncio
import json
from typing import Annotated, Any, Literal, Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response, status
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session

from app.api.deps import get_current_active_user, get_db
from app.core.workflow_engine import WorkflowDSLError, parse_graph, upstream_variables
from app.core.workflow_engine import runner as wf_runner
from app.models.user import User
from app.schemas.common import Page
from app.schemas.workflow import (
    DSLImportRequest,
    NodeExecutionLogOut,
    NodeExecutionOut,
    NodeTestRequest,
    NodeTestResult,
    PublishRequest,
    RunCreate,
    RunDetail,
    RunSummary,
    TenantInfo,
    TenantMemberAdd,
    TenantMemberOut,
    VariableSource,
    WorkflowCreate,
    WorkflowDetail,
    WorkflowSummary,
    WorkflowUpdate,
    WorkflowVersionOut,
)
from app.services import workflow_service as svc
from app.services.workflow_service import TenantContext

router = APIRouter(prefix="/workflows", tags=["工作流"])

DbDep = Annotated[Session, Depends(get_db)]
UserDep = Annotated[User, Depends(get_current_active_user)]


async def get_tenant_context(
    db: DbDep,
    user: UserDep,
    x_tenant_id: Annotated[Optional[str], Header(alias="X-Tenant-Id")] = None,
) -> TenantContext:
    """解析当前租户上下文：默认取首个绑定租户，可用 X-Tenant-Id 切换（需为成员）。"""
    if x_tenant_id:
        try:
            tid = int(x_tenant_id)
        except ValueError:
            raise HTTPException(status_code=400, detail="X-Tenant-Id 必须是整数")
        return await asyncio.to_thread(svc.switch_tenant, db, user, tid)
    return svc.get_or_create_tenant(db, user)


TenantDep = Annotated[TenantContext, Depends(get_tenant_context)]


def _require_manage(ctx: TenantContext) -> None:
    if ctx.role not in ("owner", "admin"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="需要租户管理员权限")


def _dsl_or_400(fn, *args: Any, **kwargs: Any) -> Any:
    try:
        return fn(*args, **kwargs)
    except WorkflowDSLError as exc:
        raise HTTPException(status_code=400, detail=f"图 DSL 校验失败：{exc}") from exc


# ============================================================
# 租户管理（静态路由，先声明）
# ============================================================
@router.get("/tenant/current", summary="当前租户信息")
def current_tenant(ctx: TenantDep) -> TenantInfo:
    return TenantInfo(id=ctx.tenant.id, name=ctx.tenant.name, code=ctx.tenant.code, role=ctx.role)


@router.get("/tenant/members", summary="租户成员列表")
def tenant_members(db: DbDep, ctx: TenantDep) -> list[TenantMemberOut]:
    return [TenantMemberOut(**m) for m in svc.list_tenant_members(db, ctx.tenant_id)]


@router.post("/tenant/members", summary="添加租户成员")
def add_member(db: DbDep, ctx: TenantDep, body: TenantMemberAdd) -> TenantMemberOut:
    _require_manage(ctx)
    return TenantMemberOut(**svc.add_tenant_member(db, ctx.tenant_id, body.username, body.role))


@router.delete("/tenant/members/{user_id}", summary="移除租户成员")
def remove_member(db: DbDep, ctx: TenantDep, user_id: int) -> dict:
    _require_manage(ctx)
    svc.remove_tenant_member(db, ctx.tenant_id, user_id)
    return {"msg": "ok"}


# ============================================================
# 单节点沙箱试跑（静态路由）
# ============================================================
@router.post("/nodes/test", summary="单节点独立试跑（不落库）")
async def test_node(body: NodeTestRequest) -> NodeTestResult:
    try:
        result = await wf_runner.test_node(body.node_type, body.data, body.inputs)
    except KeyError as exc:
        raise HTTPException(status_code=400, detail=str(exc.args[0] if exc.args else exc)) from exc
    except (ValueError, TimeoutError, RuntimeError) as exc:
        return NodeTestResult(status="failed", error=str(exc))
    return NodeTestResult(**result)


@router.post("/import", summary="从 DSL 导入新工作流")
def import_dsl(db: DbDep, ctx: TenantDep, user: UserDep, body: DSLImportRequest,
               name: Optional[str] = Query(default=None, max_length=128)) -> WorkflowDetail:
    graph, dsl_name, description, icon = svc.parse_import_dsl(body.dsl)
    wf = svc.create_workflow(
        db, ctx.tenant_id, user.id,
        name=body.name or name or dsl_name,
        description=description,
        icon=icon,
        graph_dsl=graph,
    )
    return WorkflowDetail.model_validate(wf)


# ============================================================
# 工作流 CRUD
# ============================================================
@router.get("", summary="工作流列表")
def list_workflows(
    db: DbDep, ctx: TenantDep,
    keyword: str = Query(default="", max_length=128),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
) -> Page[WorkflowSummary]:
    items, total = svc.list_workflows(db, ctx.tenant_id, keyword, page, page_size)
    return Page[WorkflowSummary](
        items=[WorkflowSummary.model_validate(w) for w in items],
        total=total, page=page, size=page_size,
    )


@router.post("", summary="创建工作流")
def create_workflow(db: DbDep, ctx: TenantDep, user: UserDep, body: WorkflowCreate) -> WorkflowDetail:
    wf = _dsl_or_400(
        svc.create_workflow, db, ctx.tenant_id, user.id,
        body.name, body.description, body.icon, body.graph_dsl,
    )
    return WorkflowDetail.model_validate(wf)


@router.get("/{workflow_id}", summary="工作流详情（含草稿图）")
def get_workflow(db: DbDep, ctx: TenantDep, workflow_id: int) -> WorkflowDetail:
    wf = svc.get_workflow(db, ctx.tenant_id, workflow_id)
    return WorkflowDetail.model_validate(wf)


@router.patch("/{workflow_id}", summary="更新工作流（保存草稿）")
def update_workflow(db: DbDep, ctx: TenantDep, workflow_id: int, body: WorkflowUpdate) -> WorkflowDetail:
    wf = _dsl_or_400(
        svc.update_workflow, db, ctx.tenant_id, workflow_id,
        name=body.name, description=body.description, icon=body.icon, graph_dsl=body.graph_dsl,
    )
    return WorkflowDetail.model_validate(wf)


@router.delete("/{workflow_id}", summary="删除工作流及其运行数据")
def delete_workflow(db: DbDep, ctx: TenantDep, workflow_id: int) -> dict:
    _require_manage(ctx)
    svc.delete_workflow(db, ctx.tenant_id, workflow_id)
    return {"msg": "ok"}


# ============================================================
# 版本与发布
# ============================================================
@router.post("/{workflow_id}/publish", summary="发布草图为新版本")
def publish(db: DbDep, ctx: TenantDep, user: UserDep, workflow_id: int, body: PublishRequest) -> dict:
    try:
        version = svc.publish_workflow(db, ctx.tenant_id, workflow_id, user.id, body.note)
    except WorkflowDSLError as exc:
        raise HTTPException(status_code=400, detail=f"图 DSL 校验失败：{exc}") from exc
    return {"version": version}


@router.get("/{workflow_id}/versions", summary="版本历史")
def versions(db: DbDep, ctx: TenantDep, workflow_id: int) -> list[WorkflowVersionOut]:
    return [WorkflowVersionOut.model_validate(v) for v in svc.list_versions(db, ctx.tenant_id, workflow_id)]


@router.post("/{workflow_id}/versions/{version}/rollback", summary="回滚指定版本到草稿")
def rollback(db: DbDep, ctx: TenantDep, workflow_id: int, version: int) -> WorkflowDetail:
    wf = svc.rollback_workflow(db, ctx.tenant_id, workflow_id, version)
    return WorkflowDetail.model_validate(wf)


@router.get("/{workflow_id}/export", summary="导出 DSL（YAML/JSON）")
def export_dsl(db: DbDep, ctx: TenantDep, workflow_id: int,
               fmt: Literal["yaml", "json"] = Query(default="yaml", alias="format")) -> Response:
    wf = svc.get_workflow(db, ctx.tenant_id, workflow_id)
    graph = wf.graph_dsl or {"version": "1.0", "nodes": [], "edges": [], "features": {}}
    if fmt == "yaml":
        content = svc.export_yaml(wf, graph)
        return Response(content, media_type="application/x-yaml; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="workflow-{wf.id}.yml"'})
    payload = json.dumps(svc.build_export_dsl(wf, graph), ensure_ascii=False, indent=2)
    return Response(payload, media_type="application/json; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="workflow-{wf.id}.json"'})


@router.get("/{workflow_id}/nodes/{node_id}/upstream-vars", summary="节点可见的上游变量（变量选择器）")
def node_upstream_vars(db: DbDep, ctx: TenantDep, workflow_id: int, node_id: str,
                       source: Literal["draft", "published"] = Query(default="draft")) -> list[VariableSource]:
    wf = svc.get_workflow(db, ctx.tenant_id, workflow_id)
    graph_dsl = (wf.graph_dsl if source == "draft" else wf.published_graph_dsl) or wf.graph_dsl
    if not graph_dsl:
        return []
    graph = _dsl_or_400(parse_graph, graph_dsl)
    if node_id not in graph.nodes:
        raise HTTPException(status_code=404, detail="节点不存在")
    return [VariableSource(**item) for item in upstream_variables(graph, node_id)]


# ============================================================
# 运行
# ============================================================
def _pick_graph(wf, source: str) -> dict[str, Any]:
    if source == "draft":
        graph = wf.graph_dsl
    else:
        graph = wf.published_graph_dsl
        if not graph:
            raise HTTPException(status_code=400, detail="工作流尚未发布，无法以 published 方式运行")
    if not graph:
        raise HTTPException(status_code=400, detail="草稿图为空，请先编排工作流")
    return graph


@router.post("/{workflow_id}/run", summary="运行工作流（阻塞，返回最终结果）")
async def run_workflow(db: DbDep, ctx: TenantDep, user: UserDep, workflow_id: int, body: RunCreate) -> RunDetail:
    wf = svc.get_workflow(db, ctx.tenant_id, workflow_id)
    graph = _pick_graph(wf, body.source)
    try:
        handle = await wf_runner.start_run(
            graph_dsl=graph, inputs=body.inputs,
            tenant_id=ctx.tenant_id, user_id=user.id, workflow_id=workflow_id,
            source=body.source, trigger="api",
            stream=False,
        )
        await handle.finished.wait()
    except WorkflowDSLError as exc:
        raise HTTPException(status_code=400, detail=f"图 DSL 校验失败：{exc}") from exc
    # 后台线程在本请求会话的事务快照之后提交了 run 行（MySQL REPEATABLE READ）。
    # expire_all 只清对象缓存、不结束 DBAPI 事务，必须 rollback 结束事务，
    # 下一条查询才会拿到包含新 run 行的新快照。
    db.rollback()
    return _run_detail(db, ctx.tenant_id, workflow_id, handle.run_id)


def _run_detail(db: Session, tenant_id: int, workflow_id: int, run_id: int) -> RunDetail:
    run = svc.get_run(db, tenant_id, workflow_id, run_id)
    nodes = svc.list_node_executions(db, tenant_id, run_id)
    return RunDetail(
        id=run.id, workflow_id=run.workflow_id, status=run.status,
        trigger=run.trigger, source=run.source,
        elapsed_time=run.elapsed_time, total_tokens=run.total_tokens,
        error_message=run.error_message,
        error_node_id=run.error_node_id, error_code=run.error_code,
        created_at=run.created_at,
        inputs=run.inputs, outputs=run.outputs,
        node_executions=[NodeExecutionOut.model_validate(n) for n in nodes],
    )


@router.get("/{workflow_id}/runs/{run_id}/logs", summary="运行级节点排错日志（诊断明细）")
def get_run_logs(db: DbDep, ctx: TenantDep, workflow_id: int, run_id: int) -> list[NodeExecutionLogOut]:
    rows = svc.list_run_logs(db, ctx.tenant_id, workflow_id, run_id)
    return [NodeExecutionLogOut.model_validate(r) for r in rows]


@router.get("/{workflow_id}/runs", summary="运行记录列表")
def list_runs(db: DbDep, ctx: TenantDep, workflow_id: int,
              page: int = Query(default=1, ge=1), page_size: int = Query(default=20, ge=1, le=100)) -> Page[RunSummary]:
    items, total = svc.list_runs(db, ctx.tenant_id, workflow_id, page, page_size)
    return Page[RunSummary](
        items=[RunSummary.model_validate(r) for r in items], total=total, page=page, size=page_size,
    )


@router.get("/{workflow_id}/runs/{run_id}", summary="运行详情（含节点执行记录）")
def get_run(db: DbDep, ctx: TenantDep, workflow_id: int, run_id: int) -> RunDetail:
    return _run_detail(db, ctx.tenant_id, workflow_id, run_id)


@router.post("/{workflow_id}/runs/{run_id}/stop", summary="停止进行中的运行")
def stop_run(db: DbDep, ctx: TenantDep, workflow_id: int, run_id: int) -> dict:
    # 先按租户校验这次运行确实属于该工作流：活跃运行表是进程内全局的，
    # 只凭 run_id 取句柄会让任何登录用户停掉别人的运行（越权）。
    svc.get_run(db, ctx.tenant_id, workflow_id, run_id)
    handle = wf_runner.get_active_run(run_id)
    if handle is None:
        raise HTTPException(status_code=404, detail="运行已结束或不存在")
    handle.stop()
    return {"msg": "stopping"}


def _sse_response(handle: "wf_runner.ActiveRun", request: Request) -> StreamingResponse:
    terminal = {"workflow.completed", "workflow.failed", "workflow.stopped"}

    async def event_gen():
        try:
            while True:
                try:
                    event = await asyncio.wait_for(handle.queue.get(), timeout=wf_runner._HEARTBEAT_SECONDS)
                except asyncio.TimeoutError:
                    yield ": ping\n\n"
                    continue
                sse = wf_runner.serialize_event(event)
                data = json.dumps(sse["data"], ensure_ascii=False)
                yield f"event: {sse['event']}\ndata: {data}\n\n"
                if sse["event"] in terminal:
                    break
        finally:
            # 客户端断开时终止后台引擎（幂等：正常结束后调用无害）
            handle.stop()

    return StreamingResponse(
        event_gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive", "X-Accel-Buffering": "no"},
    )


@router.post("/{workflow_id}/run/stream", summary="流式运行（SSE，推荐编辑器调试使用）")
async def run_stream_post(
    db: DbDep, ctx: TenantDep, user: UserDep, workflow_id: int, body: RunCreate, request: Request,
) -> StreamingResponse:
    wf = svc.get_workflow(db, ctx.tenant_id, workflow_id)
    graph = _pick_graph(wf, body.source)
    try:
        handle = await wf_runner.start_run(
            graph_dsl=graph, inputs=body.inputs,
            tenant_id=ctx.tenant_id, user_id=user.id, workflow_id=workflow_id,
            source=body.source, trigger="debug",
            stream=True,
        )
    except WorkflowDSLError as exc:
        raise HTTPException(status_code=400, detail=f"图 DSL 校验失败：{exc}") from exc
    return _sse_response(handle, request)


@router.get("/{workflow_id}/run/stream", summary="流式运行（SSE，GET 形式，兼容 EventSource）")
async def run_stream_get(
    db: DbDep, ctx: TenantDep, user: UserDep, workflow_id: int, request: Request,
    inputs: str = Query(default="{}", description="JSON 字符串形式的运行输入"),
    source: Literal["draft", "published"] = Query(default="published"),
) -> StreamingResponse:
    try:
        parsed_inputs = json.loads(inputs)
        if not isinstance(parsed_inputs, dict):
            raise ValueError
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="inputs 必须是 JSON 对象字符串") from exc
    wf = svc.get_workflow(db, ctx.tenant_id, workflow_id)
    graph = _pick_graph(wf, source)
    try:
        handle = await wf_runner.start_run(
            graph_dsl=graph, inputs=parsed_inputs,
            tenant_id=ctx.tenant_id, user_id=user.id, workflow_id=workflow_id,
            source=source, trigger="debug",
            stream=True,
        )
    except WorkflowDSLError as exc:
        raise HTTPException(status_code=400, detail=f"图 DSL 校验失败：{exc}") from exc
    return _sse_response(handle, request)
