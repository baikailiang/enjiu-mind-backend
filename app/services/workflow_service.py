"""
工作流业务服务：租户上下文、CRUD、版本发布/回滚、DSL 导入导出。

租户隔离铁律：
- 所有查询必须携带 tenant_id 过滤（本文件统一收口）；
- 跨租户访问一律 404（不暴露资源存在性）；
- 上下文由 get_tenant_context 依赖解析，禁止在 endpoint 里自行查 tenant。
"""
from typing import Any, Optional
from datetime import datetime

import yaml
from fastapi import HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.workflow_engine import WorkflowDSLError, parse_graph
from app.models.user import User
from app.models.workflow import (
    WfNodeExecution,
    WfNodeExecutionLog,
    WfTenant,
    WfTenantMember,
    WfWorkflow,
    WfWorkflowRun,
    WfWorkflowVersion,
)
from app.services import user_service

DSL_ENVELOPE_KIND = "enjiu-workflow"
DSL_ENVELOPE_VERSION = "1.0"


# ============================================================
# 租户上下文
# ============================================================
class TenantContext:
    def __init__(self, tenant: WfTenant, role: str) -> None:
        self.tenant = tenant
        self.role = role

    @property
    def tenant_id(self) -> int:
        return self.tenant.id


def _tenant_code_for_user(user: User) -> str:
    return f"ws-{user.id}-{user.username}"[:64]


def get_or_create_tenant(db: Session, user: User) -> TenantContext:
    """解析用户当前租户；无绑定则自动开通个人工作空间（owner）。"""
    memberships = (
        db.execute(
            select(WfTenantMember).where(WfTenantMember.user_id == user.id).order_by(WfTenantMember.id)
        )
        .scalars()
        .all()
    )
    if not memberships:
        code = _tenant_code_for_user(user)
        existing = db.execute(select(WfTenant).where(WfTenant.code == code)).scalar_one_or_none()
        if existing is None:
            tenant = WfTenant(name=f"{user.username} 的工作空间", code=code, created_by=user.id)
            db.add(tenant)
            db.flush()
        else:
            tenant = existing
        db.add(WfTenantMember(tenant_id=tenant.id, user_id=user.id, role="owner"))
        db.commit()
        db.refresh(tenant)
        return TenantContext(tenant, "owner")
    first = memberships[0]
    tenant = db.get(WfTenant, first.tenant_id)
    if tenant is None:  # 数据不一致时自愈：重建绑定
        db.delete(first)
        db.commit()
        return get_or_create_tenant(db, user)
    return TenantContext(tenant, first.role)


def switch_tenant(db: Session, user: User, tenant_id: int) -> TenantContext:
    """校验用户属于目标租户，返回其上下文（用于 X-Tenant-Id 切换）。"""
    membership = (
        db.execute(
            select(WfTenantMember).where(
                WfTenantMember.user_id == user.id, WfTenantMember.tenant_id == tenant_id
            )
        )
        .scalar_one_or_none()
    )
    if membership is None:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="不属于该组织，禁止访问")
    tenant = db.get(WfTenant, tenant_id)
    if tenant is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="组织不存在")
    return TenantContext(tenant, membership.role)


def list_tenant_members(db: Session, tenant_id: int) -> list[dict[str, Any]]:
    rows = (
        db.execute(
            select(WfTenantMember, User)
            .join(User, User.id == WfTenantMember.user_id)
            .where(WfTenantMember.tenant_id == tenant_id)
            .order_by(WfTenantMember.id)
        )
        .all()
    )
    return [
        {"id": m.id, "user_id": u.id, "username": u.username, "role": m.role, "created_at": m.created_at}
        for m, u in rows
    ]


def add_tenant_member(db: Session, tenant_id: int, username: str, role: str) -> dict[str, Any]:
    user = user_service.get_by_username(db, username)
    if user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"用户 {username} 不存在")
    exists = (
        db.execute(
            select(WfTenantMember).where(
                WfTenantMember.tenant_id == tenant_id, WfTenantMember.user_id == user.id
            )
        )
        .scalar_one_or_none()
    )
    if exists:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="该用户已是组织成员")
    member = WfTenantMember(tenant_id=tenant_id, user_id=user.id, role=role)
    db.add(member)
    db.commit()
    db.refresh(member)
    return {"id": member.id, "user_id": user.id, "username": user.username, "role": member.role, "created_at": member.created_at}


def remove_tenant_member(db: Session, tenant_id: int, user_id: int) -> None:
    member = (
        db.execute(
            select(WfTenantMember).where(
                WfTenantMember.tenant_id == tenant_id, WfTenantMember.user_id == user_id
            )
        )
        .scalar_one_or_none()
    )
    if member is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="成员不存在")
    if member.role == "owner":
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="不能移除空间所有者")
    db.delete(member)
    db.commit()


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
) -> WfWorkflow:
    wf = get_workflow(db, tenant_id, workflow_id, for_update=True)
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
    db.commit()
    db.refresh(wf)
    return wf


def delete_workflow(db: Session, tenant_id: int, workflow_id: int) -> None:
    wf = get_workflow(db, tenant_id, workflow_id)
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
def publish_workflow(db: Session, tenant_id: int, workflow_id: int, user_id: int, note: str = "") -> int:
    wf = get_workflow(db, tenant_id, workflow_id, for_update=True)
    if wf.graph_dsl is None:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="草稿为空，请先编排工作流")
    parse_graph(wf.graph_dsl)  # 发布前强校验
    new_version = wf.version + 1
    db.add(
        WfWorkflowVersion(
            tenant_id=tenant_id,
            workflow_id=workflow_id,
            version=new_version,
            graph_dsl=wf.graph_dsl,
            note=note,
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
    return (
        db.execute(
            select(WfNodeExecution)
            .where(WfNodeExecution.tenant_id == tenant_id, WfNodeExecution.run_id == run_id)
            .order_by(WfNodeExecution.sequence)
        )
        .scalars()
        .all()
    )


def list_run_logs(db: Session, tenant_id: int, workflow_id: int, run_id: int) -> list[WfNodeExecutionLog]:
    """运行级节点诊断日志（严格租户过滤；运行必须属于该租户的该工作流）。"""
    get_run(db, tenant_id, workflow_id, run_id)
    return (
        db.execute(
            select(WfNodeExecutionLog)
            .where(WfNodeExecutionLog.tenant_id == tenant_id, WfNodeExecutionLog.run_id == run_id)
            .order_by(WfNodeExecutionLog.sequence)
        )
        .scalars()
        .all()
    )
