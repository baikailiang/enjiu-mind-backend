"""
工作流业务服务：租户上下文、CRUD、版本发布/回滚、DSL 导入导出。

租户隔离铁律：
- 所有查询必须携带 tenant_id 过滤（本文件统一收口）；
- 跨租户访问一律 404（不暴露资源存在性）；
- 上下文由 get_tenant_context 依赖解析，禁止在 endpoint 里自行查 tenant。

租户体系：工作流模块**不再自建租户**，直接复用主系统组织（`Tenant.id`）。
`wf_*.tenant_id` 全部指向 `tenants.id`；租户与角色由 `app.api.deps.get_permission_context`
（`users.tenant_id` + `tenant_members`）解析，见 `workflows.get_tenant_context`。
"""
from typing import Any, Optional
from datetime import datetime

import yaml
from fastapi import HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.workflow_engine import WorkflowDSLError, parse_graph
from app.models.tenant import Tenant
from app.models.workflow import (
    WfNodeExecution,
    WfNodeExecutionLog,
    WfWorkflow,
    WfWorkflowRun,
    WfWorkflowVersion,
)

DSL_ENVELOPE_KIND = "enjiu-workflow"
DSL_ENVELOPE_VERSION = "1.0"


# ============================================================
# 租户上下文
# ============================================================
class TenantContext:
    """当前请求的工作流租户上下文。

    `tenant` 是主系统组织（`app.models.tenant.Tenant`），`tenant_id` 即 `Tenant.id`；
    `role` 是用户在 `tenant_members` 里的组织内角色（owner / admin / member）。
    工作流模块**不再自建租户**，上下文由 `workflows.get_tenant_context` 从主系统解析。
    """

    def __init__(self, tenant: Tenant, role: str) -> None:
        self.tenant = tenant
        self.role = role

    @property
    def tenant_id(self) -> int:
        return int(self.tenant.id)

    @property
    def code(self) -> str:
        """组织没有独立编码，用 `t-{id}` 占位（仅 /tenant/current 回显，前端不消费）。"""
        return f"t-{self.tenant.id}"


# ============================================================
# 工作流 CRUD（全部 tenant_id 收口）
# ============================================================
def list_workflows(db: Session, tenant_id: int, keyword: str = "", page: int = 1, page_size: int = 20):
    filters = [WfWorkflow.tenant_id == tenant_id]
    if keyword:
        filters.append(WfWorkflow.name.contains(keyword))
    total = db.execute(select(func.count()).select_from(WfWorkflow).where(*filters)).scalar_one()
    items = (
        select(WfWorkflow)
        .where(*filters)
        .order_by(WfWorkflow.updated_at.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    return db.execute(items).scalars().all(), total


def get_workflow(db: Session, tenant_id: int, workflow_id: int, *, for_update: bool = False) -> WfWorkflow:
    wf = db.get(WfWorkflow, workflow_id, with_for_update=for_update)
    if wf is None or wf.tenant_id != tenant_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="工作流不存在")
    return wf


def create_workflow(
    db: Session,
    tenant_id: int,
    user_id: int,
    name: str,
    description: str = "",
    icon: str = "🧩",
    graph_dsl: Optional[dict[str, Any]] = None,
) -> WfWorkflow:
    if graph_dsl is not None:
        # 写草稿：不要求每个节点都配置完整（理由见 update_workflow 里的说明）
        parse_graph(graph_dsl, require_node_config=False)
    wf = WfWorkflow(
        tenant_id=tenant_id,
        name=name,
        description=description,
        icon=icon,
        graph_dsl=graph_dsl,
        created_by=user_id,
    )
    db.add(wf)
    db.commit()
    db.refresh(wf)
    return wf


def update_workflow(
    db: Session,
    tenant_id: int,
    workflow_id: int,
    *,
    name: Optional[str] = None,
    description: Optional[str] = None,
    icon: Optional[str] = None,
    graph_dsl: Optional[dict[str, Any]] = None,
    expected_revision: Optional[int] = None,
) -> WfWorkflow:
    wf = get_workflow(db, tenant_id, workflow_id, for_update=True)
    # 并发保护（整份覆盖的护栏）：前端把「我这份草稿基于哪一版」带上来，对不上说明
    # **别处已经改过** —— 典型场景是另一个标签页 / 很久没刷新的页面还拿着旧快照，
    # 它一保存就会把别人的改动整份写回去，而且是静默的（用户只会发现「我刚加的
    # 全局变量 / 节点没了」）。这里直接 409 拦下，让用户先刷新再改。
    # 不传 expected_revision（老客户端 / 内部调用）则不做校验，行为与改动前一致。
    if expected_revision is not None and wf.revision != expected_revision:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"这份工作流已在别处被修改（服务端版本 {wf.revision}，"
                f"你基于版本 {expected_revision}）。为避免覆盖别人的改动，"
                "请刷新页面后重新编辑。"
            ),
        )
    if name is not None:
        wf.name = name
    if description is not None:
        wf.description = description
    if icon is not None:
        wf.icon = icon
    if graph_dsl is not None:
        # 保存草稿：**不要求每个节点都配置完整**。
        # 编辑中的图必然有「刚拖进来还没配好」的节点（知识库检索、迭代、变量赋值、文档提取…），
        # 用严格校验会让自动保存每次都失败、草稿永远落不了库 —— 用户刷新页面就丢工作。
        # 结构性规则（开始节点数量、连线方向、分支端点、成环）依然照常校验，
        # 所以存进库的草稿始终是合法结构；配置完整性由**发布**与**运行**把关。
        parse_graph(graph_dsl, require_node_config=False)
        wf.graph_dsl = graph_dsl
        wf.is_published = False  # 草稿与发布图分叉
    # 任何一次保存都算草稿变了：+1 让所有拿着旧快照的页面失效（它们下次保存会被 409 拦下）
    wf.revision = (wf.revision or 0) + 1
    db.commit()
    db.refresh(wf)
    return wf


