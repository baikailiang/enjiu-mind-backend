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


class WorkflowAppBrief(BaseModel):
    """工作流的「发布部署」摘要。

    发布即上线：工作流一旦发布，就有一条 1:1 的应用记录（分享/访问/外观配置都在
    那张表里）。这里只带列表和卡片需要的最小字段，避免前端为了一个入口再拉一次
    `/apps` 列表。
    """

    id: int
    slug: str
    version: int
    is_enabled: bool
    has_token: bool


class WorkflowSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    description: str
    icon: str
    version: int
    is_published: bool
    has_unpublished_changes: bool = False
    published_at: Optional[datetime] = None
    created_at: datetime
    updated_at: datetime
    # 未发布时为空；发布后由后端在列表/详情里一次查询补齐
    app: Optional[WorkflowAppBrief] = None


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
    #: 乐观并发校验：发布时带上当前草稿 revision / 已发布版本，避免旧页面或双击
    #: 把过期的草稿发布成新版本。不传时保持旧客户端兼容。
    expected_revision: Optional[int] = Field(default=None, ge=0)
    expected_version: Optional[int] = Field(default=None, ge=0)


# ---------- 运行 ----------
class WorkflowInputAssetOut(BaseModel):
    """上传成功后的资产描述。运行输入里直接传这个对象（或其中的 ref）即可。"""

    asset_id: int
    kind: Literal["document", "image"]
    name: str
    content_type: str
    size: int
    ref: str
    content_url: str
    expires_at: datetime


# ---------- AI 编排 ----------
class CopilotSessionCreate(BaseModel):
    #: 不设 min_length：空串交给服务层统一判 COPILOT_PROMPT_EMPTY，
    #: 避免 ""（Pydantic 422）与 "   "（业务 400）两套状态码（真机缺陷 DEFECT-03）
    prompt: str = Field(max_length=4000)
    client_session_id: Optional[str] = Field(default=None, max_length=64)
    #: create=新建草稿；edit=修改已有工作流（P1/P2）
    mode: Literal["create", "edit"] = "create"
    workflow_id: Optional[int] = Field(default=None, ge=1)
    #: P2 节点级修改：只改这个节点
    scope_node_id: Optional[str] = Field(default=None, max_length=64)


class CopilotSessionOut(BaseModel):
    # model_name 是有意的业务字段，显式允许 model_ 前缀，避免 Pydantic 启动告警
    model_config = ConfigDict(from_attributes=True, protected_namespaces=())

    id: int
    workflow_id: int
    status: str
    mode: str = "create"
    scope_node_id: Optional[str] = None
    prompt: str
    node_count: int = 0
    edge_count: int = 0
    turn_no: int = 0
    last_seq: int = 0
    model_name: Optional[str] = None
    error_code: Optional[str] = None
    error_message: Optional[str] = None
    created_at: datetime
    finished_at: Optional[datetime] = None


class CopilotMessageOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    role: str
    content: str
    turn_no: int = 0
    created_at: datetime


class CopilotTurnOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    turn_no: int
    prompt: str
    after_revision: Optional[int] = None
    status: str
    created_at: datetime


class CopilotSessionDetail(CopilotSessionOut):
    #: 预览中的完整图（P1 编辑 / P2 多轮）
    working_graph: Optional[dict[str, Any]] = None
    messages: list[CopilotMessageOut] = Field(default_factory=list)
    #: 已应用的轮次（P2 分轮撤销）
    turns: list[CopilotTurnOut] = Field(default_factory=list)
    #: 本轮暂停等待用户补充的信息（刷新后仍能展示问题与选项）
    clarification: Optional[dict[str, Any]] = None


class CopilotMessageCreate(BaseModel):
    #: 同 CopilotSessionCreate：空串统一由服务层判 COPILOT_PROMPT_EMPTY
    prompt: str = Field(max_length=4000)
    scope_node_id: Optional[str] = Field(default=None, max_length=64)


class CopilotApplyRequest(BaseModel):
    #: 可选：前端确认自己预览的是这一版
    expected_revision: Optional[int] = Field(default=None, ge=0)


class RunCreate(BaseModel):
    inputs: dict[str, Any] = Field(default_factory=dict)
    source: Literal["draft", "published"] = "published"


class RunSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    workflow_id: int
    workflow_version_id: Optional[int] = None
    status: str
    trigger: str
    source: str
    elapsed_time: float
    total_tokens: int
    error_message: Optional[str] = None
    error_node_id: Optional[str] = None
    error_code: Optional[str] = None
    #: 触发人。列表/详情都返回，便于协作排查；实际正文权限另由 payload_visible 控制。
    created_by: int
    #: 当前查看者能否看到运行正文（inputs/outputs/节点正文/日志）。
    payload_visible: bool = True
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
    # 节点级错误码 / 建议 / 上下文：从诊断表 wf_node_execution_logs 合并而来。
    # 过去运行详情只有 error_message，多节点失败时用户拿不到错误码与排错建议，
    # 而单节点试跑是有的（缺陷 Q4）。
    error_code: Optional[str] = None
    error_suggestion: Optional[str] = None
    error_detail: Optional[dict[str, Any]] = None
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


class MaxKBMigrationOptions(BaseModel):
    include_globals: Optional[list[str]] = Field(
        default=None, description="只保留这些 MaxKB 全局变量；不传则保留全部非系统变量"
    )
    tool_overrides: dict[str, Any] = Field(
        default_factory=dict,
        description="按工具节点 ID/名称补充函数参数，例如 {node_id: {args: {postIds: '{{#start-node.rpId#}}'}}}",
    )


class MaxKBMigrationRequest(BaseModel):
    snapshot: dict[str, Any] = Field(description="MaxKB 应用 JSON 快照（只读，不会回写 MaxKB）")
    options: MaxKBMigrationOptions = Field(default_factory=MaxKBMigrationOptions)


class MaxKBMigrationImportRequest(MaxKBMigrationRequest):
    name: Optional[str] = Field(default=None, max_length=128)
    description: Optional[str] = Field(default=None, max_length=512)
    icon: Optional[str] = Field(default=None, max_length=32)


class MaxKBMigrationIssueOut(BaseModel):
    level: str
    code: str
    message: str
    node_id: str = ""


class MaxKBMigrationPreviewOut(BaseModel):
    name: str
    description: str
    icon: str
    graph_dsl: dict[str, Any]
    issues: list[MaxKBMigrationIssueOut] = Field(default_factory=list)
    summary: dict[str, Any] = Field(default_factory=dict)


class MaxKBFetchRequest(BaseModel):
    app_url: str = Field(min_length=8, description="MaxKB 应用工作流页面链接")
    base_url: Optional[str] = Field(default=None, description="MaxKB 站点地址；默认取服务端配置")
    token: Optional[str] = Field(default=None, description="MaxKB 只读 token；与账号密码二选一")
    username: Optional[str] = Field(default=None, description="MaxKB 账号（只读登录用，不落库）")
    password: Optional[str] = Field(default=None, description="MaxKB 密码（只读登录用，不落库）")


class MaxKBFetchOut(BaseModel):
    app_id: str
    name: str
    snapshot: dict[str, Any]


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
