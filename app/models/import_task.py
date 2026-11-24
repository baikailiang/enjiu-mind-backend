"""
知识文档导入任务 ORM 模型。
"""
import json
from datetime import datetime
from typing import Optional

from sqlalchemy import BigInteger, DateTime, Integer, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base_class import Base

# 导入任务状态
IMPORT_STATUS_PENDING = "pending"
IMPORT_STATUS_PROCESSING = "processing"
IMPORT_STATUS_SUCCESS = "success"
IMPORT_STATUS_FAILED = "failed"

# 未结束的状态，前端统一展示为「导入中」
IMPORT_STATUS_UNFINISHED = (IMPORT_STATUS_PENDING, IMPORT_STATUS_PROCESSING)

# 导入任务处理阶段：与生命周期 status 分开，便于展示真实处理进度
IMPORT_STAGE_QUEUED = "queued"
IMPORT_STAGE_PARSING = "parsing"
IMPORT_STAGE_OCR = "ocr"
IMPORT_STAGE_TRANSCRIBING = "transcribing"
IMPORT_STAGE_EXTRACTING_FRAMES = "extracting_frames"
IMPORT_STAGE_UNDERSTANDING_IMAGES = "understanding_images"
IMPORT_STAGE_CHUNKING = "chunking"
IMPORT_STAGE_EMBEDDING = "embedding"
IMPORT_STAGE_INDEXING = "indexing"
# 内容总结与知识点提炼：向量化之后的可选后置阶段（服务端开关控制）
IMPORT_STAGE_SUMMARIZING = "summarizing"
# 知识图谱抽取：向量化之后的可选后置阶段（enable_kg 开启才有）
IMPORT_STAGE_GRAPH_BUILDING = "graph_building"
IMPORT_STAGE_SUCCESS = "success"
IMPORT_STAGE_FAILED = "failed"

# 任务类型：document=普通导入；reindex=按知识库重建索引（用当前向量模型重新向量化）
TASK_TYPE_DOCUMENT = "document"
TASK_TYPE_REINDEX = "reindex"


