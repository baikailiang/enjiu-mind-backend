"""工作流发布应用 API schema。"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field


class WorkflowAppInputField(BaseModel):
    name: str
    type: Literal["string", "number", "object", "document", "image"]
    required: bool = False
    default: Any = None
    description: Optional[str] = None


class WorkflowAppStreamNode(BaseModel):
    id: str
    title: str


class WorkflowAppOut(BaseModel):
    id: int
    name: str
    #: 来源工作流的名字：卡片上要写清「这个应用跑的是哪条流程」。
    #: 单独冗余一个字段而不是让前端再查一次：列表页多打一个请求只为拼个名字不值得。
    workflow_name: Optional[str] = None
    description: str
    icon: str
    slug: str
    version: int
    is_enabled: bool
    access_mode: str
    inputs: list[WorkflowAppInputField] = Field(default_factory=list)
    #: 可做真流式输出的最终节点。调用方无需指定 stream_node_id。
    stream_nodes: list[WorkflowAppStreamNode] = Field(default_factory=list)
    #: 分享页/嵌入页展示设置
    prologue: str = ""
    theme_color: str = ""
    logo_url: str = ""
    background_url: str = ""
    user_avatar_url: str = ""
    assistant_avatar_url: str = ""
    disclaimer_text: str = ""
    show_source: bool = True
    show_history: bool = True
    show_reasoning: bool = True
    #: 标题字体颜色（空=跟随主题）
    header_text_color: str = ""
    #: 分享页固定文案语言：zh-CN / en-US
    locale: str = "zh-CN"
    show_user_avatar: bool = True
    show_assistant_avatar: bool = True
    float_icon_url: str = ""
    float_position: dict[str, Any] = Field(
        default_factory=lambda: {
            "side": "right",
            "offsetX": 24,
            "vside": "bottom",
            "offsetY": 24,
        }
    )
    float_draggable: bool = False
    show_execution_detail: bool = False
    guide_image_url: str = ""
    show_guide_image: bool = False
    allow_share_conversation: bool = False
    #: 公开访问控制（只暴露「是否需要口令」，不暴露白名单内容）
    requires_access_code: bool = False
    client_daily_limit: int = 0
    created_at: datetime


class WorkflowAppAdminOut(WorkflowAppOut):
    workflow_id: int
    version_id: int
    created_by: int
    updated_at: datetime
    access_token_prefix: Optional[str] = None
    #: 明文令牌：只有管理员能看到，用于再次复制分享链接 / 嵌入代码
    access_token: Optional[str] = None
    run_as_user_id: Optional[int] = None
    daily_run_limit: int = 0
    #: 公开访问口令明文与白名单（仅管理员）
    access_code: Optional[str] = None
    whitelist_enabled: bool = False
    whitelist: list[str] = Field(default_factory=list)


class WorkflowAppListOut(WorkflowAppOut):
    """列表用：管理员能看到令牌前缀与执行身份，普通成员这些字段为 null。"""

    workflow_id: Optional[int] = None
    version_id: Optional[int] = None
    created_by: Optional[int] = None
    updated_at: Optional[datetime] = None
    access_token_prefix: Optional[str] = None
    #: 明文令牌：列表页打开「分享与接入」时也要能直接看到上次生成的内容
    access_token: Optional[str] = None
    run_as_user_id: Optional[int] = None
    daily_run_limit: int = 0
    access_code: Optional[str] = None
    whitelist_enabled: bool = False
    whitelist: list[str] = Field(default_factory=list)


class WorkflowAppCreate(BaseModel):
    workflow_id: int = Field(ge=1)
    name: Optional[str] = Field(default=None, max_length=128)
    description: Optional[str] = Field(default=None, max_length=2000)
    icon: Optional[str] = Field(default=None, max_length=32)


class WorkflowAppUpdate(BaseModel):
    name: Optional[str] = Field(default=None, max_length=128)
    description: Optional[str] = Field(default=None, max_length=2000)
    icon: Optional[str] = Field(default=None, max_length=32)
    is_enabled: Optional[bool] = None
    #: 公开运行时使用的执行身份
    run_as_user_id: Optional[int] = Field(default=None, ge=1)
    #: 每日运行上限；0 表示不限制
    daily_run_limit: Optional[int] = Field(default=None, ge=0, le=100000)
    #: 把应用固定版本同步到当前最新发布版本
    refresh_version: bool = False
    # ---- 页面展示设置 ----
    prologue: Optional[str] = Field(default=None, max_length=2000)
    theme_color: Optional[str] = Field(default=None, max_length=32)
    logo_url: Optional[str] = Field(default=None, max_length=512)
    background_url: Optional[str] = Field(default=None, max_length=512)
    user_avatar_url: Optional[str] = Field(default=None, max_length=512)
    assistant_avatar_url: Optional[str] = Field(default=None, max_length=512)
    disclaimer_text: Optional[str] = Field(default=None, max_length=1000)
    show_source: Optional[bool] = None
    show_history: Optional[bool] = None
    show_reasoning: Optional[bool] = None
    # ---- 显示设置扩展 ----
    header_text_color: Optional[str] = Field(default=None, max_length=32)
    locale: Optional[Literal["zh-CN", "en-US"]] = None
    show_user_avatar: Optional[bool] = None
    show_assistant_avatar: Optional[bool] = None
    float_icon_url: Optional[str] = Field(default=None, max_length=512)
    float_position: Optional[dict[str, Any]] = None
    float_draggable: Optional[bool] = None
    show_execution_detail: Optional[bool] = None
    guide_image_url: Optional[str] = Field(default=None, max_length=512)
    show_guide_image: Optional[bool] = None
    allow_share_conversation: Optional[bool] = None
    # ---- 访问控制 ----
    access_code: Optional[str] = Field(default=None, max_length=64)
    whitelist_enabled: Optional[bool] = None
    whitelist: Optional[list[str]] = None
    client_daily_limit: Optional[int] = Field(default=None, ge=0, le=100000)


class WorkflowAppRunRequest(BaseModel):
    inputs: dict[str, Any] = Field(default_factory=dict)
    #: 会话记忆：应用内可传一个新的 id 开启新对话；不传则默认同一用户一个会话。
    conversation_id: Optional[str] = Field(default=None, max_length=128)


class WorkflowAppRunResult(BaseModel):
    run_id: int
    status: str
    outputs: dict[str, Any] = Field(default_factory=dict)
    elapsed_time: float = 0.0
    total_tokens: int = 0
    error_code: Optional[str] = None
    error_message: Optional[str] = None
    error_node_id: Optional[str] = None
    created_at: datetime
    #: 公开会话的稳定记录 ID（分享页重新生成用）
    record_id: Optional[str] = None
    #: 知识来源与思考过程（分享页/嵌入页展示）
    knowledge_sources: list[dict[str, Any]] = Field(default_factory=list)
    reasoning_content: str = ""
    #: 执行详情（应用开启「展示执行详情」时返回，仅标题/状态/耗时）
    execution_steps: list[dict[str, Any]] = Field(default_factory=list)


class WorkflowAppTokenOut(BaseModel):
    token: str
    token_prefix: str
    access_mode: str


class WorkflowAppInputAssetOut(BaseModel):
    asset_id: int
    kind: Literal["document", "image"]
    name: str
    content_type: str
    size: int
    ref: str
    expires_at: datetime


class WorkflowAppDingTalkUpdate(BaseModel):
    client_id: str = Field(min_length=1, max_length=128)
    #: 留空表示沿用已保存的密钥；更换 Client ID 时必须填写。
    client_secret: Optional[str] = Field(default=None, max_length=512)
    #: 接收钉钉文本的工作流输入参数；留空时自动选择唯一/常见的文本参数。
    input_field: Optional[str] = Field(default=None, max_length=64)
    #: 接收钉钉图片 / 文件的工作流输入参数；不需要时留空。
    image_field: Optional[str] = Field(default=None, max_length=64)
    document_field: Optional[str] = Field(default=None, max_length=64)
    reply_format: Literal["text", "markdown", "card"] = "text"
    is_enabled: bool = True


class WorkflowAppDingTalkOut(BaseModel):
    configured: bool = False
    is_enabled: bool = False
    client_id: Optional[str] = None
    #: 只返回脱敏值，明文永不回显。
    client_secret_masked: Optional[str] = None
    input_field: Optional[str] = None
    image_field: Optional[str] = None
    document_field: Optional[str] = None
    reply_format: Literal["text", "markdown", "card"] = "text"
    #: not_configured / pending / connecting / connected / error / disabled / offline
    status: str = "not_configured"
    last_error: Optional[str] = None
    last_connected_at: Optional[datetime] = None
    last_message_at: Optional[datetime] = None
    worker_heartbeat_at: Optional[datetime] = None


class WorkflowAppDingTalkTestOut(BaseModel):
    ok: bool
    message: str


class WorkflowAppFeishuUpdate(BaseModel):
    feishu_app_id: str = Field(min_length=1, max_length=128)
    #: 留空表示沿用已保存的密钥；更换 App ID 时必须填写。
    feishu_app_secret: Optional[str] = Field(default=None, max_length=512)
    #: 接收飞书文本的工作流输入参数；留空时自动选择唯一/常见的文本参数。
    input_field: Optional[str] = Field(default=None, max_length=64)
    #: 接收飞书图片 / 文件的工作流输入参数；不需要时留空。
    image_field: Optional[str] = Field(default=None, max_length=64)
    document_field: Optional[str] = Field(default=None, max_length=64)
    reply_format: Literal["text", "markdown", "card"] = "text"
    is_enabled: bool = True


class WorkflowAppFeishuOut(BaseModel):
    configured: bool = False
    is_enabled: bool = False
    feishu_app_id: Optional[str] = None
    #: 只返回脱敏值，明文永不回显。
    feishu_app_secret_masked: Optional[str] = None
    input_field: Optional[str] = None
    image_field: Optional[str] = None
    document_field: Optional[str] = None
    reply_format: Literal["text", "markdown", "card"] = "text"
    #: not_configured / pending / connecting / connected / error / disabled / offline
    status: str = "not_configured"
    last_error: Optional[str] = None
    last_connected_at: Optional[datetime] = None
    last_message_at: Optional[datetime] = None
    worker_heartbeat_at: Optional[datetime] = None


class WorkflowAppFeishuTestOut(BaseModel):
    ok: bool
    message: str


class WorkflowAppCredentialSessionOut(BaseModel):
    session_id: str
    qr_url: str
    #: 会话/二维码过期时间（Unix 秒）。
    expire_at: int


class WorkflowAppCredentialStatusOut(BaseModel):
    #: pending / waiting / success / error
    status: str
    qr_url: Optional[str] = None
    #: 成功时返回一次；钉钉与飞书都使用 client_id/client_secret 两个字段。
    client_id: Optional[str] = None
    client_secret: Optional[str] = None
    error: Optional[str] = None
    #: 平台建议的轮询间隔（秒）。前端按它调整轮询节奏，避免过于频繁被限流。
    interval: Optional[int] = None


class WorkflowAppChannelOut(BaseModel):
    key: str
    name: str
    enabled: bool
    status: str
    detail: str = ""


class WorkflowAppDingTalkMessageOut(BaseModel):
    id: int
    message_id: str
    conversation_id: Optional[str] = None
    sender_nick: Optional[str] = None
    content: str
    run_id: Optional[int] = None
    status: str
    reply_text: Optional[str] = None
    error_message: Optional[str] = None
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class WorkflowAppFeishuMessageOut(BaseModel):
    id: int
    message_id: str
    chat_id: Optional[str] = None
    chat_type: Optional[str] = None
    sender_nick: Optional[str] = None
    content: str
    run_id: Optional[int] = None
    status: str
    reply_text: Optional[str] = None
    error_message: Optional[str] = None
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class WorkflowAppMemoryOut(BaseModel):
    """管理页展示的一条长期记忆（只暴露注入时用到的字段）。"""

    id: str
    content: str
    type: str
    type_label: str
    scope: str = ""
    task_id: str = ""
    entity: str = ""
    confidence: Optional[float] = None
    #: 置信度偏低：注入时会标「待确认」，管理页用同一口径提示
    uncertain: bool = False
    #: 生命周期状态:active/pending/superseded(管理页只返回 active)
    status: str = "active"
    #: 同槽位多条知识类记忆并存且未确认采用哪条
    conflict: bool = False
    revision: int = 1
    source: str = ""
    created_at: Optional[str] = None


class WorkflowAppMemoryUpdate(BaseModel):
    content: str = Field(min_length=1, max_length=2000)


class WorkflowAppAuthRequest(BaseModel):
    code: str = ""


class WorkflowAppVoteRequest(BaseModel):
    vote: str = Field(pattern="^(like|dislike)$")
    reason: str = Field(default="", max_length=500)


class WorkflowAppAssetOut(BaseModel):
    """分享页品牌素材上传结果。"""

    purpose: str
    url: str
    content_type: str
    size: int


class WorkflowAppShareOut(BaseModel):
    """对话分享链接：明文 token 只在生成时返回一次。"""

    share_url: str
    share_token: str
    expires_at: Optional[datetime] = None


class WorkflowAppShareRequest(BaseModel):
    conversation_id: str = Field(min_length=1, max_length=128)