def delete_workflow(db: Session, tenant_id: int, workflow_id: int) -> None:
    wf = get_workflow(db, tenant_id, workflow_id)
    # 应用是工作流的发布 facade，工作流删除后不能留下孤儿访问入口。
    from app.models.workflow_app import WfWorkflowApp

    db.query(WfWorkflowApp).filter(
        WfWorkflowApp.tenant_id == tenant_id,
        WfWorkflowApp.workflow_id == workflow_id,
    ).delete(synchronize_session=False)
    # 级联清理本租户的运行数据。
    # 注意 wf_node_execution_logs 是后加的诊断明细表（0018），三张表都要清：
    # 漏掉它会让每次删除工作流都在库里留下孤儿行——那些行里带着 inputs / outputs
    # 快照与完整堆栈，是这批表里最大的一类，只增不减。
    run_ids = select(WfWorkflowRun.id).where(
        WfWorkflowRun.tenant_id == tenant_id,
        WfWorkflowRun.workflow_id == workflow_id,
    )
    db.query(WfNodeExecutionLog).filter(
        WfNodeExecutionLog.tenant_id == tenant_id,
        WfNodeExecutionLog.run_id.in_(run_ids),
    ).delete(synchronize_session=False)
    db.query(WfNodeExecution).filter(
        WfNodeExecution.tenant_id == tenant_id,
        WfNodeExecution.run_id.in_(run_ids),
    ).delete(synchronize_session=False)
    db.query(WfWorkflowRun).filter(WfWorkflowRun.tenant_id == tenant_id, WfWorkflowRun.workflow_id == workflow_id).delete(synchronize_session=False)
    db.query(WfWorkflowVersion).filter(WfWorkflowVersion.tenant_id == tenant_id, WfWorkflowVersion.workflow_id == workflow_id).delete(synchronize_session=False)
    db.delete(wf)
    db.commit()


# ============================================================
# 版本发布 / 回滚
# ============================================================
def graph_summary(graph: dict[str, Any] | None) -> dict[str, Any]:
    """把一份图 DSL 压成列表展示用的摘要。

    列表接口原先只给「版本号 + 说明 + 时间」，用户看不出每个版本里有什么，回滚等于盲选。
    快照（`graph_dsl`）本来就整份存着，这里只把它压成几个轻量字段 —— 完整内容留给详情接口。
    """
    g = graph or {}
    nodes = g.get("nodes") or []
    edges = g.get("edges") or []
    features = g.get("features") or {}
    gvars = features.get("global_variables") or []
    briefs: list[dict[str, str]] = []
    for node in nodes:
        if not isinstance(node, dict):
            continue
        data = node.get("data")
        briefs.append(
            {
                "id": str(node.get("id") or ""),
                "type": str(node.get("type") or ""),
                # 节点名可能是空的（新建节点没改过名），前端按 type 兜底显示中文名
                "title": str(data.get("title") or "") if isinstance(data, dict) else "",
            }
        )
    return {
        "node_count": len(nodes),
        "edge_count": len(edges),
        "global_variables": [
            str(gv.get("name")) for gv in gvars if isinstance(gv, dict) and gv.get("name")
        ],
        "nodes": briefs,
    }


def version_summary(ver: WfWorkflowVersion) -> dict[str, Any]:
    """`graph_summary` 的版本快照版。"""
    return graph_summary(ver.graph_dsl)


