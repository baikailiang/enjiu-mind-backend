"""
工作流模块 ORM 模型（wf_ 前缀，多租户隔离）。

隔离约定：
- 所有业务表必须携带 tenant_id 并建立以 tenant_id 为首列的联合索引；
- 查询必须由 workflow_service 统一追加 tenant_id 过滤，禁止绕过。
"""
from datetime import datetime
from typing import Any, Optional

from sqlalchemy import (
    Boolean,
    DateTime,
    Float,
    Index,
    Integer,
    JSON,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base_class import Base


class WfTenant(Base):
    """工作流租户（工作流模块自建租户体系，与用户通过 wf_tenant_members 关联）。"""

    __tablename__ = "wf_tenants"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True, comment="主键")
    name: Mapped[str] = mapped_column(String(128), nullable=False, comment="租户名称")
    code: Mapped[str] = mapped_column(
        String(64), unique=True, index=True, nullable=False, comment="租户编码（全局唯一）"
    )
    description: Mapped[str] = mapped_column(
        String(512), default="", nullable=False, server_default="", comment="描述"
    )
    created_by: Mapped[int] = mapped_column(Integer, index=True, nullable=False, comment="创建人用户ID")

    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False, comment="创建时间"
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now(), nullable=False, comment="更新时间"
    )

    def __repr__(self) -> str:  # pragma: no cover
        return f"<WfTenant id={self.id} code={self.code!r}>"


