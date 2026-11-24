"""
知识文档导入任务相关 Pydantic Schema。
"""
import re
from datetime import datetime
from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, field_validator

ImportTaskStatus = Literal["pending", "processing", "success", "failed"]
ImportTaskStage = Literal[
    "queued",
    "parsing",
    "ocr",
    "transcribing",
    "extracting_frames",
    "understanding_images",
    "chunking",
    "embedding",
    "indexing",
    "summarizing",
    "graph_building",
    "success",
    "failed",
]


_EXCEPTION_PREFIX_RE = re.compile(r"^[A-Za-z_][\w.]*(?:Error|Exception):\s*")
# 历史任务可能把 Python 内部错误原文落进了 error_message（如
# "name 'vlm_record' is not defined"）。这类信息对用户没有可操作性，
# 响应前统一换成可操作的提示，真实原因只留在后端日志里。
_INTERNAL_ERROR_RE = re.compile(
    r"name '.+' is not defined"
    r"|local variable '.+' referenced before assignment"
    r"|object has no attribute"
    r"|object is not subscriptable"
    r"|object is not callable"
    r"|unsupported operand type"
    r"|takes \d+ positional arguments? but \d+ (?:was|were) given"
    r"|missing \d+ required positional arguments?"
    r"|list index out of range"
)
_FRIENDLY_INTERNAL_ERROR = (
    "文件处理失败：处理过程中出现内部错误，请重新导入；若仍失败，请联系管理员。"
)


def _sanitize_error_message(value: Optional[str]) -> Optional[str]:
    if not value:
        return value
    text = _EXCEPTION_PREFIX_RE.sub("", value).strip() or value
    if _INTERNAL_ERROR_RE.search(text):
        return _FRIENDLY_INTERNAL_ERROR
    return text


# 图库异常可能带出服务器地址、Cypher 和驱动堆栈；只允许在后台日志里出现。
_GRAPH_INTERNAL_ERROR_RE = re.compile(
    r"GraphError|Cypher 执行失败|Neo4j|IPv4Address|ResolvedIPv4Address"
    r"|defunct connection|bolt://|neo4j://|Traceback \(most recent call last\)"
    r"|File \"[^\"]+\", line \d+|\b(?:\d{1,3}\.){3}\d{1,3}\b",
    re.IGNORECASE,
)
_FRIENDLY_GRAPH_ERROR = (
    "知识图谱构建失败：图数据库暂时不可用，请稍后重试；若仍失败，请联系管理员。"
)


def _sanitize_graph_text(value: str) -> str:
    return _FRIENDLY_GRAPH_ERROR if _GRAPH_INTERNAL_ERROR_RE.search(value) else value


def _sanitize_graph_section(value: Any) -> Any:
    if not isinstance(value, dict):
        return value
    section = dict(value)
    if isinstance(section.get("error"), str):
        section["error"] = _sanitize_graph_text(section["error"])
    errors = section.get("errors")
    if isinstance(errors, list):
        cleaned: list[Any] = []
        for item in errors:
            if isinstance(item, str):
                cleaned.append(_sanitize_graph_text(item))
            elif isinstance(item, dict):
                nested = dict(item)
                if isinstance(nested.get("error"), str):
                    nested["error"] = _sanitize_graph_text(nested["error"])
                cleaned.append(nested)
            else:
                cleaned.append(item)
        section["errors"] = cleaned
    return section


def _sanitize_result_graph_errors(value: Optional[dict]) -> Optional[dict]:
    """响应前清理历史任务结果里的图谱内部错误，保留日志中的完整原因。"""
    if not isinstance(value, dict):
        return value
    result = dict(value)
    for key in ("kg", "kg_global"):
        if isinstance(result.get(key), dict):
            result[key] = _sanitize_graph_section(result[key])
    return result