def auto_version_note(graph: dict[str, Any] | None) -> str:
    """版本说明留空时自动生成一句，例如「5 个节点 · 4 条连线 · 2 个全局变量」。

    刻意不带节点名：节点类型 → 中文名的映射在前端 registry 里，后端不重复维护一份，
    名字由前端列表自己按 `nodes[].type` 渲染。
    """
    summary = graph_summary(graph)
    parts = [f"{summary['node_count']} 个节点", f"{summary['edge_count']} 条连线"]
    if summary["global_variables"]:
        parts.append(f"{len(summary['global_variables'])} 个全局变量")
    return " · ".join(parts)


def publish_workflow(
    db: Session,
    tenant_id: int,
    workflow_id: int,
    user_id: int,
    note: str = "",
    *,
    expected_revision: Optional[int] = None,
    expected_version: Optional[int] = None,
) -> int:
    wf = get_workflow(db, tenant_id, workflow_id, for_update=True)
    if expected_revision is not None and wf.revision != expected_revision:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="草稿已在别处更新，已取消发布；请刷新页面后重试",
        )
    if expected_version is not None and wf.version != expected_version:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="该工作流已经发布过新版本，已取消本次发布；请刷新页面后重试",
        )
    if wf.graph_dsl is None:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="草稿为空，请先编排工作流")
    parse_graph(wf.graph_dsl)  # 发布前强校验
    new_version = wf.version + 1
    # 没填说明就自动生成一句（原先前端写死「编辑器发布」，导致每一条版本说明都一模一样）
    note = note.strip() or auto_version_note(wf.graph_dsl)
    db.add(
        WfWorkflowVersion(
            tenant_id=tenant_id,
            workflow_id=workflow_id,
            version=new_version,
            graph_dsl=wf.graph_dsl,
            note=note[:255],
            created_by=user_id,
        )
    )
    wf.version = new_version
    wf.published_graph_dsl = wf.graph_dsl
    wf.is_published = True
    wf.published_at = datetime.now()
    db.commit()
    db.refresh(wf)
    return new_version


def list_versions(db: Session, tenant_id: int, workflow_id: int) -> list[WfWorkflowVersion]:
    get_workflow(db, tenant_id, workflow_id)
    return (
        db.execute(
            select(WfWorkflowVersion)
            .where(WfWorkflowVersion.tenant_id == tenant_id, WfWorkflowVersion.workflow_id == workflow_id)
            .order_by(WfWorkflowVersion.version.desc())
        )
        .scalars()
        .all()
    )


def published_version_id(
    db: Session, tenant_id: int, wf: WfWorkflow
) -> Optional[int]:
    """返回当前 published_graph_dsl 对应的版本行 id；老数据没有版本行时返回 None。"""
    if not wf.published_graph_dsl:
        return None
    return db.scalar(
        select(WfWorkflowVersion.id).where(
            WfWorkflowVersion.tenant_id == tenant_id,
            WfWorkflowVersion.workflow_id == wf.id,
            WfWorkflowVersion.version == wf.version,
        )
    )


def get_version(db: Session, tenant_id: int, workflow_id: int, version: int) -> WfWorkflowVersion:
    """取单个版本（含完整快照），供「展开看节点配置 / 与上一版对比」。

    先 `get_workflow` 一次：跨租户 / 工作流不存在一律 404，不暴露资源存在性。
    """
    get_workflow(db, tenant_id, workflow_id)
    ver = (
        db.execute(
            select(WfWorkflowVersion).where(
                WfWorkflowVersion.tenant_id == tenant_id,
                WfWorkflowVersion.workflow_id == workflow_id,
                WfWorkflowVersion.version == version,
            )
        )
        .scalar_one_or_none()
    )
    if ver is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"版本 {version} 不存在")
    return ver


def rollback_workflow(db: Session, tenant_id: int, workflow_id: int, version: int) -> WfWorkflow:
    wf = get_workflow(db, tenant_id, workflow_id, for_update=True)
    ver = (
        db.execute(
            select(WfWorkflowVersion).where(
                WfWorkflowVersion.tenant_id == tenant_id,
                WfWorkflowVersion.workflow_id == workflow_id,
                WfWorkflowVersion.version == version,
            )
        )
        .scalar_one_or_none()
    )
    if ver is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"版本 {version} 不存在")
    wf.graph_dsl = ver.graph_dsl
    wf.is_published = False
    # 回滚也换了草稿内容 —— 同样要 +1，否则拿着旧快照的页面一保存就把回滚结果盖回去
    wf.revision = (wf.revision or 0) + 1
    db.commit()
    db.refresh(wf)
    return wf


# ============================================================
# DSL 导入 / 导出
# ============================================================
def build_export_dsl(wf: WfWorkflow, graph: dict[str, Any]) -> dict[str, Any]:
    return {
        "kind": DSL_ENVELOPE_KIND,
        "version": DSL_ENVELOPE_VERSION,
        "app": {"name": wf.name, "description": wf.description, "icon": wf.icon},
        "workflow": graph,
    }