class WfTenantMember(Base):
    """租户成员绑定（用户 <-> 租户，多对多）。"""

    __tablename__ = "wf_tenant_members"
    __table_args__ = (
        UniqueConstraint("tenant_id", "user_id", name="uq_wf_tenant_member"),
        Index("ix_wf_tenant_members_user", "user_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True, comment="主键")
    tenant_id: Mapped[int] = mapped_column(Integer, nullable=False, comment="租户ID")
    user_id: Mapped[int] = mapped_column(Integer, nullable=False, comment="用户ID")
    role: Mapped[str] = mapped_column(
        String(32), default="owner", nullable=False, server_default="owner", comment="角色 owner/admin/member"
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False, comment="创建时间"
    )


class WfWorkflow(Base):
    """工作流定义（含草稿图与已发布图快照）。"""

    __tablename__ = "wf_workflows"
    __table_args__ = (Index("ix_wf_workflows_tenant_updated", "tenant_id", "updated_at"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True, comment="主键")
    tenant_id: Mapped[int] = mapped_column(Integer, nullable=False, comment="租户ID")
    name: Mapped[str] = mapped_column(String(128), nullable=False, comment="工作流名称")
    description: Mapped[str] = mapped_column(
        String(512), default="", nullable=False, server_default="", comment="描述"
    )
    icon: Mapped[str] = mapped_column(
        String(32), default="🧩", nullable=False, server_default="🧩", comment="图标"
    )
    # 草稿图 DSL：{"version": "1.0", "nodes": [...], "edges": [...], "features": {...}}
    graph_dsl: Mapped[Optional[dict[str, Any]]] = mapped_column(JSON, nullable=True, comment="草稿图 DSL")
    # 已发布版本号（0 = 从未发布）
    version: Mapped[int] = mapped_column(Integer, default=0, nullable=False, server_default="0", comment="已发布版本号")
    revision: Mapped[int] = mapped_column(
        Integer, default=0, nullable=False, server_default="0",
        comment=(
            "草稿修订号：草稿被改一次 +1。前端保存时回传「我基于哪一版」，"
            "对不上说明别处已改过（典型：另一个标签页拿着旧内容），后端拦下不让覆盖"
        ),
    )
    is_published: Mapped[bool] = mapped_column(
        Boolean, default=False, nullable=False, server_default="0", comment="草稿是否已发布（草稿与发布图一致）"
    )
    published_graph_dsl: Mapped[Optional[dict[str, Any]]] = mapped_column(
        JSON, nullable=True, comment="已发布图 DSL 快照"
    )
    published_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True, comment="最近发布时间")
    created_by: Mapped[int] = mapped_column(Integer, index=True, nullable=False, comment="创建人用户ID")

    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False, comment="创建时间"
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now(), nullable=False, comment="更新时间"
    )

    @property
    def has_unpublished_changes(self) -> bool:
        """是否曾发布过、且当前草稿又保存过（发布基线仍在，只是已分叉）。"""
        return bool(self.published_graph_dsl is not None and not self.is_published)

    def __repr__(self) -> str:  # pragma: no cover
        return f"<WfWorkflow id={self.id} tenant={self.tenant_id} name={self.name!r}>"


class WfWorkflowVersion(Base):
    """工作流历史版本（发布时快照，用于回滚）。"""

    __tablename__ = "wf_workflow_versions"
    __table_args__ = (
        UniqueConstraint("workflow_id", "version", name="uq_wf_workflow_version"),
        Index("ix_wf_workflow_versions_tenant", "tenant_id", "workflow_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True, comment="主键")
    tenant_id: Mapped[int] = mapped_column(Integer, nullable=False, comment="租户ID")
    workflow_id: Mapped[int] = mapped_column(Integer, nullable=False, comment="工作流ID")
    version: Mapped[int] = mapped_column(Integer, nullable=False, comment="版本号")
    graph_dsl: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, comment="该版本图 DSL")
    note: Mapped[str] = mapped_column(
        String(255), default="", nullable=False, server_default="", comment="版本说明"
    )
    created_by: Mapped[int] = mapped_column(Integer, nullable=False, comment="发布人用户ID")

    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False, comment="创建时间"
    )


class WfWorkflowRun(Base):
    """工作流运行记录。"""

    __tablename__ = "wf_workflow_runs"
    __table_args__ = (Index("ix_wf_workflow_runs_tenant_wf", "tenant_id", "workflow_id", "created_at"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True, comment="主键")
    tenant_id: Mapped[int] = mapped_column(Integer, nullable=False, comment="租户ID")
    workflow_id: Mapped[int] = mapped_column(Integer, nullable=False, comment="工作流ID")
    app_id: Mapped[Optional[int]] = mapped_column(
        Integer, nullable=True, index=True, comment="来源工作流应用 ID；普通编辑器运行/调试为空"
    )
    conversation_id: Mapped[Optional[int]] = mapped_column(
        Integer, nullable=True, index=True, comment="会话记忆 ID；未开启记忆时为空"
    )
    #: 公开调用的客户端标识（IP），用于「每客户端每日运行上限」统计。
    client_key: Mapped[Optional[str]] = mapped_column(
        String(64), nullable=True, index=True, comment="客户端标识（公开调用按 IP）"
    )
    workflow_version_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, comment="运行的版本快照ID")
    # 运行基于哪份图：draft=编辑调试 / published=已发布
    source: Mapped[str] = mapped_column(
        String(16), default="published", nullable=False, server_default="published", comment="图来源 draft/published"
    )
    # 触发方式：debug=编辑器调试 / api=API 调用 / single_node=单节点试跑
    trigger: Mapped[str] = mapped_column(
        String(16), default="api", nullable=False, server_default="api", comment="触发方式 debug/api/single_node"
    )
    status: Mapped[str] = mapped_column(
        String(16), default="running", nullable=False, server_default="running", comment="状态 running/succeeded/failed/stopped"
    )
    inputs: Mapped[Optional[dict[str, Any]]] = mapped_column(JSON, nullable=True, comment="运行输入快照")
    outputs: Mapped[Optional[dict[str, Any]]] = mapped_column(JSON, nullable=True, comment="运行输出快照（End 节点聚合）")
    #: 运行正文（inputs/outputs/节点正文/日志）涉及的受控资源。空对象表示已确认没有
    #: 受控资源；NULL 表示存量/未知，读取时按更保守的规则处理。
    payload_scope_json: Mapped[Optional[dict[str, Any]]] = mapped_column(
        JSON, nullable=True, comment="运行正文数据范围：kb_ids / asset_ids"
    )
    error_message: Mapped[Optional[str]] = mapped_column(Text, nullable=True, comment="失败原因（简明）")
    # ---- 失败定位（可观测性）----
    error_node_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, comment="首个失败节点ID")
    error_code: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, comment="错误分类码（见 errors.py）")
    elapsed_time: Mapped[float] = mapped_column(Float, default=0.0, nullable=False, server_default="0", comment="总耗时(秒)")
    total_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False, server_default="0", comment="总 Token 消耗")
    node_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False, server_default="0", comment="节点总数")
    created_by: Mapped[int] = mapped_column(Integer, index=True, nullable=False, comment="触发人用户ID")

    started_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False, comment="开始时间"
    )
    finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True, comment="结束时间")
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False, comment="创建时间"
    )

    def __repr__(self) -> str:  # pragma: no cover
        return f"<WfWorkflowRun id={self.id} workflow={self.workflow_id} status={self.status!r}>"


