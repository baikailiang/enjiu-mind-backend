"""
工作流多租户 API（/api/v1/workflows）。

路由声明顺序注意：静态段（tenant/nodes/import）必须声明在 /{workflow_id} 之前。
"""
import asyncio
import json
from typing import Annotated, Any, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session

from app.api.deps import PermissionDep, get_current_active_user, get_db
from app.core import request_limits
from app.core.workflow_engine import WorkflowDSLError, parse_graph, upstream_variables
from app.core.workflow_engine import runner as wf_runner
from app.core.workflow_engine.errors import classify
from app.core.workflow_engine.redaction import redact_obj
from app.models.tenant import Tenant
from app.models.user import User
from app.schemas.common import Page
from app.schemas.workflow import (
    DSLImportRequest,
    MaxKBFetchOut,
    MaxKBFetchRequest,
    MaxKBMigrationImportRequest,
    MaxKBMigrationPreviewOut,
    MaxKBMigrationRequest,
    NodeExecutionLogOut,
    NodeExecutionOut,
    NodeTestRequest,
    NodeTestResult,
    PublishRequest,
    RunCreate,
    RunDetail,
    RunSummary,
    TenantInfo,
    VariableSource,
    WorkflowCreate,
    WorkflowDetail,
    WorkflowAppBrief,
    WorkflowSummary,
    WorkflowUpdate,
    WorkflowVersionDetailOut,
    WorkflowVersionOut,
)
from app.services import maxkb_fetch_service as maxkb_fetch
from app.services import maxkb_migration_service as maxkb_service
from app.services import workflow_app_service as app_service
from app.services import workflow_run_access as run_access
from app.services import workflow_service as svc
from app.services.workflow_service import TenantContext

router = APIRouter(
    prefix="/workflows",
    tags=["工作流"],
    # 请求体上限（审计 #11）：DSL 整份来自请求体，超限的请求在读 body 之前就 413。
    # 挂在 router 上而不是 main.py 的全局中间件上，是因为同一进程还有知识库文档
    # 上传（multipart），全局闸门会直接把它打死；router 级则天然只覆盖工作流接口，
    # 并且在「只挂 router」的测试环境里同样生效。
    dependencies=[Depends(request_limits.enforce_body_size_limit)],
)

DbDep = Annotated[Session, Depends(get_db)]
UserDep = Annotated[User, Depends(get_current_active_user)]


def get_tenant_context(db: DbDep, perm: PermissionDep) -> TenantContext:
    """解析当前工作流租户上下文 —— 直接复用主系统组织（`Tenant.id`）。

    权威值来自 `get_permission_context`（`users.tenant_id` + `tenant_members`）；
    请求头 `X-Tenant-Id` 只是提示值（仅当用户未落库租户时参考），**防伪造**。
    **超管同样限本租户**：不因 `is_superuser` 获得跨组织工作流访问。
    角色取组织内角色（owner / admin / member）；不在成员表则按最小权限 member。
    """
    tenant = db.get(Tenant, perm.tenant_id)
    if tenant is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="组织不存在")
    return TenantContext(tenant, perm.tenant_role or "member")


TenantDep = Annotated[TenantContext, Depends(get_tenant_context)]


def _enforce_run_rate_limit(ctx: TenantDep, user: UserDep) -> None:
    """运行类操作的频率上限（审计 #11）：按 (租户, 用户) 滑动窗口，超限 429。

    只挑「重」操作挂：整图运行与单节点试跑都会起子进程、打外部接口、写数据库。
    保存 / 读列表这类轻操作不挂 —— 限流限到正常编辑体验上就成了帮倒忙。
    """
    request_limits.enforce_rate_limit(f"wf:run:{ctx.tenant_id}:{user.id}")


def _require_manage(ctx: TenantContext) -> None:
    if ctx.role not in ("owner", "admin"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="需要组织管理员权限")


def _dsl_or_400(fn, *args: Any, **kwargs: Any) -> Any:
    try:
        return fn(*args, **kwargs)
    except WorkflowDSLError as exc:
        raise HTTPException(status_code=400, detail=f"图 DSL 校验失败：{exc}") from exc