class ImportTask(BaseModel):
    """导入任务响应体。"""

    id: int
    task_id: str
    batch_id: str
    kb_id: int
    filename: str
    file_size: int
    status: ImportTaskStatus
    current_stage: ImportTaskStage
    progress: int
    stage_message: Optional[str]
    error_message: Optional[str]
    attempt_count: int
    markdown_path: Optional[str]
    image_paths: list[str]
    # 任务结果详情（分块/向量数量、使用的模型）；未跑完或旧数据为 None
    result: Optional[dict]
    # LLM 生成的知识概览（后置任务产物）。可空：未生成 / 失败 / 历史旧数据为 None
    summary: Optional[str] = None
    url_source_id: Optional[int]
    source_url: Optional[str]
    canonical_url: Optional[str]
    parent_task_id: Optional[str]
    folder_id: Optional[int] = None
    sort_order: int = 0
    task_type: str
    started_at: Optional[datetime]
    finished_at: Optional[datetime]
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)

    @field_validator("error_message")
    @classmethod
    def _strip_exception_class(cls, value: Optional[str]) -> Optional[str]:
        """历史任务里可能存了 RuntimeError: 前缀 / 程序内部错误，响应前清理。"""
        return _sanitize_error_message(value)

    @field_validator("result")
    @classmethod
    def _strip_graph_internal_errors(cls, value: Optional[dict]) -> Optional[dict]:
        """历史结果里的 Neo4j 地址、Cypher 与堆栈不能回传给用户。"""
        return _sanitize_result_graph_errors(value)


class ImportTaskListResponse(BaseModel):
    """导入任务分页列表响应。"""

    items: list[ImportTask]
    total: int
    page: int
    page_size: int


class SkippedFile(BaseModel):
    """一批上传里被跳过的文件：格式不支持或落盘失败。

    多文件导入时不因为一个文件不合格就让整批失败，被跳过的逐个列在这里，
    前端可以据此提示用户「哪几个没进来、为什么」。
    """

    filename: str
    reason: str


class ImportTaskCreateResponse(BaseModel):
    """提交导入后的响应：任务已创建，解析在后台进行。"""

    message: str
    batch_id: str
    tasks: list[ImportTask]
    url_source_id: Optional[int] = None
    parent_task_id: Optional[str] = None
    progress_url: Optional[str] = None
    # 没能登记成任务的文件（格式不支持 / 落盘失败），全部合格时为空数组
    skipped: list[SkippedFile] = []


class UrlConfigOption(BaseModel):
    """URL 抓取配置项及其真实支持状态。"""

    key: str
    status: Literal["implemented", "partial", "unsupported"]
    value_type: str
    default: Any
    description: str


class UrlConfigOptionsResponse(BaseModel):
    """前端可展示的 URL 高级配置清单。"""

    items: list[UrlConfigOption]


ImportCapabilityStatus = Literal["implemented", "partial", "unimplemented", "unsupported"]


class ImportCapability(BaseModel):
    """知识导入向导可用配置及其适用范围。"""

    key: str
    status: ImportCapabilityStatus
    value_type: str
    default: Any
    applies_to: list[str]
    description: str
    limitations: Optional[str] = None


class ImportCapabilitiesResponse(BaseModel):
    """前端可展示的知识导入能力清单。"""

    items: list[ImportCapability]


class UrlSourceResponse(BaseModel):
    """持久化 URL 来源及最近同步状态。"""

    id: int
    kb_id: int
    root_url: str
    batch_id: Optional[str]
    active_batch_id: Optional[str]
    last_batch_id: Optional[str]
    config: str
    sync_frequency: str
    enabled: bool
    sync_status: str
    last_sync_status: Optional[str]
    last_sync_pages: int
    last_sync_imported: int
    last_sync_failed: int
    last_sync_at: Optional[datetime]
    next_sync_at: Optional[datetime]
    last_error: Optional[str]
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class UrlSourceUpdate(BaseModel):
    """更新 URL 来源配置；未传字段保持不变。"""

    config: Optional[str] = None
    sync_frequency: Optional[Literal["manual", "daily", "weekly", "monthly"]] = None
    root_url: Optional[str] = None