class WfNodeExecutionLog(Base):
    """节点级执行明细与排错日志表（诊断主表，一次运行中**每个节点一行**）。

    重试过程不另起行：同一 (run_id, node_id) 复用一行，过程记录在
    `retry_count`（重试次数）与 `step_logs`（逐条打点）里。
    与 wf_node_executions（紧凑状态表，供运行详情 API）并行写入：
    本表承载深度排错所需的全量诊断数据——入参/出参快照、错误分类、
    堆栈、排错建议、打点日志（step_logs）、重试计数等。
    """

    __tablename__ = "wf_node_execution_logs"
    __table_args__ = (Index("ix_wf_node_exec_logs_tenant_run", "tenant_id", "run_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True, comment="主键")
    tenant_id: Mapped[int] = mapped_column(Integer, nullable=False, comment="租户ID")
    run_id: Mapped[int] = mapped_column(Integer, nullable=False, comment="运行记录ID")
    node_id: Mapped[str] = mapped_column(String(64), nullable=False, comment="节点ID（图内唯一）")
    node_name: Mapped[str] = mapped_column(String(128), default="", nullable=False, server_default="", comment="节点名称")
    node_type: Mapped[str] = mapped_column(String(32), nullable=False, comment="节点类型")
    sequence: Mapped[int] = mapped_column(Integer, default=0, nullable=False, server_default="0", comment="启动顺序号")
    status: Mapped[str] = mapped_column(
        String(16), default="running", nullable=False, server_default="running",
        comment="状态 running/succeeded/failed/skipped",
    )
    # ---- 入参 / 出参快照 ----
    inputs: Mapped[Optional[dict[str, Any]]] = mapped_column(JSON, nullable=True, comment="入参快照（上游解析后变量）")
    outputs: Mapped[Optional[dict[str, Any]]] = mapped_column(JSON, nullable=True, comment="出参快照")
    # ---- 深度错误诊断 ----
    error_type: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, comment="错误分类码（VARIABLE_NOT_FOUND 等）")
    error_message: Mapped[Optional[str]] = mapped_column(Text, nullable=True, comment="用户可读的简明错误提示")
    stack_trace: Mapped[Optional[str]] = mapped_column(Text, nullable=True, comment="完整后端异常堆栈")
    error_suggestion: Mapped[Optional[str]] = mapped_column(Text, nullable=True, comment="针对性排错建议")
    error_detail: Mapped[Optional[dict[str, Any]]] = mapped_column(JSON, nullable=True, comment="结构化错误上下文")
    # ---- 性能元数据 ----
    execution_time_ms: Mapped[int] = mapped_column(Integer, default=0, nullable=False, server_default="0", comment="执行耗时(毫秒)")
    prompt_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False, server_default="0", comment="输入 Token")
    completion_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False, server_default="0", comment="输出 Token")
    total_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False, server_default="0", comment="总 Token")
    retry_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False, server_default="0", comment="重试次数")
    execution_metadata: Mapped[Optional[dict[str, Any]]] = mapped_column(JSON, nullable=True, comment="执行元数据（分支/模型等）")
    step_logs: Mapped[Optional[list[dict[str, Any]]]] = mapped_column(JSON, nullable=True, comment="节点内打点日志")

    started_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True, comment="开始时间")
    finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True, comment="结束时间")
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False, comment="创建时间"
    )

    def __repr__(self) -> str:  # pragma: no cover
        return f"<WfNodeExecutionLog id={self.id} run={self.run_id} node={self.node_id!r} status={self.status!r}>"