def export_yaml(wf: WfWorkflow, graph: dict[str, Any]) -> str:
    return yaml.safe_dump(build_export_dsl(wf, graph), allow_unicode=True, sort_keys=False)


def parse_import_dsl(text: str) -> tuple[dict[str, Any], str, str, str]:
    """解析导入 DSL（YAML/JSON 自动识别）。返回 (graph, name, description, icon)。"""
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"DSL 解析失败：{exc}") from exc
    if not isinstance(data, dict):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="DSL 必须是对象")
    data = _combine_surrogates(data)

    workflow = data.get("workflow")
    if isinstance(workflow, dict) and "nodes" in workflow:
        graph = workflow
        app_info = data.get("app") or {}
    elif "nodes" in data:
        graph = data
        app_info = {}
    else:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="DSL 缺少 workflow.nodes 图定义")

    try:
        parse_graph(graph)
    except WorkflowDSLError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"DSL 图校验失败：{exc}") from exc

    name = str(app_info.get("name") or "导入的工作流")[:128]
    description = str(app_info.get("description") or "")[:512]
    icon = str(app_info.get("icon") or "🧩")[:32]
    return graph, name, description, icon


def _combine_surrogates(value: Any) -> Any:
    """合并字符串中的 UTF-16 代理对。

    json.dumps(ensure_ascii=True) 会把非 BMP 字符写成 \\ud83e\\udde9 形式的转义；
    PyYAML 解析这些转义时不做代理对合并，产生孤立代理字符，入库时
    utf-8 编码会直接报错。这里统一做 round-trip 合并。
    """
    if isinstance(value, str):
        if any(0xD800 <= ord(ch) <= 0xDFFF for ch in value):
            try:
                return value.encode("utf-16", "surrogatepass").decode("utf-16")
            except UnicodeDecodeError:
                pass
        return value
    if isinstance(value, dict):
        return {k: _combine_surrogates(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_combine_surrogates(v) for v in value]
    return value


# ============================================================
# 运行记录查询（tenant 收口）
# ============================================================
def get_run(db: Session, tenant_id: int, workflow_id: int, run_id: int) -> WfWorkflowRun:
    run = db.get(WfWorkflowRun, run_id)
    if run is None or run.tenant_id != tenant_id or run.workflow_id != workflow_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="运行记录不存在")
    return run


def list_runs(db: Session, tenant_id: int, workflow_id: int, page: int = 1, page_size: int = 20):
    get_workflow(db, tenant_id, workflow_id)
    filters = [WfWorkflowRun.tenant_id == tenant_id, WfWorkflowRun.workflow_id == workflow_id]
    total = db.execute(select(func.count()).select_from(WfWorkflowRun).where(*filters)).scalar_one()
    items = (
        select(WfWorkflowRun)
        .where(*filters)
        .order_by(WfWorkflowRun.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    return db.execute(items).scalars().all(), total


def list_node_executions(db: Session, tenant_id: int, run_id: int) -> list[WfNodeExecution]:
    """按执行顺序取节点记录。

    分两步查：先只取 id（小行，排序不会碰到大 JSON），再按 id 取整行。
    节点输出最大可到几十万字符（文档正文），直接 `SELECT * ... ORDER BY sequence`
    会让 MySQL 对含大 JSON 的整行做 filesort，默认 sort buffer 下报
    `Out of sort memory` —— 运行明明成功了，详情接口却 500。
    """
    ids = db.execute(
        select(WfNodeExecution.id)
        .where(WfNodeExecution.tenant_id == tenant_id, WfNodeExecution.run_id == run_id)
        .order_by(WfNodeExecution.sequence)
    ).scalars().all()
    if not ids:
        return []
    rows = db.execute(select(WfNodeExecution).where(WfNodeExecution.id.in_(ids))).scalars().all()
    by_id = {row.id: row for row in rows}
    return [by_id[item] for item in ids if item in by_id]


def list_run_logs(db: Session, tenant_id: int, workflow_id: int, run_id: int) -> list[WfNodeExecutionLog]:
    """运行级节点诊断日志（严格租户过滤；运行必须属于该租户的该工作流）。

    与 `list_node_executions` 同样分两步取，避免大 JSON 整行参与 filesort。
    """
    get_run(db, tenant_id, workflow_id, run_id)
    ids = db.execute(
        select(WfNodeExecutionLog.id)
        .where(WfNodeExecutionLog.tenant_id == tenant_id, WfNodeExecutionLog.run_id == run_id)
        .order_by(WfNodeExecutionLog.sequence)
    ).scalars().all()
    if not ids:
        return []
    rows = db.execute(
        select(WfNodeExecutionLog).where(WfNodeExecutionLog.id.in_(ids))
    ).scalars().all()
    by_id = {row.id: row for row in rows}
    return [by_id[item] for item in ids if item in by_id]