class KnowledgeImportTask(Base):
    """一次文档导入对应一条任务记录，异步解析完成后回写状态。"""

    __tablename__ = "knowledge_import_tasks"

    id: Mapped[int] = mapped_column(
        Integer, primary_key=True, autoincrement=True, comment="主键"
    )
    task_id: Mapped[str] = mapped_column(
        String(32), nullable=False, unique=True, index=True, comment="任务标识"
    )
    batch_id: Mapped[str] = mapped_column(
        String(32), nullable=False, index=True, comment="批次标识（同一次提交共用）"
    )
    kb_id: Mapped[int] = mapped_column(
        Integer, nullable=False, index=True, comment="所属知识库 ID"
    )
    filename: Mapped[str] = mapped_column(
        String(255), nullable=False, comment="原始文件名"
    )
    file_size: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, comment="文件大小（字节）"
    )
    # 原文件内容的 SHA-256：同一知识库重复上传相同内容时直接跳过，
    # 避免重复向量化与重复消耗概览 / 图谱 Token。存量数据为空。
    content_hash: Mapped[Optional[str]] = mapped_column(
        String(64), nullable=True, index=True, comment="原文件 SHA-256（导入去重）"
    )
    source_path: Mapped[str] = mapped_column(
        String(512), nullable=False, default="", comment="上传文件落盘路径"
    )
    output_dir: Mapped[str] = mapped_column(
        String(512), nullable=False, default="", comment="解析输出目录"
    )
    config: Mapped[str] = mapped_column(
        Text, nullable=False, comment="解析与索引配置（JSON 字符串）"
    )
    url_source_id: Mapped[Optional[int]] = mapped_column(
        Integer, nullable=True, index=True, comment="关联的 URL 来源 ID"
    )
    source_url: Mapped[Optional[str]] = mapped_column(
        String(2048), nullable=True, comment="页面原始 URL"
    )
    canonical_url: Mapped[Optional[str]] = mapped_column(
        String(2048), nullable=True, comment="页面规范化 URL"
    )
    parent_task_id: Mapped[Optional[str]] = mapped_column(
        String(32), nullable=True, index=True, comment="父任务标识"
    )
    folder_id: Mapped[Optional[int]] = mapped_column(
        Integer, nullable=True, index=True, comment="目录文件夹；空表示根目录"
    )
    sort_order: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, comment="目录内排序"
    )
    task_type: Mapped[str] = mapped_column(
        String(32), nullable=False, default="document", comment="任务类型"
    )
    status: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default=IMPORT_STATUS_PENDING,
        index=True,
        comment="任务状态：pending/processing/success/failed",
    )
    current_stage: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default=IMPORT_STAGE_QUEUED,
        comment="当前处理阶段",
    )
    progress: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        comment="处理进度百分比",
    )
    stage_message: Mapped[Optional[str]] = mapped_column(
        String(255), nullable=True, comment="当前阶段说明"
    )
    error_message: Mapped[Optional[str]] = mapped_column(
        Text, nullable=True, comment="失败原因"
    )
    worker_id: Mapped[Optional[str]] = mapped_column(
        String(128), nullable=True, comment="最近一次领取任务的 worker 标识"
    )
    attempt_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, comment="被投递执行的次数"
    )
    markdown_path: Mapped[Optional[str]] = mapped_column(
        String(512), nullable=True, comment="解析产出的 Markdown 路径"
    )
    image_paths_json: Mapped[str] = mapped_column(
        "image_paths", Text, nullable=False, comment="解析产出的图片路径列表（JSON 数组）"
    )
    result_json: Mapped[Optional[str]] = mapped_column(
        Text,
        nullable=True,
        comment="任务结果详情（JSON）：分块/向量数量、各阶段使用的模型",
    )
    # LLM 生成的内容摘要与核心知识点（可选后置任务产物）。Nullable：
    # 生成失败 / 未开启 / 历史旧数据都为 NULL，读取方一律按「未生成」处理
    summary: Mapped[Optional[str]] = mapped_column(
        Text,
        nullable=True,
        comment="LLM 生成的内容摘要（Markdown，可空）",
    )
    key_points_json: Mapped[Optional[str]] = mapped_column(
        "key_points",
        Text,
        nullable=True,
        comment="LLM 提炼的核心知识点（JSON 字符串数组，可空）",
    )
    # ── 多租户权限标签（可空，回填脚本补默认）。任务的可见性跟随所属知识库，
    # 这里冗余两列是为了文档管理与向量 / 图谱打标不需要回表 join
    tenant_id: Mapped[Optional[int]] = mapped_column(
        Integer, nullable=True, index=True, comment="所属租户；空表示默认租户"
    )
    owner_id: Mapped[Optional[int]] = mapped_column(
        Integer, nullable=True, index=True, comment="上传人（个人私有标记）"
    )
    # 原文档存储适配器标签（可空 = 存量旧数据，读取侧回落 source_path 绝对路径）。
    # storage_key 是统一对象键（tenants/{tid}/knowledge_bases/{kb}/documents/...），
    # local 与 minio 驱动共用同一套 key
    storage_key: Mapped[Optional[str]] = mapped_column(
        String(512), nullable=True, comment="存储对象键；空表示存量本地路径数据"
    )
    storage_driver: Mapped[Optional[str]] = mapped_column(
        String(16), nullable=True, comment="写入时的存储驱动：local/minio"
    )
    # 上传时选择的范围与可见性（可空：未选时跟随所属知识库的设置）
    scope_type: Mapped[Optional[str]] = mapped_column(
        String(32), nullable=True, comment="范围类型；空表示跟随知识库"
    )
    scope_id: Mapped[Optional[int]] = mapped_column(
        Integer, nullable=True, comment="范围组织 ID"
    )
    visibility: Mapped[Optional[str]] = mapped_column(
        String(16), nullable=True, comment="可见性；空表示跟随知识库"
    )

    started_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime, nullable=True, comment="开始处理时间"
    )
    finished_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime, nullable=True, comment="结束时间（成功或失败）"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False, comment="创建时间"
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime,
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
        comment="更新时间",
    )

    @property
    def image_paths(self) -> list[str]:
        """把 JSON 字符串列反序列化成路径列表，供响应模型直接读取。"""
        try:
            data = json.loads(self.image_paths_json or "[]")
        except (TypeError, ValueError):
            return []
        return [str(p) for p in data] if isinstance(data, list) else []

    @property
    def result(self) -> Optional[dict]:
        """结果详情的反序列化；脏数据当「没有详情」处理，不让响应挂掉。"""
        try:
            data = json.loads(self.result_json) if self.result_json else None
        except (TypeError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    @property
    def key_points_structured(self) -> list[dict]:
        """结构化知识点列表：[{topic, core_concept, details}]。

        列里存的是新格式的对象数组；历史数据可能是旧格式（纯字符串数组），
        映射成 {topic: 原文} 兜底，展示层不至于空屏。脏数据一律当没有。
        """
        try:
            data = json.loads(self.key_points_json or "[]")
        except (TypeError, ValueError):
            return []
        if not isinstance(data, list):
            return []
        points: list[dict] = []
        for item in data:
            if isinstance(item, dict):
                topic = str(item.get("topic") or "").strip()
                core = str(item.get("core_concept") or "").strip()
                details_raw = item.get("details")
                details = (
                    [str(d).strip() for d in details_raw if str(d).strip()]
                    if isinstance(details_raw, list)
                    else []
                )
                if topic or core:
                    points.append({"topic": topic, "core_concept": core, "details": details})
            elif isinstance(item, str) and item.strip():
                points.append({"topic": item.strip(), "core_concept": "", "details": []})
        return points

    @property
    def key_points(self) -> list[str]:
        """知识点的扁平字符串形式（简单列表展示用）。

        新格式（对象数组）拍平成「主题：核心概念——首条论据」一行；
        旧格式（字符串数组）原样返回。
        """
        lines: list[str] = []
        for point in self.key_points_structured:
            if not point["core_concept"]:
                lines.append(point["topic"])
                continue
            line = f"{point['topic']}：{point['core_concept']}"
            if point["details"]:
                line = f"{line}——{point['details'][0]}"
            lines.append(line)
        return lines

    def __repr__(self) -> str:
        return (
            f"<KnowledgeImportTask task_id={self.task_id!r} "
            f"filename={self.filename!r} status={self.status!r}>"
        )
