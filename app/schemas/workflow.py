"""
工作流模块 Pydantic Schema（与 endpoints/workflows.py 配套）。
"""
from datetime import datetime
from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field


# ---------- 工作流 CRUD ----------
class WorkflowCreate(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    description: str = Field(default="", max_length=512)
    icon: str = Field(default="🧩", max_length=32)
    graph_dsl: Optional[dict[str, Any]] = None


class WorkflowUpdate(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=128)
    description: Optional[str] = Field(default=None, max_length=512)
    icon: Optional[str] = Field(default=None, max_length=32)
    graph_dsl: Optional[dict[str, Any]] = None
    # 并发保护：前端回传「我这份草稿基于哪一版」。对不上说明别处已经改过（典型：另一个
    # 标签页/很久没刷新的页面拿着旧内容），后端返回 409 拦下，避免整份覆盖别人的改动。
    # 可选字段：不传即不做校验（老客户端行为不变）。
    expected_revision: Optional[int] = Field(default=None, ge=0)


class WorkflowSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    description: str
    icon: str
    version: int
    is_published: bool
    published_at: Optional[datetime] = None
    created_at: datetime
    updated_at: datetime


class WorkflowDetail(WorkflowSummary):
    graph_dsl: Optional[dict[str, Any]] = None
    published_graph_dsl: Optional[dict[str, Any]] = None
    created_by: int
    # 草稿修订号：保存时原样回传（`expected_revision`），用于发现「别处已改过」
    revision: int = 0


# ---------- 版本 ----------
class VersionNodeBrief(BaseModel):
    """版本快照里的一个节点。

    只带列表展示要用的最小信息 —— 完整配置（代码内容、提示词等）在版本详情里给，
    免得列表接口为每个版本都吐一份完整 DSL。
    """

    id: str
    type: str
    #: 用户在画布上改过的节点名；为空时前端按 type 兜底成「代码执行」这类中文名
    title: str = ""


class WorkflowVersionOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    version: int
    note: str
    created_at: datetime
    created_by: int
    # ---- 内容摘要：列表直接展示，不用点开就能看出「这一版有什么」 ----
    node_count: int = 0
    edge_count: int = 0
    global_variables: list[str] = Field(default_factory=list)
    nodes: list[VersionNodeBrief] = Field(default_factory=list)


class WorkflowVersionDetailOut(WorkflowVersionOut):
    """版本详情：在列表字段之外多带一份完整图快照，供「看节点配置 + 与上一版对比」。"""

    graph_dsl: dict[str, Any] = Field(default_factory=dict)


class PublishRequest(BaseModel):
    note: str = Field(default="", max_length=255)


# ---------- 运行 ----------
class RunCreate(BaseModel):
    inputs: dict[str, Any] = Field(default_factory=dict)
    source: Literal["draft", "published"] = "published"


class RunSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    workflow_id: int
    status: str
    trigger: str
    source: str
    elapsed_time: float
    total_tokens: int
    error_message: Optional[str] = None
    error_node_id: Optional[str] = None
    error_code: Optional[str] = None
    created_at: datetime


class NodeExecutionOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    run_id: int
    node_id: str
    node_type: str
    title: str
    sequence: int
    status: str
    inputs: Optional[dict[str, Any]] = None
    outputs: Optional[dict[str, Any]] = None
    error_message: Optional[str] = None
    elapsed_time: float
    total_tokens: int
    prompt_tokens: int
    completion_tokens: int
    execution_metadata: Optional[dict[str, Any]] = None
    started_at: Optional[datetime] = None
    finished_at: Optional[datetime] = None


class RunDetail(RunSummary):
    inputs: Optional[dict[str, Any]] = None
    outputs: Optional[dict[str, Any]] = None
    node_executions: list[NodeExecutionOut] = Field(default_factory=list)


class NodeExecutionLogOut(BaseModel):
    """节点级排错日志（诊断明细）。"""

    model_config = ConfigDict(from_attributes=True)

    id: int
    run_id: int
    node_id: str
    node_name: str
    node_type: str
    sequence: int
    status: str
    inputs: Optional[dict[str, Any]] = None
    outputs: Optional[dict[str, Any]] = None
    error_type: Optional[str] = None
    error_message: Optional[str] = None
    stack_trace: Optional[str] = None
    error_suggestion: Optional[str] = None
    error_detail: Optional[dict[str, Any]] = None
    execution_time_ms: int
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    retry_count: int
    execution_metadata: Optional[dict[str, Any]] = None
    step_logs: Optional[list[dict[str, Any]]] = None
    started_at: Optional[datetime] = None
    finished_at: Optional[datetime] = None


class NodeTestRequest(BaseModel):
    node_type: str
    data: dict[str, Any] = Field(default_factory=dict)
    inputs: dict[str, Any] = Field(default_factory=dict)
    # 图的 features 段（当前承载 features.global_variables）。试跑是「临时造一张单节点图」
    # 跑的，不带这份声明的话：赋值节点必然报「目标变量未声明」，引用 {{#_global.x#}} 的
    # 节点也会报「变量引用不存在」—— 而这两件事在整图运行里都是正常的。
    # 可选字段：老客户端不传即空字典，行为与改动前一致。
    features: dict[str, Any] = Field(default_factory=dict)


class NodeTestResult(BaseModel):
    status: Literal["succeeded", "failed"]
    outputs: dict[str, Any] = Field(default_factory=dict)
    metadata: dict[str, Any] = Field(default_factory=dict)
    elapsed_time: float = 0.0
    total_tokens: int = 0
    error: Optional[str] = None
    error_code: Optional[str] = None
    error_suggestion: Optional[str] = None


# ---------- DSL 导入 ----------
class DSLImportRequest(BaseModel):
    dsl: str = Field(min_length=1, description="YAML 或 JSON 字符串")
    name: Optional[str] = Field(default=None, max_length=128, description="覆盖 DSL 内的名称")


# ---------- 租户 ----------
class TenantInfo(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    code: str
    role: str


class TenantMemberOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    user_id: int
    username: str
    role: str
    created_at: datetime


class TenantMemberAdd(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    role: Literal["admin", "member"] = "member"


class VariableSource(BaseModel):
    node_id: str
    title: str
    type: str
    variables: list[dict[str, str]]