class WfNodeExecution(Base):
    """节点级执行记录（一次运行中每个节点的生命周期快照）。"""

    __tablename__ = "wf_node_executions"
    __table_args__ = (Index("ix_wf_node_executions_tenant_run", "tenant_id", "run_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True, comment="主键")
    tenant_id: Mapped[int] = mapped_column(Integer, nullable=False, comment="租户ID")
    run_id: Mapped[int] = mapped_column(Integer, nullable=False, comment="运行记录ID")
    node_id: Mapped[str] = mapped_column(String(64), nullable=False, comment="节点ID（图内唯一）")
    node_type: Mapped[str] = mapped_column(String(32), nullable=False, comment="节点类型")
    title: Mapped[str] = mapped_column(String(128), default="", nullable=False, server_default="", comment="节点标题")
    sequence: Mapped[int] = mapped_column(Integer, default=0, nullable=False, server_default="0", comment="启动顺序号")
    status: Mapped[str] = mapped_column(
        String(16), default="running", nullable=False, server_default="running",
        comment="状态 running/succeeded/failed/skipped",
    )
    inputs: Mapped[Optional[dict[str, Any]]] = mapped_column(JSON, nullable=True, comment="节点输入快照")
    outputs: Mapped[Optional[dict[str, Any]]] = mapped_column(JSON, nullable=True, comment="节点输出快照")
    error_message: Mapped[Optional[str]] = mapped_column(Text, nullable=True, comment="失败原因")
    elapsed_time: Mapped[float] = mapped_column(Float, default=0.0, nullable=False, server_default="0", comment="耗时(秒)")
    prompt_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False, server_default="0", comment="输入 Token")
    completion_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False, server_default="0", comment="输出 Token")
    total_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False, server_default="0", comment="总 Token")
    execution_metadata: Mapped[Optional[dict[str, Any]]] = mapped_column(JSON, nullable=True, comment="执行元数据（分支/模型等）")

    started_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True, comment="开始时间")
    finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True, comment="结束时间")
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False, comment="创建时间"
    )

    def __repr__(self) -> str:  # pragma: no cover
        return f"<WfNodeExecution id={self.id} run={self.run_id} node={self.node_id!r} status={self.status!r}>"


class WfAppMessageVote(Base):
    """公开回答的点赞/点踩反馈。"""

    __tablename__ = "wf_app_message_votes"
    __table_args__ = (
        UniqueConstraint("app_id", "record_id", "client_key", name="uq_wf_app_vote_client"),
        Index("ix_wf_app_votes_app_created", "app_id", "created_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True, comment="主键")
    tenant_id: Mapped[int] = mapped_column(Integer, nullable=False, comment="租户 ID")
    app_id: Mapped[int] = mapped_column(Integer, nullable=False, comment="应用 ID")
    record_id: Mapped[str] = mapped_column(String(64), nullable=False, comment="回答记录 ID")
    vote: Mapped[str] = mapped_column(String(8), nullable=False, comment="like/dislike")
    reason: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="", comment="原因")
    client_key: Mapped[str] = mapped_column(
        String(64), nullable=False, default="", server_default="", comment="客户端标识（IP）"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False, comment="创建时间"
    )