class UrlPageResponse(BaseModel):
    """URL 来源发现的页面及其当前导入任务。"""

    id: int
    source_id: int
    canonical_url: str
    original_url: Optional[str]
    depth: int
    title: Optional[str]
    content_hash: Optional[str]
    status: str
    task_id: Optional[str]
    previous_task_id: Optional[str]
    last_seen_batch_id: Optional[str]
    last_error: Optional[str]
    # 服务端是否还存有该页面当前这份内容的原始 HTML 快照（溯源下载用）。
    # 不在模型上，由页面列表接口按文件是否落盘逐条计算
    has_snapshot: bool = False
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class UrlPageListResponse(BaseModel):
    items: list[UrlPageResponse]
    total: int
    page: int
    page_size: int


class ImportTaskModelUsage(BaseModel):
    """一个处理阶段使用的模型。"""

    purpose: str
    model: str


class ImportTaskPictureText(BaseModel):
    """从解析产物中抽取的配图 OCR / 深度理解内容。"""

    image: Optional[str] = None
    label: str
    text: str


class ImportTaskArtifact(BaseModel):
    """按需生成的后置产物：知识总结 / 知识图解 / 思维导图。

    这几种产物不在解析阶段生成，由用户在结果详情里手动触发，生成一次后落库缓存。
    content 为 Markdown（知识总结）或 Mermaid 源码（知识图解 / 思维导图）。
    """

    status: str
    content: Optional[str] = None
    model: Optional[str] = None
    generated_at: Optional[str] = None
    error: Optional[str] = None


class ImportTaskResultDetail(BaseModel):
    """导入任务的结果详情，任务结束后供前端展示。"""

    task_id: str
    task_type: str
    chunk_count: Optional[int] = None
    vector_count: Optional[int] = None
    models: list[ImportTaskModelUsage] = []
    # 图片产物文件名列表，按序号可通过 images/{index} 接口取内容
    images: list[str] = []
    has_markdown: bool = False
    # 原始文件还在盘上时前端才展示下载入口
    has_source: bool = False
    # 音视频任务的 Markdown 就是转写文本，前端据此选择展示标题
    is_transcript: bool = False
    ocr_items: list[ImportTaskPictureText] = []
    # 解析成功但没能写进向量库时的提示语（正常进库为 None）：
    # 前端据此不要只显示「成功」，要说清「没进向量库、检索不到」
    warning: Optional[str] = None
    # 知识概览（后置任务产物）。可空：历史旧任务 / 未开启 / 生成失败
    summary: Optional[str] = None
    # 结构化核心知识点：[{topic, core_concept, details}]。空列表 = 没有知识点
    # （旧任务 / 模型没给出 / 生成失败），前端只展示概览段落
    key_points_structured: list[dict] = []
    # built / failed / skipped；None 表示还没跑过概览逻辑的旧任务
    summary_status: Optional[str] = None
    summary_error: Optional[str] = None
    # 按需生成的三种产物，键为 summary / diagram / mindmap。
    # 不存在该键 = 还没生成过；前端据此显示「生成」入口
    artifacts: dict[str, ImportTaskArtifact] = {}
    # 切分质量摘要：策略、表格完整率、语义是否真正生效、回落原因等
    chunk_quality: Optional[dict] = None
    # 文档地图状态：building / ready / failed；None 表示还没有地图记录。
    # 问 AI 依赖地图，前端据此判断「生成中/不可用/可提问」。
    map_status: Optional[str] = None
    # 按当前文档地图生成的推荐问题（章节/表格/知识点），没有地图时给通用兜底
    suggested_questions: list[str] = []


class ImportBatchSummary(BaseModel):
    """批次实时进度汇总。"""

    batch_id: str
    kb_id: int
    status: str
    progress: int
    total_tasks: int
    pending_tasks: int
    processing_tasks: int
    success_tasks: int
    failed_tasks: int
    parent_task: Optional[ImportTask]
    error_message: Optional[str]
    created_at: Optional[datetime]
    updated_at: Optional[datetime]

    @field_validator("error_message")
    @classmethod
    def _clean_error_message(cls, value: Optional[str]) -> Optional[str]:
        return _sanitize_error_message(value)