# ============================================================
# 租户信息（静态路由，先声明）
# ============================================================
# 工作流模块**不再自建租户、不再自带成员管理**：租户与成员统一由主系统
# 「组织管理」维护（`tenants` / `tenant_members`），工作流侧只读复用。
# 原 `GET/POST/DELETE /workflows/tenant/members` 三个端点已下线。
@router.get("/tenant/current", summary="当前组织信息")
def current_tenant(ctx: TenantDep) -> TenantInfo:
    return TenantInfo(id=ctx.tenant_id, name=ctx.tenant.name, code=ctx.code, role=ctx.role)


# ============================================================
# 单节点沙箱试跑（静态路由）
# ============================================================
@router.post("/nodes/test", summary="单节点独立试跑（不落库）", dependencies=[Depends(_enforce_run_rate_limit)])
async def test_node(body: NodeTestRequest, ctx: TenantDep, user: UserDep) -> NodeTestResult:
    """试跑单个节点，不落库。

    **必须带鉴权**：这个端点会把用户提交的 `data` 原样交给执行器运行，而
    `code` / `http_request` / `document_extractor` / `knowledge_retrieval` 这些节点
    能执行代码、发起外连、读取文件。少了依赖就等于在公网上开了一个**匿名远程代码执行入口**
    —— 历史上这里恰好漏了 `Depends`，而 router 与 app 也都没有全局依赖，
    所以是彻底裸奔的（已由安全审计复现：不带 Authorization 请求返回 200 并回显执行结果）。

    失败一律返回 200 + `status="failed"` + 归类后的 `error_code`，不抛 500：
    前端要靠 `error_code` 对齐诊断文案，而「用户把代码写错」是正常误操作，
    表现成 500 会让人以为是服务端故障。

    `features` 是图级配置（当前承载 `features.global_variables`）：试跑临时造的单节点图
    默认没有它，赋值节点会必失败、引用 `{{#_global.x#}}` 的节点也会报变量不存在。
    前端把当前图的 features 带上来即可，与整图运行同一口径；不传则维持原行为。
    """
    try:
        result = await wf_runner.test_node(
            body.node_type, body.data, body.inputs,
            features=body.features,
            tenant_id=ctx.tenant_id, user_id=user.id,
        )
    except KeyError as exc:
        raise HTTPException(status_code=400, detail=str(exc.args[0] if exc.args else exc)) from exc
    except Exception as exc:  # noqa: BLE001 - 试跑不允许把任何异常漏成 500
        # 统一走 classify()，与全量运行侧（engine.py 也是 classify）同一套口径：
        # SyntaxError、执行器内部异常等都要变成稳定的 error_code 与可读建议
        info = classify(exc, body.node_type)
        return NodeTestResult(
            status="failed",
            error=info.message,
            error_code=info.code,
            error_suggestion=info.suggestion,
            metadata={"error_detail": info.detail, "tenant_id": ctx.tenant_id, "user_id": user.id},
        )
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


@router.post(
    "/maxkb/fetch",
    response_model=MaxKBFetchOut,
    summary="只读拉取 MaxKB 应用快照",
)
def fetch_maxkb_snapshot(
    db: DbDep,
    ctx: TenantDep,
    user: UserDep,
    body: MaxKBFetchRequest,
) -> MaxKBFetchOut:
    """只调用 MaxKB 的登录/应用详情/工具详情 GET，不修改 MaxKB 数据。"""
    try:
        snapshot = maxkb_fetch.fetch_maxkb_snapshot(
            body.app_url,
            base_url=body.base_url,
            username=body.username,
            password=body.password,
            token=body.token,
        )
    except maxkb_fetch.MaxKBFetchError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    app = snapshot.get("data") if isinstance(snapshot.get("data"), dict) else snapshot
    return MaxKBFetchOut(
        app_id=str(app.get("id") or ""),
        name=str(app.get("name") or ""),
        snapshot=snapshot,
    )


@router.post(
    "/maxkb/preview",
    response_model=MaxKBMigrationPreviewOut,
    summary="预览 MaxKB 应用快照转换结果",
)
def preview_maxkb_migration(
    db: DbDep,
    ctx: TenantDep,
    user: UserDep,
    body: MaxKBMigrationRequest,
) -> MaxKBMigrationPreviewOut:
    """只转换，不落库；模型和知识库留空，由用户进入编辑器后手动选择。"""
    try:
        result = maxkb_service.preview_maxkb_snapshot(
            body.snapshot, body.options.model_dump()
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return MaxKBMigrationPreviewOut(
        name=result.name,
        description=result.description,
        icon=result.icon,
        graph_dsl=result.graph_dsl,
        issues=[item.as_dict() for item in result.issues],
        summary=result.summary,
    )


@router.post(
    "/maxkb/import",
    response_model=WorkflowDetail,
    summary="把 MaxKB 应用快照导入为工作流草稿",
)
def import_maxkb_migration(
    db: DbDep,
    ctx: TenantDep,
    user: UserDep,
    body: MaxKBMigrationImportRequest,
) -> WorkflowDetail:
    """草稿导入，不发布、不创建应用；模型/知识库需用户后续手动配置。"""
    try:
        result = maxkb_service.preview_maxkb_snapshot(
            body.snapshot, body.options.model_dump()
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if result.errors:
        detail = "；".join(f"{item.code}: {item.message}" for item in result.errors)
        raise HTTPException(status_code=400, detail=detail)
    wf = svc.create_workflow(
        db,
        ctx.tenant_id,
        user.id,
        name=body.name or result.name,
        description=body.description if body.description is not None else result.description,
        icon=body.icon or result.icon,
        graph_dsl=result.graph_dsl,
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
    # 发布即上线：列表一次补齐每条的「应用」摘要，前端不用为了一个入口再拉一次 /apps
    briefs = app_service.app_briefs(db, ctx.tenant_id, [w.id for w in items])
    rows: list[WorkflowSummary] = []
    for wf in items:
        summary = WorkflowSummary.model_validate(wf)
        brief = briefs.get(int(wf.id))
        if brief:
            summary = summary.model_copy(update={"app": WorkflowAppBrief(**brief)})
        rows.append(summary)
    return Page[WorkflowSummary](
        items=rows,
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
    detail = WorkflowDetail.model_validate(wf)
    brief = app_service.app_briefs(db, ctx.tenant_id, [wf.id]).get(int(wf.id))
    if brief:
        detail = detail.model_copy(update={"app": WorkflowAppBrief(**brief)})
    return detail


@router.patch("/{workflow_id}", summary="更新工作流（保存草稿）")
def update_workflow(db: DbDep, ctx: TenantDep, workflow_id: int, body: WorkflowUpdate) -> WorkflowDetail:
    """保存草稿。

    `expected_revision` 是并发护栏：前端回传「我这份草稿基于哪一版」，对不上返回 **409**
    （别处已改过，典型是另一个标签页拿着旧快照）。不传则不校验，老客户端行为不变。
    """
    wf = _dsl_or_400(
        svc.update_workflow, db, ctx.tenant_id, workflow_id,
        name=body.name, description=body.description, icon=body.icon, graph_dsl=body.graph_dsl,
        expected_revision=body.expected_revision,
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
@router.post("/{workflow_id}/publish", summary="发布草图为新版本（发布即上线）")
def publish(db: DbDep, ctx: TenantDep, user: UserDep, workflow_id: int, body: PublishRequest) -> dict:
    _require_manage(ctx)
    try:
        version = svc.publish_workflow(
            db, ctx.tenant_id, workflow_id, user.id, body.note,
            expected_revision=body.expected_revision,
            expected_version=body.expected_version,
        )
    except WorkflowDSLError as exc:
        raise HTTPException(status_code=400, detail=f"图 DSL 校验失败：{exc}") from exc
    # 发布即上线：应用（分享/运行入口）跟着这次发布一起推进到新版本，
    # 不再需要用户再去「应用列表」里手动点一次「同步最新版本」。
    app = app_service.ensure_app_for_workflow(
        db,
        tenant_id=ctx.tenant_id,
        workflow_id=workflow_id,
        user_id=user.id,
    )
    return {
        "version": version,
        "app": {
            "id": int(app.id),
            "slug": app.slug,
            "version": int(app.version),
            "is_enabled": bool(app.is_enabled),
            "has_token": bool(app.access_token_hash),
        },
    }


@router.get("/{workflow_id}/versions", summary="版本历史")
def versions(db: DbDep, ctx: TenantDep, workflow_id: int) -> list[WorkflowVersionOut]:
    """版本列表。除版本号/说明/时间外，一并给出内容摘要（节点数、连线数、全局变量、节点清单），
    这样不用点开就能看出每个版本里有什么 —— 否则回滚只能盲选。"""
    return [
        WorkflowVersionOut(
            id=v.id,
            version=v.version,
            note=v.note,
            created_at=v.created_at,
            created_by=v.created_by,
            **svc.version_summary(v),
        )
        for v in svc.list_versions(db, ctx.tenant_id, workflow_id)
    ]


@router.get("/{workflow_id}/versions/{version}", summary="版本详情（含完整图快照）")
def version_detail(db: DbDep, ctx: TenantDep, workflow_id: int, version: int) -> WorkflowVersionDetailOut:
    """单个版本的完整内容。前端「展开」时按需拉，用于展示节点配置与「与上一版对比」。"""
    v = svc.get_version(db, ctx.tenant_id, workflow_id, version)
    return WorkflowVersionDetailOut(
        id=v.id,
        version=v.version,
        note=v.note,
        created_at=v.created_at,
        created_by=v.created_by,
        # 版本历史是给同租户成员看的：图里的 api_key/token 等敏感值统一掩码，
        # 回滚仍使用数据库原始快照，不受这里影响。
        graph_dsl=redact_obj(v.graph_dsl or {}),
        **svc.version_summary(v),
    )


@router.post("/{workflow_id}/versions/{version}/rollback", summary="回滚指定版本到草稿")
def rollback(db: DbDep, ctx: TenantDep, workflow_id: int, version: int) -> WorkflowDetail:
    wf = svc.rollback_workflow(db, ctx.tenant_id, workflow_id, version)
    return WorkflowDetail.model_validate(wf)


@router.get("/{workflow_id}/export", summary="导出 DSL（YAML/JSON）")
def export_dsl(db: DbDep, ctx: TenantDep, workflow_id: int,
               fmt: Literal["yaml", "json"] = Query(default="yaml", alias="format")) -> Response:
    wf = svc.get_workflow(db, ctx.tenant_id, workflow_id)
    graph = wf.graph_dsl or {"version": "1.0", "nodes": [], "edges": [], "features": {}}
    # 导出文件会离开系统边界：敏感配置只导出掩码值，避免把密钥带进下载文件。
    graph = redact_obj(graph)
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


def _release_request_session(db: Session) -> None:
    """把请求级 DB 会话的连接**提前归还**给连接池。

    `get_db` 提供的会话在请求结束前一直占着池里的一条连接。运行类端点会
    `await` 整趟运行（几秒到几分钟），并把返回值交给 SSE 流 —— 期间会话只是
    被挂着，却锁住了一条连接；并发几次就能把连接池占满，让**其它**接口全部
    卡在拿连接上（审计 #14）。

    `Session.close()` 只归还 DBAPI 连接并清空对象缓存，**不会**让会话失效：
    之后再执行查询会自动重新取一条连接，所以后面的读取照常可用。
    调用前提：需要从 ORM 对象上取的东西（图 DSL）必须已经取完 —— `_pick_graph`
    返回的是纯 dict，满足这一点。
    """
    try:
        db.close()
    except Exception:  # noqa: BLE001 - 归还失败不该让请求失败，finally 里还会再关一次
        pass


@router.post("/{workflow_id}/run", summary="运行工作流（阻塞，返回最终结果）", dependencies=[Depends(_enforce_run_rate_limit)])
async def run_workflow(db: DbDep, ctx: TenantDep, user: UserDep, workflow_id: int, body: RunCreate) -> RunDetail:
    wf = svc.get_workflow(db, ctx.tenant_id, workflow_id)
    graph = _pick_graph(wf, body.source)
    workflow_version_id = (
        svc.published_version_id(db, ctx.tenant_id, wf)
        if body.source == "published" else None
    )
    _release_request_session(db)
    try:
        handle = await wf_runner.start_run(
            graph_dsl=graph, inputs=body.inputs,
            tenant_id=ctx.tenant_id, user_id=user.id, workflow_id=workflow_id,
            source=body.source, trigger="api",
            workflow_version_id=workflow_version_id,
            stream=False,
        )
        await handle.finished.wait()
    except WorkflowDSLError as exc:
        raise HTTPException(status_code=400, detail=f"图 DSL 校验失败：{exc}") from exc
    except wf_runner.WorkflowRunLimitError as exc:
        # 并发上限（审计 #11）：429 而不是 500 —— 这是「稍后重试」而不是服务端故障
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail=str(exc)) from exc
    # 后台线程在本请求会话的事务快照之后提交了 run 行（MySQL REPEATABLE READ）。
    # expire_all 只清对象缓存、不结束 DBAPI 事务，必须 rollback 结束事务，
    # 下一条查询才会拿到包含新 run 行的新快照。
    db.rollback()
    return _run_detail(db, ctx.tenant_id, workflow_id, handle.run_id)


def _run_detail(
    db: Session,
    tenant_id: int,
    workflow_id: int,
    run_id: int,
    *,
    payload_visible: bool = True,
) -> RunDetail:
    run = svc.get_run(db, tenant_id, workflow_id, run_id)
    nodes = svc.list_node_executions(db, tenant_id, run_id)
    # 紧凑表只有 error_message；错误码 / 排错建议 / 结构化上下文在诊断表里（缺陷 Q4），
    # 按 node_id 合并过来，让运行详情与单节点试跑的口径一致。
    diagnostics = {
        row.node_id: row
        for row in svc.list_run_logs(db, tenant_id, workflow_id, run_id)
    }
    node_items: list[NodeExecutionOut] = []
    for node in nodes:
        item = NodeExecutionOut.model_validate(node)
        log_row = diagnostics.get(node.node_id)
        if log_row is not None:
            item.error_code = log_row.error_type
            item.error_suggestion = log_row.error_suggestion
            if payload_visible:
                item.error_detail = log_row.error_detail
        if not payload_visible:
            # 元数据（节点名/状态/耗时/错误码）仍可见；正文和结构化诊断不返回。
            # error_message 可能夹带模型/工具原文，按 payload 处理；错误码和节点还在。
            item.inputs = None
            item.outputs = None
            item.error_message = None
            item.error_detail = None
            item.execution_metadata = None
        node_items.append(item)
    return RunDetail(
        id=run.id, workflow_id=run.workflow_id,
        workflow_version_id=run.workflow_version_id,
        status=run.status,
        trigger=run.trigger, source=run.source,
        elapsed_time=run.elapsed_time, total_tokens=run.total_tokens,
        error_message=run.error_message if payload_visible else None,
        error_node_id=run.error_node_id, error_code=run.error_code,
        created_by=run.created_by,
        payload_visible=payload_visible,
        created_at=run.created_at,
        inputs=run.inputs if payload_visible else None,
        outputs=run.outputs if payload_visible else None,
        node_executions=node_items,
    )


@router.get("/{workflow_id}/runs/{run_id}/logs", summary="运行级节点排错日志（诊断明细）")
def get_run_logs(
    db: DbDep, ctx: TenantDep, perm: PermissionDep, workflow_id: int, run_id: int
) -> list[NodeExecutionLogOut]:
    run = svc.get_run(db, ctx.tenant_id, workflow_id, run_id)
    if not run_access.can_view_run_payload(db, run, perm):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="运行正文受知识库/文件权限限制，无权查看节点日志",
        )
    rows = svc.list_run_logs(db, ctx.tenant_id, workflow_id, run_id)
    return [NodeExecutionLogOut.model_validate(r) for r in rows]


@router.get("/{workflow_id}/runs", summary="运行记录列表")
def list_runs(
    db: DbDep, ctx: TenantDep, perm: PermissionDep, workflow_id: int,
    page: int = Query(default=1, ge=1), page_size: int = Query(default=20, ge=1, le=100),
) -> Page[RunSummary]:
    runs, total = svc.list_runs(db, ctx.tenant_id, workflow_id, page, page_size)
    visibility = run_access.payload_visibility_map(db, list(runs), perm)
    items = []
    for run in runs:
        payload_visible = visibility.get(int(run.id), True)
        items.append(
            RunSummary.model_validate(run).model_copy(
                update={
                    "payload_visible": payload_visible,
                    # 列表只保留稳定错误码/节点；原始 message 可能夹带正文。
                    "error_message": run.error_message if payload_visible else None,
                }
            )
        )
    return Page[RunSummary](items=items, total=total, page=page, size=page_size)


@router.get("/{workflow_id}/runs/{run_id}", summary="运行详情（含节点执行记录）")
def get_run(
    db: DbDep, ctx: TenantDep, perm: PermissionDep, workflow_id: int, run_id: int
) -> RunDetail:
    run = svc.get_run(db, ctx.tenant_id, workflow_id, run_id)
    payload_visible = run_access.can_view_run_payload(db, run, perm)
    return _run_detail(
        db, ctx.tenant_id, workflow_id, run_id, payload_visible=payload_visible
    )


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
        headers={"Cache-Control": "no-cache, no-transform", "Connection": "keep-alive", "X-Accel-Buffering": "no"},
    )


@router.post("/{workflow_id}/run/stream", summary="流式运行（SSE，推荐编辑器调试使用）", dependencies=[Depends(_enforce_run_rate_limit)])
async def run_stream_post(
    db: DbDep, ctx: TenantDep, user: UserDep, workflow_id: int, body: RunCreate, request: Request,
) -> StreamingResponse:
    wf = svc.get_workflow(db, ctx.tenant_id, workflow_id)
    graph = _pick_graph(wf, body.source)
    workflow_version_id = (
        svc.published_version_id(db, ctx.tenant_id, wf)
        if body.source == "published" else None
    )
    # SSE 流会持续到整趟运行结束，而请求级会话要到流结束才被释放 —— 同样要在
    # 开跑前把连接还回池子（审计 #14，理由见 _release_request_session）
    _release_request_session(db)
    try:
        handle = await wf_runner.start_run(
            graph_dsl=graph, inputs=body.inputs,
            tenant_id=ctx.tenant_id, user_id=user.id, workflow_id=workflow_id,
            source=body.source, trigger="debug",
            workflow_version_id=workflow_version_id,
            stream=True,
        )
    except WorkflowDSLError as exc:
        raise HTTPException(status_code=400, detail=f"图 DSL 校验失败：{exc}") from exc
    except wf_runner.WorkflowRunLimitError as exc:
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail=str(exc)) from exc
    return _sse_response(handle, request)


@router.get("/{workflow_id}/run/stream", summary="流式运行（SSE，GET 形式，兼容 EventSource）", dependencies=[Depends(_enforce_run_rate_limit)])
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
    workflow_version_id = (
        svc.published_version_id(db, ctx.tenant_id, wf)
        if source == "published" else None
    )
    _release_request_session(db)
    try:
        handle = await wf_runner.start_run(
            graph_dsl=graph, inputs=parsed_inputs,
            tenant_id=ctx.tenant_id, user_id=user.id, workflow_id=workflow_id,
            source=source, trigger="debug",
            workflow_version_id=workflow_version_id,
            stream=True,
        )
    except WorkflowDSLError as exc:
        raise HTTPException(status_code=400, detail=f"图 DSL 校验失败：{exc}") from exc
    except wf_runner.WorkflowRunLimitError as exc:
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail=str(exc)) from exc
    return _sse_response(handle, request)
