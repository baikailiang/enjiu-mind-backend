"""
知识文档导入任务服务层。

导入接口只负责落库并把 task_id 投递到 Celery，真正的解析由 worker 进程执行。
解析成功后还会多走一步向量化（分块 -> bge-m3 -> Milvus）：
音频见 `_index_audio_segments`，视频（文案 + 画面描述）见 `_index_video_segments`，
文档与图片 OCR 见 `_index_document`。

任务领取采用条件 UPDATE：
- 允许从 `processing` 重新领取，因为 worker 被杀时 Celery 会重投同一条消息，
  这正是「僵尸 processing」的恢复路径；
- 用 `attempt_count` 上限兜住崩溃循环（例如某个文件必定把 worker 打挂）。
"""
import json
import logging
import re
import shutil
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Callable, Optional

from celery.exceptions import SoftTimeLimitExceeded
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.core.config import settings
from app.db.session import SessionLocal
from app.models.ai_model import MODEL_TYPE_VLM, AiModel
from app.models.import_task import (
    IMPORT_STAGE_CHUNKING,
    IMPORT_STAGE_EMBEDDING,
    IMPORT_STAGE_FAILED,
    IMPORT_STAGE_GRAPH_BUILDING,
    IMPORT_STAGE_INDEXING,
    IMPORT_STAGE_OCR,
    IMPORT_STAGE_PARSING,
    IMPORT_STAGE_SUCCESS,
    IMPORT_STAGE_SUMMARIZING,
    IMPORT_STAGE_TRANSCRIBING,
    IMPORT_STAGE_UNDERSTANDING_IMAGES,
    IMPORT_STATUS_FAILED,
    IMPORT_STATUS_PENDING,
    IMPORT_STATUS_PROCESSING,
    IMPORT_STATUS_SUCCESS,
    IMPORT_STATUS_UNFINISHED,
    KnowledgeImportTask,
    TASK_TYPE_REINDEX,
)
from app.models.url_source import UrlPage, UrlSource

from app.services import ai_model_service, embedding_client, milvus_client, parsed_store
from app.services.embedding_client import EmbeddingConfig

if TYPE_CHECKING:  # 只为类型标注，运行时不 import docling
    from app.services.document_parser import ParseResult

log = logging.getLogger(__name__)

# 领取结果 / 执行结果标识，仅用于日志与测试断言
CLAIM_OK = "claimed"
CLAIM_NOT_FOUND = "not_found"
CLAIM_ALREADY_FINISHED = "already_finished"
CLAIM_ATTEMPTS_EXHAUSTED = "attempts_exhausted"
RESULT_SUCCESS = "success"
RESULT_FAILED = "failed"
RESULT_TIMEOUT = "timeout"


def update_progress(
    db: Session,
    task: KnowledgeImportTask,
    *,
    stage: str,
    progress: int,
    message: Optional[str] = None,
) -> None:
    """回写任务当前阶段；阶段字段不改变生命周期 status。"""
    task.current_stage = stage
    task.progress = max(0, min(100, progress))
    task.stage_message = message
    db.commit()


def _progress_callback(
    db: Session, task: KnowledgeImportTask
) -> Callable[[str, int, str], None]:
    """给索引器传递统一的阶段回写回调。"""
    def report(stage: str, progress: int, message: str) -> None:
        update_progress(db, task, stage=stage, progress=progress, message=message)

    return report


def create_task(
    db: Session,
    *,
    kb_id: int,
    batch_id: str,
    task_id: str,
    filename: str,
    file_size: int,
    source_path: str | Path,
    output_dir: str | Path,
    config: str,
    url_source_id: Optional[int] = None,
    source_url: Optional[str] = None,
    canonical_url: Optional[str] = None,
    parent_task_id: Optional[str] = None,
    task_type: str = "document",
    tenant_id: Optional[int] = None,
    owner_id: Optional[int] = None,
    scope_type: Optional[str] = None,
    scope_id: Optional[int] = None,
    visibility: Optional[str] = None,
    storage_key: Optional[str] = None,
    storage_driver: Optional[str] = None,
    content_hash: Optional[str] = None,
    folder_id: Optional[int] = None,
) -> KnowledgeImportTask:
    """登记一条待处理的导入任务（不提交事务，由调用方统一 commit）。

    权限标签（tenant/owner/scope/visibility）与存储标签（storage_key/driver）
    均可选：不传时按旧行为落 NULL，由读取侧兜底。

    `source_path` / `output_dir` 传**字符串**：新任务传对象存储 key（`parsed/...`），
    存量/测试传本地路径。一律 `str()` 化，绝不反向 `Path()` 解析（Windows 会引入反斜杠）。
    """
    task = KnowledgeImportTask(
        task_id=task_id,
        batch_id=batch_id,
        kb_id=kb_id,
        filename=filename,
        file_size=file_size,
        content_hash=content_hash,
        source_path=str(source_path),
        output_dir=str(output_dir),
        config=config,
        url_source_id=url_source_id,
        source_url=source_url,
        canonical_url=canonical_url,
        parent_task_id=parent_task_id,
        task_type=task_type,
        status=IMPORT_STATUS_PENDING,
        image_paths_json="[]",
        attempt_count=0,
        tenant_id=tenant_id,
        owner_id=owner_id,
        scope_type=scope_type,
        scope_id=scope_id,
        visibility=visibility,
        storage_key=storage_key,
        storage_driver=storage_driver,
        folder_id=folder_id,
    )
    db.add(task)
    # 上传/采集/重建文档都是知识库的实际更新：同步刷新 knowledge_bases.updated_at，
    # 列表的「最近更新」和按更新时间排序才能反映今天刚导入过文档的库。
    from app.models.knowledge import KnowledgeBase as _KnowledgeBase

    kb = db.get(_KnowledgeBase, kb_id)
    if kb is not None:
        kb.updated_at = datetime.now()
    return task


def get_url_parent_task(
    db: Session,
    *,
    source_id: int,
    batch_id: str,
) -> Optional[KnowledgeImportTask]:
    """按来源和批次查找 URL 父任务。"""
    return db.scalar(
        select(KnowledgeImportTask).where(
            KnowledgeImportTask.url_source_id == source_id,
            KnowledgeImportTask.batch_id == batch_id,
            KnowledgeImportTask.task_type == "url_source",
        )
    )


def create_url_parent_task(
    db: Session,
    source: UrlSource,
    *,
    batch_id: str,
) -> KnowledgeImportTask:
    """在同一事务中登记 URL 批次和父任务，不提交事务。"""
    if source.active_batch_id and source.active_batch_id != batch_id:
        raise ValueError("该 URL 来源已有同步任务正在运行")
    existing = get_url_parent_task(db, source_id=source.id, batch_id=batch_id)
    if existing is not None:
        return existing

    parent_task_id = uuid.uuid4().hex
    # 父任务只是个占位（没有实体文件），目录也用对象 key 表示，与子任务同构
    parent_dir = parsed_store.url_parent_prefix(source.id, parent_task_id)
    # 权限标签跟随知识库（URL 来源自身没有范围概念）；owner 不标，
    # 读取侧按「跟随库可见性」处理
    from app.models.knowledge import KnowledgeBase as _KB

    kb_row = db.get(_KB, source.kb_id)
    parent = create_task(
        db,
        kb_id=source.kb_id,
        batch_id=batch_id,
        task_id=parent_task_id,
        filename=f"URL: {source.root_url}"[:255],
        file_size=0,
        source_path=f"{parent_dir}/source.url",
        output_dir=parent_dir,
        config=source.config,
        url_source_id=source.id,
        source_url=source.root_url,
        canonical_url=source.root_url,
        task_type="url_source",
        tenant_id=getattr(kb_row, "tenant_id", None) if kb_row is not None else None,
        scope_type=getattr(kb_row, "scope_type", None) if kb_row is not None else None,
        scope_id=getattr(kb_row, "scope_id", None) if kb_row is not None else None,
        visibility=getattr(kb_row, "visibility", None) if kb_row is not None else None,
    )
    source.batch_id = batch_id
    source.active_batch_id = batch_id
    source.last_batch_id = batch_id
    source.sync_status = "queued"
    source.last_error = None
    parent.stage_message = "等待抓取任务启动"
    return parent


def fail_url_batch(
    db: Session,
    *,
    source_id: int,
    batch_id: str,
    message: str,
) -> None:
    """将 URL 批次置为失败；只允许当前 active 批次修改来源。"""
    source = db.scalar(select(UrlSource).where(UrlSource.id == source_id))
    if source is None:
        return
    parent = get_url_parent_task(db, source_id=source_id, batch_id=batch_id)
    if parent is not None and parent.status not in {
        IMPORT_STATUS_SUCCESS,
        IMPORT_STATUS_FAILED,
    }:
        parent.status = IMPORT_STATUS_FAILED
        parent.current_stage = IMPORT_STAGE_FAILED
        parent.progress = 100
        parent.stage_message = "URL 任务投递失败"
        parent.error_message = message[:2000]
        parent.finished_at = datetime.now()
    if source.active_batch_id == batch_id:
        source.active_batch_id = None
        source.sync_status = "failed"
        source.last_sync_status = "failed"
        source.last_error = message[:2000]
    db.commit()


def list_by_kb(
    db: Session,
    kb_id: int,
    *,
    page: int = 1,
    page_size: int = 10,
    batch_id: Optional[str] = None,
    url_source_id: Optional[int] = None,
    status: Optional[str] = None,
    include_parent: bool = True,
    extra_conditions: Optional[list] = None,
) -> tuple[list[KnowledgeImportTask], int]:
    """按知识库分页查询任务，并支持批次/来源/状态过滤。"""
    filters = [KnowledgeImportTask.kb_id == kb_id]
    for condition in extra_conditions or []:
        filters.append(condition)
    if batch_id:
        filters.append(KnowledgeImportTask.batch_id == batch_id)
    if url_source_id is not None:
        filters.append(KnowledgeImportTask.url_source_id == url_source_id)
    if status:
        filters.append(KnowledgeImportTask.status == status)
    if not include_parent:
        filters.append(KnowledgeImportTask.task_type != "url_source")
    stmt = select(KnowledgeImportTask).where(*filters)
    total: int = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    items = db.scalars(
        stmt.order_by(KnowledgeImportTask.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    ).all()
    return list(items), total


def get_batch_summary(
    db: Session, kb_id: int, batch_id: str
) -> dict:
    """实时聚合一个导入批次，供前端轮询恢复进度。"""
    tasks = list(
        db.scalars(
            select(KnowledgeImportTask)
            .where(
                KnowledgeImportTask.kb_id == kb_id,
                KnowledgeImportTask.batch_id == batch_id,
            )
            .order_by(KnowledgeImportTask.id.asc())
        ).all()
    )
    parent = next((task for task in tasks if task.task_type == "url_source"), None)
    children = [task for task in tasks if task.task_type != "url_source"]
    counts = {state: sum(task.status == state for task in children) for state in ("pending", "processing", "success", "failed")}
    total = len(children)
    progress = 0
    if children:
        progress = round(sum(task.progress for task in children) / len(children))
    elif parent:
        progress = parent.progress
    if total and counts["pending"] + counts["processing"] == 0:
        status = "failed" if counts["failed"] else "success"
    elif parent and parent.status == IMPORT_STATUS_FAILED:
        status = "failed"
    else:
        status = "processing" if parent or children else "pending"
    errors = [task.error_message for task in tasks if task.error_message]
    return {
        "batch_id": batch_id,
        "kb_id": kb_id,
        "status": status,
        "progress": progress,
        "total_tasks": total,
        "pending_tasks": counts["pending"],
        "processing_tasks": counts["processing"],
        "success_tasks": counts["success"],
        "failed_tasks": counts["failed"],
        "parent_task": parent,
        "error_message": "；".join(errors)[:2000] or None,
        "created_at": min((task.created_at for task in tasks), default=None),
        "updated_at": max((task.updated_at for task in tasks), default=None),
    }


def get_by_task_id(db: Session, task_id: str) -> Optional[KnowledgeImportTask]:
    return db.scalar(
        select(KnowledgeImportTask).where(KnowledgeImportTask.task_id == task_id)
    )


def resolve_source_path(task: KnowledgeImportTask) -> Optional[Path]:
    """任务原文档的**本地可读**路径——解析管线 / 原文件下载 / 媒体播放共用。

    四态兼容（零破坏）：
    0. source_path 是解析产物 key（URL 抓取的页面/附件，`parsed/...`）：按需取回；
    1. storage_driver=minio：从对象存储下载到本地缓存（存在即复用）；
    2. storage_driver=local：按 storage_key 在本地存储根下取路径；
    3. 无存储标签（存量旧数据）：直接用 source_path 记录的绝对路径。
    任何一步失败返回 None，调用方按「文件不存在」处理，不抛异常。
    """
    from app.services.storage import get_storage
    from app.services.storage.base import StorageError

    try:
        if parsed_store.is_parsed_key(getattr(task, "source_path", None)):
            localized = parsed_store.localize(task.source_path)
            if localized is not None:
                return localized
            # 取不到（对象不存在 / 驱动不可用）时**继续往下走本地兜底**：
            # 「对象存储里没有」不等于「文件不存在」，存量 URL 任务的产物
            # 就还躺在本地 parsed/ 下
        key = getattr(task, "storage_key", None)
        driver = getattr(task, "storage_driver", None)
        if key and driver == "minio":
            store = get_storage()
            from app.services.storage.minio_s3 import MinioStorage

            if isinstance(store, MinioStorage):
                return store.download_to(key, store._cache_path(key))
            return None
        if key and driver == "local":
            store = get_storage()
            from app.services.storage.local import LocalStorage

            if isinstance(store, LocalStorage):
                path = store.local_path(key)
                return path if path.is_file() else None
            return None
    except StorageError:
        log.warning("存储读取失败：task_id=%s key=%s", task.task_id, key, exc_info=True)
        return None
    # 存量数据 / URL 抓取产物：source_path 即本地（受控目录校验防越界）
    return _resolve_within(task.source_path or "", Path(settings.UPLOAD_DIR)) or _resolve_within(
        task.source_path or "", Path(settings.PARSED_DIR)
    )


def _resolve_within(path_str: str, root: Path) -> Optional[Path]:
    """把 path_str 解析成绝对路径，并确认它真的落在 root 之内。

    源路径和输出目录都是入库时写下的字符串，可能为空、可能是历史脏数据。
    删除前必须确认它在受控目录下，否则一个空字符串或 "/" 就会让 rmtree 打偏。
    root 自身也不允许被删。
    """
    if not path_str:
        return None
    try:
        target = Path(path_str).resolve()
        base = root.resolve()
    except OSError:
        return None
    if target == base or base not in target.parents:
        log.warning("跳过越界路径，不删除：%s（受控目录 %s）", target, base)
        return None
    return target


def _remove_task_files(task: KnowledgeImportTask) -> None:
    """尽力清掉任务的上传原件（存储对象或本地文件）与解析产物；
    删不掉只记日志，不阻塞删除记录。"""
    key = getattr(task, "storage_key", None)
    if key:
        try:
            from app.services.storage import get_storage

            get_storage().delete(key)
        except Exception:  # noqa: BLE001 - 清理失败不阻塞
            log.warning("存储对象删除失败：key=%s", key, exc_info=True)
    # 解析产物：整目录按 key 前缀删（对象存储里没有「目录」，靠前缀表达）
    if parsed_store.is_parsed_key(getattr(task, "output_dir", None)):
        try:
            parsed_store.delete_prefix(task.output_dir)
        except Exception:  # noqa: BLE001 - 清理失败不阻塞
            log.warning("解析产物删除失败：prefix=%s", task.output_dir, exc_info=True)
    # 存量数据 / local 双保险：绝对路径仍可能存在（老数据没有 storage_key）。
    # ⚠️ 只处理**绝对路径**：新数据的 source_path 是对象 key（`tenants/...`，
    # 相对串），对象已经由上面的 storage_key 删掉；再把它当本地路径 resolve
    # 只会打一条误导性的「跳过越界路径」warning，而这条 warning 每删一次任务
    # 就刷一次，会把真正越界的日志淹掉。
    if task.source_path and Path(task.source_path).is_absolute():
        source = _resolve_within(task.source_path, Path(settings.UPLOAD_DIR))
        if source and source.is_file():
            try:
                source.unlink()
            except OSError:
                log.warning("上传文件删除失败：%s", source, exc_info=True)

    # 新数据的 output_dir 是对象 key（上面已按前缀删过）；这里只处理存量的
    # 本地绝对路径。key 是相对串，误当本地路径 resolve 会打到 cwd/parsed 下
    if not parsed_store.is_parsed_key(getattr(task, "output_dir", None)):
        output = _resolve_within(task.output_dir, Path(settings.PARSED_DIR))
        if output and output.is_dir():
            shutil.rmtree(output, ignore_errors=True)


@dataclass
class TaskCleanupPayload:
    """一条已删除任务在后台要清理的东西。

    删记录是同步的（列表要立刻少一条），清理文件 / 向量 / 图谱是异步的——
    Milvus、Neo4j、对象存储都是网络调用，同步做会让删除接口卡好几秒。
    但记录一删任务行就没了，所以必须在删之前把这些信息抓下来。
    """

    task_id: str
    storage_key: Optional[str] = None
    source_path: Optional[str] = None
    output_dir: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "storage_key": self.storage_key,
            "source_path": self.source_path,
            "output_dir": self.output_dir,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "TaskCleanupPayload":
        return cls(
            task_id=str(data.get("task_id") or ""),
            storage_key=data.get("storage_key"),
            source_path=data.get("source_path"),
            output_dir=data.get("output_dir"),
        )


def collect_cleanup_payload(task: KnowledgeImportTask) -> TaskCleanupPayload:
    """把后台清理需要的信息从任务行上摘下来（必须在删行之前调用）。"""
    return TaskCleanupPayload(
        task_id=task.task_id,
        storage_key=getattr(task, "storage_key", None),
        source_path=getattr(task, "source_path", None),
        output_dir=getattr(task, "output_dir", None),
    )


def cleanup_task_artifacts(payload: TaskCleanupPayload) -> None:
    """清掉一条已删除任务的落盘文件、Milvus 向量与图谱数据。

    幂等：东西已经不在时不会报错。失败只记日志 —— 它跑在后台，
    请求那边早就返回了，没有任何人能在这里看到异常。
    """
    # 复用既有的文件清理逻辑：它只用到三个属性，喂一个轻量对象即可，
    # 不必为一个 dataclass 再抄一份删除代码
    shim = SimpleNamespace(
        storage_key=payload.storage_key,
        source_path=payload.source_path or "",
        output_dir=payload.output_dir or "",
    )
    _remove_task_files(shim)  # type: ignore[arg-type]

    if settings.MILVUS_URI.strip():
        try:
            milvus_client.delete_by_task(payload.task_id)
        except Exception:  # noqa: BLE001 - 清理失败不能反过来影响别的清理
            log.warning("删除任务向量失败：task_id=%s", payload.task_id, exc_info=True)
    # 知识图谱数据同样跟随任务删除；删不掉只记日志
    try:
        from app.services.knowledge_graph.ingestion import cleanup_task

        cleanup_task(payload.task_id)
    except Exception:  # noqa: BLE001 - 图谱清理失败不影响其余
        log.warning("删除任务图谱数据失败：task_id=%s", payload.task_id, exc_info=True)


def delete_task_record(
    db: Session, task: KnowledgeImportTask
) -> TaskCleanupPayload:
    """只删任务行（同步、快），返回后台清理所需的信息。

    调用方拿到 payload 后应当投递给 `import_tasks.cleanup_deleted_task`。
    这样用户点删除后列表立刻少一条，Milvus / 图谱 / 文件的清理在后台慢慢做。

    `pending` 的任务队列里可能还有消息，worker 领取时查不到任务行会走
    CLAIM_NOT_FOUND 丢弃，不会出错；`processing` 的任务由调用方拦住，
    因为那时 worker 正在读这些文件。
    """
    payload = collect_cleanup_payload(task)
    from app.services import knowledge_chunk_service
    from app.models.document_map import KnowledgeDocumentMap

    knowledge_chunk_service.delete_chunks_for_task(db, task.task_id)
    map_row = db.scalar(
        select(KnowledgeDocumentMap).where(
            KnowledgeDocumentMap.task_id == task.task_id
        )
    )
    if map_row is not None:
        db.delete(map_row)
    # 专题归属跟随文档删除；主题计数等下一次整理重算
    from app.models.knowledge_topic import KnowledgeTopic, KnowledgeTopicDocument

    topic_doc = db.scalar(
        select(KnowledgeTopicDocument).where(
            KnowledgeTopicDocument.task_id == task.task_id
        )
    )
    if topic_doc is not None:
        topic = db.get(KnowledgeTopic, topic_doc.topic_id)
        db.delete(topic_doc)
        if topic is not None:
            topic.doc_count = max(0, int(topic.doc_count or 0) - 1)
    db.delete(task)
    db.commit()
    return payload


def _vectorization_failure_message(
    db: Session,
    task: KnowledgeImportTask,
    embedding_model: Optional[AiModel],
    raw: str,
) -> str:
    """向量化阶段的失败：补上「哪个知识库、哪个模型、哪个地址」。

    被真实故障逼出来的：知识库配置的本地向量服务没启动时，任务只报一句
    「向量化服务不可达」，用户既看不出是哪个模型/地址，也分不清是「服务没启动」
    还是「配置指错了」——最后只能靠人翻代码。这里把上下文补齐，给出可执行的出路。
    """
    from app.models.knowledge import KnowledgeBase

    kb = db.get(KnowledgeBase, task.kb_id)
    kb_name = getattr(kb, "name", None) or f"知识库 {task.kb_id}"
    config = (
        embedding_client.config_from_model(embedding_model)
        if embedding_model is not None
        else None
    )
    return (
        f"知识库「{kb_name}」{embedding_client.unreachable_hint(config)}。"
        f"原始错误：{raw}"
    )


_EXCEPTION_PREFIX_RE = re.compile(r"^[A-Za-z_][\w.]*(?:Error|Exception):\s*")

# 这些异常基本都意味着代码本身有缺陷（变量没定义、参数对不上、字段取错），
# 原始信息对用户没有可操作性：日志里留完整堆栈，任务错误里只给一句人话。
_INTERNAL_EXCEPTION_TYPES = (
    NameError,
    UnboundLocalError,
    AttributeError,
    TypeError,
    KeyError,
    IndexError,
    ImportError,
)


def _internal_failure_message(exc: Exception, stage: str) -> Optional[str]:
    if not isinstance(exc, _INTERNAL_EXCEPTION_TYPES):
        return None
    if stage == "向量化":
        return "内容向量化失败：处理过程中出现内部错误，请稍后重试；若仍失败，请联系管理员。"
    return "文件解析失败：处理过程中出现内部错误，请稍后重试；若仍失败，请联系管理员。"


def _user_error_message(message: str) -> str:
    """去掉异常类名前缀，任务错误里只保留用户能看懂的原因。"""
    text = _EXCEPTION_PREFIX_RE.sub("", (message or "").strip()).strip()
    return text or "处理失败"


def mark_failed(db: Session, task: KnowledgeImportTask, message: str) -> None:
    """把任务置为失败并记录原因。"""
    task.status = IMPORT_STATUS_FAILED
    task.current_stage = IMPORT_STAGE_FAILED
    task.stage_message = "处理失败"
    task.error_message = _user_error_message(message)[:2000]
    task.finished_at = datetime.now()
    db.commit()


def _refresh_url_page_after_task(
    db: Session, task: KnowledgeImportTask, *, success: bool
) -> None:
    """同步 URL 页面任务状态，并在新版本成功后清理旧版本。"""
    if task.task_type not in {"url_page", "url_attachment"} or not task.url_source_id:
        return
    page = db.scalar(
        select(UrlPage).where(
            UrlPage.source_id == task.url_source_id,
            UrlPage.task_id == task.task_id,
        )
    )
    if page is None:
        return
    if not success:
        old_task_id = page.previous_task_id
        if old_task_id:
            page.task_id = old_task_id
        page.status = "failed"
        page.previous_task_id = None
        page.last_error = task.error_message
        db.commit()
        return
    old_task_id = page.previous_task_id
    page.status = "success"
    page.last_error = None
    page.previous_task_id = None
    db.commit()
    if old_task_id and old_task_id != task.task_id:
        old_task = get_by_task_id(db, old_task_id)
        if old_task is not None and old_task.task_id != page.task_id:
            try:
                _remove_task_files(old_task)
                if settings.MILVUS_URI.strip():
                    milvus_client.delete_by_task(old_task.task_id)
                db.delete(old_task)
                db.commit()
            except Exception:  # noqa: BLE001 - new version must remain authoritative
                db.rollback()
                log.warning(
                    "旧 URL 任务清理失败，将保留记录供后续清理：task_id=%s",
                    old_task_id,
                    exc_info=True,
                )


def _refresh_url_parent(db: Session, task: KnowledgeImportTask) -> None:
    """子任务结束后，若同批次已无在途任务则收敛 URL 父任务。"""
    if task.task_type not in {"url_page", "url_attachment"} or not task.parent_task_id:
        return
    parent = get_by_task_id(db, task.parent_task_id)
    if parent is None:
        return
    children = list(
        db.scalars(
            select(KnowledgeImportTask).where(
                KnowledgeImportTask.parent_task_id == parent.task_id,
            )
        ).all()
    )
    if any(child.status in {IMPORT_STATUS_PENDING, IMPORT_STATUS_PROCESSING} for child in children):
        return
    failed = [child for child in children if child.status == IMPORT_STATUS_FAILED]
    parent.status = IMPORT_STATUS_FAILED if failed else IMPORT_STATUS_SUCCESS
    parent.current_stage = IMPORT_STAGE_FAILED if failed else IMPORT_STAGE_SUCCESS
    parent.progress = 100
    parent.stage_message = "部分页面导入失败" if failed else "URL 导入完成"
    parent.error_message = "；".join(
        child.error_message or child.filename for child in failed
    )[:2000] or None
    parent.finished_at = datetime.now()
    source = db.scalar(select(UrlSource).where(UrlSource.id == parent.url_source_id))
    if source is not None:
        source.active_batch_id = None
        source.sync_status = "idle"
        source.last_sync_status = "failed" if failed else "success"
        source.last_sync_failed = len(failed)
        if failed:
            source.last_error = parent.error_message
    db.commit()


def _mark_task_failed(db: Session, task: KnowledgeImportTask, message: str) -> None:
    """失败状态落库后同步 URL 页面状态。"""
    mark_failed(db, task, message)
    _refresh_url_page_after_task(db, task, success=False)
    _refresh_url_parent(db, task)


def claim_task(db: Session, task_id: str, *, worker_id: str) -> str:
    """抢占一条任务并置为 processing，返回 CLAIM_* 标识。

    条件 UPDATE 的 rowcount 就是「有没有抢到」，天然避免同一任务被两个 worker
    同时执行；`processing` 也在可领取范围内，用于接管上一个 worker 没跑完的任务。
    """
    max_attempts = settings.IMPORT_TASK_MAX_ATTEMPTS
    stmt = (
        update(KnowledgeImportTask)
        .where(
            KnowledgeImportTask.task_id == task_id,
            KnowledgeImportTask.status.in_(
                [IMPORT_STATUS_PENDING, IMPORT_STATUS_PROCESSING]
            ),
            KnowledgeImportTask.attempt_count < max_attempts,
        )
        .values(
            status=IMPORT_STATUS_PROCESSING,
            worker_id=worker_id,
            attempt_count=KnowledgeImportTask.attempt_count + 1,
            started_at=func.coalesce(KnowledgeImportTask.started_at, func.now()),
            error_message=None,
            current_stage=IMPORT_STAGE_PARSING,
            progress=5,
            stage_message="准备解析文件",
        )
        .execution_options(synchronize_session=False)
    )
    claimed = db.execute(stmt).rowcount == 1
    db.commit()
    if claimed:
        return CLAIM_OK

    # 没抢到，把原因查出来：要么任务没了，要么已结束，要么重试次数用尽
    task = get_by_task_id(db, task_id)
    if task is None:
        log.warning("导入任务不存在，丢弃消息：task_id=%s", task_id)
        return CLAIM_NOT_FOUND
    if task.status in (IMPORT_STATUS_SUCCESS, IMPORT_STATUS_FAILED):
        log.info("导入任务已是终态 %s，跳过：task_id=%s", task.status, task_id)
        return CLAIM_ALREADY_FINISHED

    log.error(
        "导入任务重试 %s 次仍未完成，判定失败：task_id=%s", max_attempts, task_id
    )
    _mark_task_failed(
        db,
        task,
        f"已尝试 {max_attempts} 次仍未完成，可能是解析过程导致 worker 异常退出",
    )
    return CLAIM_ATTEMPTS_EXHAUSTED


def process_task(task_id: str, *, worker_id: str) -> str:
    """Celery 任务的实际执行体：领取 -> 解析 -> 回写状态。

    在 worker 进程里运行，必须自己开 Session（请求的 Session 早已关闭）。
    返回值只用于日志与测试，业务状态一律以数据库为准。
    """
    db = SessionLocal()
    try:
        outcome = claim_task(db, task_id, worker_id=worker_id)
        if outcome != CLAIM_OK:
            return outcome

        task = get_by_task_id(db, task_id)
        if task is None:  # 理论不可达：刚刚才 UPDATE 成功
            return CLAIM_NOT_FOUND

        # 失败时要知道卡在哪一步：只有**向量化阶段**的失败才值得补上
        # 「哪个库 / 哪个模型 / 哪个地址」——解析阶段的失败报这些反而误导排查方向。
        # 两个变量都在 try 之前初始化，避免 except 里引用未赋值的名字。
        embedding_model: Optional[AiModel] = None
        failing_stage = "解析"

        try:
            update_progress(
                db, task, stage=IMPORT_STAGE_PARSING, progress=10, message="正在解析文件"
            )
            # 本库实际使用的向量模型：知识库显式配置优先，其次模型中心的默认
            # 向量模型，都没有时 embedding_config 为 None，走 settings 兜底
            embedding_model = ai_model_service.resolve_kb_embedding_model(db, task.kb_id)
            # 本任务的权限标签：任务行的租户/上传人 + 所属知识库的范围与可见性。
            # kb 已删或字段为空时由 chunk_permission_from 兜底为默认租户 + 公开
            chunk_permission = _task_chunk_permission(db, task)
            embedding_config = (
                embedding_client.config_from_model(embedding_model)
                if embedding_model is not None
                else None
            )
            # 向量化链路就绪了没有：解析成功但没就绪时，任务虽然算成功，也要在结果与
            # 状态里写明「未向量化」，不能让前端显示成完全成功（见 _vectorization_ready）
            indexed_any = False
            vectorization_ready = _vectorization_ready(task, embedding_config)
            # 画面理解用的视觉模型：向导选的模型（advanced.vlmVendor/vlmModel）在
            # 模型中心登记的那条记录 —— 接口地址与密钥都用记录里用户填的值，
            # 不再要求用户去配 VLM_<厂商>_* 环境变量（解析链路见 document_parser）
            vlm_model = _resolve_import_vlm_model(db, task)
            result, work_dir = _parse_document(
                task,
                progress=_progress_callback(db, task),
                vlm_record=vlm_model,
            )
            # 产物先落本地工作目录（解析器只认本地文件），上传到对象存储后立刻删本地。
            # 后续向量化 / 摘要 / 图谱都只吃内存里的 result，不再回读文件
            try:
                result = _persist_parsed_artifacts(task, result, work_dir)
            finally:
                parsed_store.remove_work_dir(work_dir)
            # 从这里开始进入向量化：后面的失败要带上模型与地址一起报（见 except）
            failing_stage = "向量化"
            audio_outcome = _index_audio_segments(
                db, task, result, embedding_config, chunk_permission
            )
            video_outcome = _index_video_segments(
                db, task, result, embedding_config, chunk_permission
            )
            # 音视频已经按时间轴分块入过库了，正文再走一遍文档索引只会写重复内容
            # （同一段文本既当 transcript 又当 document，检索时同一条内容出现两次），
            # 所以只在音视频**都没产出**时才用文档索引兜底——保留「音视频索引失败 /
            # 未启用向量化时仍把正文写进去」的能力。
            # 前提：_index_audio_segments / _index_video_segments 对非音视频任务本来
            # 就返回 None（没有 audio_segments / video_segments / visual_shots），
            # 所以文档 / 图片任务不受这里影响，照常走 _index_document。
            doc_outcome = (
                None
                if (audio_outcome is not None or video_outcome is not None)
                else _index_document(db, task, result, embedding_config, chunk_permission)
            )
            indexed_any = any(
                outcome is not None
                for outcome in (doc_outcome, audio_outcome, video_outcome)
            )
            _record_indexed_chunks(
                db,
                task,
                (doc_outcome, audio_outcome, video_outcome),
                embedding_model,
            )
            embedding_model_name = (
                embedding_model.model_name
                if embedding_model is not None
                else settings.EMBEDDING_MODEL
            )
            # 先落「解析 + 向量化成功」的基础结果。概览/图谱是可选增强，
            # 后面即使超时或失败，也不能把已经可检索的导入改成失败。
            task.result_json = _build_result_json(
                result,
                doc_outcome=doc_outcome,
                audio_outcome=audio_outcome,
                video_outcome=video_outcome,
                embedding_model_name=embedding_model_name,
                vectorization_ready=vectorization_ready,
            )
        except SoftTimeLimitExceeded:
            log.error("导入任务解析超时：task_id=%s", task_id)
            _mark_task_failed(
                db,
                task,
                f"解析超时（超过 {settings.CELERY_TASK_SOFT_TIME_LIMIT} 秒）",
            )
            return RESULT_TIMEOUT
        except Exception as exc:  # noqa: BLE001 - 任何解析异常都落到任务状态上
            log.exception("导入任务解析失败：task_id=%s", task_id)
            raw = _user_error_message(str(exc))
            internal = _internal_failure_message(exc, failing_stage)
            if internal:
                raw = internal
            elif failing_stage == "向量化":
                # 向量化失败是「模型/服务」问题，必须把库名、模型名、地址一起报出来，
                # 否则用户分不清是服务没启动还是配置指错了（实测踩过）
                raw = _vectorization_failure_message(db, task, embedding_model, raw)
            _mark_task_failed(db, task, raw)
            return RESULT_FAILED

        # 解析与向量化已经完成：先把成功状态提交，再做概览/图谱增强。
        # 这样后置 LLM 再慢、再超时，也不会把可用的导入结果翻成失败。
        task.status = IMPORT_STATUS_SUCCESS
        task.current_stage = IMPORT_STAGE_SUCCESS
        task.progress = 100
        # 解析成功但没进向量库时，别在状态里只写「导入完成」：任务行与进度条上
        # 都要能看出「解析好了，但检索不到」
        if indexed_any:
            task.stage_message = "导入完成"
        elif not vectorization_ready:
            task.stage_message = "导入完成（未向量化：向量化服务未配置）"
        else:
            task.stage_message = "导入完成（无内容可向量化）"
        task.error_message = None
        # _persist_parsed_artifacts 已把这两个位置改写为对象存储 key（字符串），
        # 直接落库；不要再 str(Path(...))，Windows 会引入反斜杠导致 key 对不上
        task.markdown_path = str(result.markdown_path)
        task.image_paths_json = json.dumps(
            [str(p) for p in result.image_paths], ensure_ascii=False
        )
        task.finished_at = datetime.now()
        db.commit()
        _refresh_url_page_after_task(db, task, success=True)
        _refresh_url_parent(db, task)
        # 文档地图只读已入库的分片，成功提交后立即投递：不等概览/图谱，
        # 否则图谱跑几分钟期间文档智能体一直不可用。
        _dispatch_document_map(task.task_id)

        # ── 可选增强：概览 + 知识图谱 ─────────────────────────────────────
        # 都在独立 try 里：任何异常/超时只影响增强产物，不改变已提交的成功状态。
        try:
            summary_payload = _summarize_document(db, task, result)
            # 概览先生效：后面的图谱失败 / 超时不能把已经生成的概览一起回滚掉
            task.result_json = _build_result_json(
                result,
                doc_outcome=doc_outcome,
                audio_outcome=audio_outcome,
                video_outcome=video_outcome,
                embedding_model_name=embedding_model_name,
                vectorization_ready=vectorization_ready,
                summary=summary_payload,
            )
            db.commit()
            kg_payload = _build_knowledge_graph(db, task, result, chunk_permission)
            # 全局宏观图谱是同一趟触发里顺带构建的，从 kg 里拆出来单独放一个键：
            # 两者的字段语义完全不同（微观是「这门课覆盖了什么」，宏观是「全校布局」），
            # 混在一个键里前端没法分辨
            kg_global = None
            if isinstance(kg_payload, dict):
                kg_global = kg_payload.pop("global", None)
            task.result_json = _build_result_json(
                result,
                doc_outcome=doc_outcome,
                audio_outcome=audio_outcome,
                video_outcome=video_outcome,
                embedding_model_name=embedding_model_name,
                vectorization_ready=vectorization_ready,
                kg=kg_payload,
                kg_global=kg_global,
                summary=summary_payload,
            )
            # 增强阶段可能把 progress 改到 88/92，这里恢复成成功态
            task.current_stage = IMPORT_STAGE_SUCCESS
            task.progress = 100
            db.commit()
        except SoftTimeLimitExceeded:
            db.rollback()
            log.warning(
                "后置增强超时，导入结果已保存：task_id=%s（解析/向量化不受影响）",
                task_id,
            )
        except Exception:  # noqa: BLE001 - 增强失败绝不影响导入成功状态
            db.rollback()
            log.exception("后置增强失败，导入结果已保存：task_id=%s", task_id)
        return RESULT_SUCCESS
    finally:
        db.close()


# ── 按知识库重建索引（重新向量化）────────────────────────────────────────
# 背景：知识库可随时改绑向量模型，但 Milvus 集合里不记录向量出自哪个模型，
# 换模型后存量向量与新查询不在同一向量空间 —— 同维度换模型时检索质量静默崩溃，
# 异维度换模型时旧文档直接搜不到。这里提供「用当前模型重新向量化」的能力。
#
# ⚠️ 一期只做**文档 / 图片的轻量重建**（读已落盘的正文 → 重新分块 → 重新向量化）。
# 音视频的 segments 只活在解析期的内存里、不落库，无法轻量重建
# （见 docs/kb-reindex-design.md 约束 1），需重新上传或等二期。
#
# ⚠️ 顺序不可颠倒：`milvus_client.delete_by_task` 不传 dim 时会遍历**所有**候选集合，
# 先写后删会把刚写进去的新向量一起删掉。


class ReindexError(RuntimeError):
    """重建索引无法发起（由端点转 400 并给出人话原因）。"""


@dataclass
class ReindexPlan:
    """一次重建的登记结果（投递由调用方做）。"""

    batch_id: str
    task_ids: list[str]
    skipped_media: int  # 音视频：一期不支持，前端已明示需重新上传
    total: int


def has_running_reindex(db: Session, kb_id: int) -> bool:
    """该知识库是否已有未结束的重建批次（端点的 409 保护）。"""
    count = db.scalar(
        select(func.count())
        .select_from(KnowledgeImportTask)
        .where(
            KnowledgeImportTask.kb_id == kb_id,
            KnowledgeImportTask.task_type == TASK_TYPE_REINDEX,
            KnowledgeImportTask.status.in_(IMPORT_STATUS_UNFINISHED),
        )
    )
    return bool(count)


def reindex_knowledge_base(db: Session, kb_id: int) -> ReindexPlan:
    """为知识库下所有已成功导入的文档登记重建任务（不负责投递）。

    ⚠️ **整库一次性登记**：重建期间检索结果不完整（异维度时旧集合不再被查询），
    所以要让整批尽快跑完，不能做成「逐个文档慢慢来」。
    登记在一个事务里提交，端点随后把这批 task_id 全部投给 Celery。
    """
    sources = list(
        db.scalars(
            select(KnowledgeImportTask)
            .where(
                KnowledgeImportTask.kb_id == kb_id,
                KnowledgeImportTask.status == IMPORT_STATUS_SUCCESS,
                KnowledgeImportTask.task_type != TASK_TYPE_REINDEX,
            )
            .order_by(KnowledgeImportTask.id.asc())
        ).all()
    )
    if not sources:
        raise ReindexError("该知识库还没有可重建的文档")

    from app.services.document_formats import is_audio, is_video

    batch_id = uuid.uuid4().hex
    task_ids: list[str] = []
    skipped_media = 0
    for source in sources:
        # 音视频无法轻量重建：跳过并计数，端点把「需重新上传」的提示带回前端
        if is_audio(source.filename) or is_video(source.filename):
            skipped_media += 1
            continue
        new_task_id = uuid.uuid4().hex
        create_task(
            db,
            kb_id=kb_id,
            batch_id=batch_id,
            task_id=new_task_id,
            filename=source.filename,
            file_size=source.file_size or 0,
            # 重建任务自己不解析，这几个字段只作展示/溯源，不参与读取
            source_path=source.source_path or "",
            output_dir=source.output_dir or "",
            config=source.config or "{}",
            parent_task_id=source.task_id,
            task_type=TASK_TYPE_REINDEX,
            # 权限标签必须与原任务一致，否则重建后检索的可见范围会变
            tenant_id=source.tenant_id,
            owner_id=source.owner_id,
            scope_type=source.scope_type,
            scope_id=source.scope_id,
            visibility=source.visibility,
            storage_key=source.storage_key,
            storage_driver=source.storage_driver,
        )
        task_ids.append(new_task_id)
    db.commit()
    return ReindexPlan(
        batch_id=batch_id,
        task_ids=task_ids,
        skipped_media=skipped_media,
        total=len(sources),
    )


def _reindex_one_document(
    db: Session,
    task: KnowledgeImportTask,
    source_task: KnowledgeImportTask,
    embedding_config: Optional[EmbeddingConfig],
    embedding_model: Optional[AiModel] = None,
) -> int:
    """路径 A：用已落盘的正文重新分块 + 重新向量化（不重新解析）。返回分块数。

    正文从**原任务**的 `markdown_path` 取（重建任务自己不落产物），
    `task_markdown_file` 已带受控目录校验与约定路径兜底。
    """
    from app.services import document_indexer

    md_file = task_markdown_file(source_task)
    if md_file is None:
        raise RuntimeError("原始正文已丢失（解析产物不在），请重新上传该文件")
    try:
        markdown = md_file.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise RuntimeError(f"读取解析产物失败：{exc}") from exc
    if not markdown.strip():
        raise RuntimeError("解析产物是空的，没有可向量化的正文")

    update_progress(
        db,
        task,
        stage=IMPORT_STAGE_CHUNKING,
        progress=30,
        message="正在重新切分并向量化",
    )

    # ⚠️ 先删后写（见本节顶部说明）。删的是**原任务**的 task_id —— 向量是按它写的
    if settings.MILVUS_URI.strip():
        milvus_client.delete_by_task(source_task.task_id)

    result = document_indexer.index_markdown(
        kb_id=task.kb_id,
        task_id=source_task.task_id,  # ← 写回原 task_id：删除/重投/增量都按它定位
        filename=task.filename,
        markdown=markdown,
        config=_parse_config(task),  # 分块策略沿用原任务，只换模型
        progress=_progress_callback(db, task),
        embedding_config=embedding_config,
        permission=_task_chunk_permission(db, task),
    )
    from app.services import knowledge_chunk_service

    knowledge_chunk_service.replace_auto_chunks(
        db,
        task_id=source_task.task_id,
        rows=result.rows,
        vector_ids=result.vector_ids,
        collection=result.collection,
        embedding_model_id=embedding_model.id if embedding_model is not None else None,
    )
    knowledge_chunk_service.refresh_task_counts(db, source_task)
    return int(getattr(result, "chunk_count", 0) or 0)


def process_reindex_task(task_id: str, *, worker_id: str) -> str:
    """Celery 执行体：跑完一条重建任务。返回值只用于日志，业务状态以库为准。"""
    db = SessionLocal()
    try:
        outcome = claim_task(db, task_id, worker_id=worker_id)
        if outcome != CLAIM_OK:
            return outcome

        task = get_by_task_id(db, task_id)
        if task is None:  # 理论不可达：刚刚才 UPDATE 成功
            return CLAIM_NOT_FOUND

        embedding_model: Optional[AiModel] = None
        failing_stage = "前置"

        try:
            from app.services.document_formats import is_audio, is_video

            if is_audio(task.filename) or is_video(task.filename):
                # 防御性：一期不登记音视频重建任务，走到这里说明有人手工插了行
                raise RuntimeError(
                    "音视频资料需重新上传（重建索引二期支持），当前无法重建"
                )

            source_task = get_by_task_id(db, task.parent_task_id or "")
            if source_task is None:
                raise RuntimeError("找不到被重建的原任务记录，无法定位解析产物")

            embedding_model = ai_model_service.resolve_kb_embedding_model(db, task.kb_id)
            embedding_config = (
                embedding_client.config_from_model(embedding_model)
                if embedding_model is not None
                else None
            )
            # 重建的目的就是让数据可检索，链路没就绪就直接失败，不静默跳过
            if not _vectorization_ready(task, embedding_config):
                raise RuntimeError(
                    "向量化链路未就绪（向量模型 / 向量库未配置），无法重建"
                )

            # 从这里开始进入向量化：失败要带上库名 / 模型名 / 地址（见 except）
            failing_stage = "向量化"
            chunks = _reindex_one_document(
                db, task, source_task, embedding_config, embedding_model
            )
            task.result_json = json.dumps(
                {
                    "chunk_count": chunks,
                    "reindex_of": source_task.task_id,
                    "embedding_model": (
                        embedding_model.model_name if embedding_model else None
                    ),
                },
                ensure_ascii=False,
            )
        except SoftTimeLimitExceeded:
            log.error("重建索引超时：task_id=%s", task_id)
            _mark_task_failed(
                db,
                task,
                f"重建超时（超过 {settings.CELERY_TASK_SOFT_TIME_LIMIT} 秒）",
            )
            return RESULT_TIMEOUT
        except Exception as exc:  # noqa: BLE001 - 任何异常都落到任务状态上
            log.exception("重建索引失败：task_id=%s", task_id)
            raw = _user_error_message(str(exc))
            internal = _internal_failure_message(exc, failing_stage)
            if internal:
                raw = internal
            elif failing_stage == "向量化":
                raw = _vectorization_failure_message(db, task, embedding_model, raw)
            _mark_task_failed(db, task, raw)
            return RESULT_FAILED

        task.status = IMPORT_STATUS_SUCCESS
        task.current_stage = IMPORT_STAGE_SUCCESS
        task.progress = 100
        task.stage_message = "重建完成"
        task.error_message = None
        task.finished_at = datetime.now()
        db.commit()
        _dispatch_document_map(task.task_id)
        return RESULT_SUCCESS
    finally:
        db.close()


def _resolve_import_vlm_model(
    db: Session, task: KnowledgeImportTask
) -> Optional[object]:
    """向导选的视觉模型 → 模型中心里对应的那条登记记录。

    向导选完视觉模型后会把记录的 `vendor` 与 `model_name` 一起带下来
    （advanced.vlmVendor / advanced.vlmModel），这里按这两项把记录找回来，
    让画面理解用记录里的接口地址与密钥——用户是在模型中心填的这些值，
    不该要求用户去改 .env。找不到返回 None，由解析链路回落环境变量。
    """
    from app.services import picture_understanding

    _, vendor, model_name = picture_understanding.options_from_config(_parse_config(task))
    if not model_name:
        return None
    return ai_model_service.resolve_registered_model(
        db,
        MODEL_TYPE_VLM,
        tenant_id=ai_model_service.kb_tenant_id(db, getattr(task, "kb_id", None)),
        vendor=vendor,
        model_name=model_name,
    )


def _parse_config(task: KnowledgeImportTask) -> dict:
    """把任务上的 config 反序列化成 dict。

    config 是前端向导原样 JSON 化的表单，脏数据（空串、非 JSON、不是对象）
    一律当空配置处理——解析参数缺失时各分支都有默认值，不该因此让任务失败。
    """
    try:
        data = json.loads(task.config or "{}")
    except (TypeError, ValueError):
        log.warning("任务 config 不是合法 JSON，按空配置处理：task_id=%s", task.task_id)
        return {}
    return data if isinstance(data, dict) else {}


def _vectorization_ready(
    task: KnowledgeImportTask, embedding_config: Optional[EmbeddingConfig]
) -> bool:
    """这份文件对应的向量化链路准备好了没有（总开关 + 向量化服务 + 向量库）。

    三类文件各有一套总开关（DOCUMENT_/AUDIO_/VIDEO_INDEX_ENABLED），其余条件一样，
    按文件类型挑对应那套判定。解析成功但这里为 False 时，任务虽然算成功，内容却
    没进向量库——必须在结果与状态里写明，不能让前端显示成「完全成功」。
    """
    from app.services import audio_indexer, document_indexer, video_indexer
    from app.services.document_formats import is_audio, is_video

    if is_audio(task.filename):
        return audio_indexer.is_configured(embedding_config)
    if is_video(task.filename):
        return video_indexer.is_configured(embedding_config)
    return document_indexer.is_configured(embedding_config)


# 解析成功、也拿到了正文，但没能写进向量库时给前端看的那句话（这样检索不到）
_NOT_INDEXED_WARNING = (
    "未向量化：向量化服务尚未配置或未启用，这份资料的正文没有写进向量库，"
    "检索时不会命中。请在「模型中心 → 向量模型」登记一个模型并设为默认，"
    "并确认向量库（MILVUS_URI）已配置，然后重新导入。"
)


def _record_indexed_chunks(
    db: Session,
    task: KnowledgeImportTask,
    outcomes: tuple[Optional[object], ...],
    embedding_model: Optional[AiModel],
) -> None:
    """把本次索引写入的分块登记到 knowledge_chunks（不 commit）。

    分块管理需要 MySQL 作为主数据；Milvus 只保留当前启用的向量。遇到重投/重建
    时整体替换该任务的分块，避免留下上一轮的旧行。
    """
    from app.services import knowledge_chunk_service

    if not any(outcome is not None for outcome in outcomes):
        return
    rows: list[dict] = []
    vector_ids: list[int] = []
    collection: Optional[str] = None
    for outcome in outcomes:
        if outcome is None:
            continue
        rows.extend(getattr(outcome, "rows", None) or [])
        vector_ids.extend(getattr(outcome, "vector_ids", None) or [])
        collection = getattr(outcome, "collection", None) or collection
    if len(rows) != len(vector_ids):
        log.warning(
            "分块登记跳过：行数 %d 与 Milvus 主键数 %d 不一致 task_id=%s",
            len(rows),
            len(vector_ids),
            task.task_id,
        )
        return
    knowledge_chunk_service.replace_auto_chunks(
        db,
        task_id=task.task_id,
        rows=rows,
        vector_ids=vector_ids,
        collection=collection,
        embedding_model_id=embedding_model.id if embedding_model is not None else None,
    )


def _build_result_json(
    parse_result,
    *,
    doc_outcome: Optional[object],
    audio_outcome: Optional[object],
    video_outcome: Optional[object],
    embedding_model_name: str,
    vectorization_ready: bool = True,
    kg: Optional[dict] = None,
    kg_global: Optional[dict] = None,
    summary: Optional[dict] = None,
) -> str:
    """汇总任务结果详情：分块/向量数量与各阶段使用的模型，成功后落库供结果详情展示。

    三条索引链路（文档/音频/视频）对单个任务互斥，谁返回了 outcome 就用谁的计数；
    都为 None 说明未启用向量化，数量留空而不是凑一个 0。
    kg / kg_global / summary 是三个后置任务的摘要（未执行时为 None 不写键，与旧数据一致）。
    kg_global 是全局宏观图谱（与微观图谱同一次触发里构建），单独一个键 ——
    它的 status / errors 语义与微观图谱不同，混在一起前端分不清。
    """
    models: list[dict[str, str]] = list(parse_result.models_used)
    chunk_count: Optional[int] = None
    vector_count: Optional[int] = None
    indexed = False
    if doc_outcome is not None:
        chunk_count = doc_outcome.chunk_count
        vector_count = doc_outcome.chunk_count
        indexed = True
    if audio_outcome is not None:
        chunk_count = audio_outcome.chunk_count
        vector_count = audio_outcome.chunk_count
        indexed = True
    if video_outcome is not None:
        chunk_count = video_outcome.transcript_chunks
        vector_count = video_outcome.total
        indexed = True
    if indexed:
        models.append({"purpose": "文本向量化", "model": embedding_model_name})
    # kg / summary 模型也进清单：内容是哪个模型生成的，结果详情里要说得清
    if isinstance(summary, dict) and summary.get("status") == "built" and summary.get("model"):
        models.append({"purpose": "内容总结", "model": str(summary["model"])})
    if isinstance(kg, dict) and kg.get("status") == "built" and kg.get("model"):
        models.append({"purpose": "知识图谱抽取", "model": str(kg["model"])})
    # indexed=False 有两种可能：这份资料本来就没有可向量化的正文（正常），或者
    # 向量化服务/向量库没配好（要提示用户）。后者给一句人话，前端据此展示
    warning = None if indexed or vectorization_ready else _NOT_INDEXED_WARNING
    payload: dict = {
        "chunk_count": chunk_count,
        "vector_count": vector_count,
        "models": models,
        "indexed": indexed,
        "warning": warning,
    }
    # 切分质量：表格完整率、语义是否真正生效、自动策略实际选了哪种。
    # 前端在解析结果页展示；音频/视频没有这项，不写键。
    quality = getattr(doc_outcome, "quality", None)
    if isinstance(quality, dict) and quality:
        payload["chunk_quality"] = quality
    if summary is not None:
        payload["summary"] = summary
    if kg is not None:
        payload["kg"] = kg
    if kg_global is not None:
        payload["kg_global"] = kg_global
    return json.dumps(payload, ensure_ascii=False)


# document_parser 把配图文字写成「> **标签**：内容」引用块，紧跟在图片链接后面。
# 抽取按同一格式读回，两处格式必须一起改
_PICTURE_TEXT_RE = re.compile(r"^>\s*\*\*(.+?)\*\*：\s*(.*)$")
_IMAGE_LINK_RE = re.compile(r"!\[[^\]]*\]\(([^)]+)\)")
# 表格内图片的配图文字被移到整张表之后（避免破坏表格），前面用链接引用定义
# 标注它属于哪张图。定义行在 Markdown 渲染时不可见，只用于建立归属关系。
_PICTURE_MARKER_RE = re.compile(r"^\[//\]:\s*#\s*\(picture:\s*(\S+?)\)$")


def extract_picture_texts(markdown: str) -> list[dict[str, Optional[str]]]:
    """从解析后的 Markdown 里抽取配图 OCR / 深度理解内容，供结果详情单独展示。

    返回 [{image: 图片文件名|null, label: 标签, text: 内容}]；图片名优先取
    紧邻的 `<!-- picture: xxx -->` 标注，其次取最近一次出现的图片链接。
    """
    items: list[dict[str, Optional[str]]] = []
    current_image: Optional[str] = None
    for line in markdown.splitlines():
        marker_match = _PICTURE_MARKER_RE.match(line.strip())
        if marker_match:
            current_image = marker_match.group(1)
            continue
        image_match = _IMAGE_LINK_RE.search(line)
        if image_match:
            current_image = image_match.group(1)
            continue
        text_match = _PICTURE_TEXT_RE.match(line.strip())
        if text_match:
            items.append(
                {
                    "image": current_image,
                    "label": text_match.group(1),
                    "text": text_match.group(2).strip(),
                }
            )
    return items


def _conventional_markdown_paths(task: KnowledgeImportTask) -> list[str]:
    """按约定推出的 Markdown 位置，用于 markdown_path 缺失的任务。

    新布局是对象存储 key：parsed/kb_<kb_id>/<task_id>/content.md；
    存量任务没有写 markdown_path 这一列，产物按当时约定落在本地
    parsed/kb_<kb_id>/<task_id>/content.md，更早还有扁平的
    parsed/<task_id>/content.md。三种都试一遍。
    """
    base = Path(settings.PARSED_DIR)
    candidates: list[str] = []
    kb_id = getattr(task, "kb_id", None)
    if kb_id is not None:
        candidates.append(
            f"{parsed_store.task_prefix(kb_id=kb_id, task_id=task.task_id)}/content.md"
        )
        candidates.append(str(base / f"kb_{kb_id}" / task.task_id / "content.md"))
    candidates.append(str(base / task.task_id / "content.md"))
    return candidates


def _resolve_artifact(value: Optional[str]) -> Optional[Path]:
    """把一个产物位置解析成本地可读文件：新数据是对象 key，存量是本地路径。

    key 走存储适配器（minio 会下载到缓存，local 直取）；绝对路径继续走
    受控目录校验，防越界读取。
    """
    if parsed_store.is_parsed_key(value):
        return parsed_store.localize(value)
    path = _resolve_within(value or "", Path(settings.PARSED_DIR))
    return path if path and path.is_file() else None


def task_markdown_file(task: KnowledgeImportTask) -> Optional[Path]:
    """把任务记录的 Markdown 位置解析成本地可读文件。

    markdown_path 可能是空的（早期导入的任务没写这一列），也可能指向已经不在的
    位置。这两种情况都不该直接判定为「没有正文」——先按约定路径兜底找一遍，
    找不到才返回 None。
    """
    path = _resolve_artifact(task.markdown_path)
    if path:
        return path
    for candidate in _conventional_markdown_paths(task):
        resolved = _resolve_artifact(candidate)
        if resolved:
            log.info("markdown_path 缺失或失效，按约定路径兜底命中：%s", resolved)
            return resolved
    return None


def task_image_file(task: KnowledgeImportTask, index: int) -> Optional[Path]:
    """按序号取任务的图片产物（对象 key 或存量本地路径）。"""
    paths = task.image_paths
    if index < 0 or index >= len(paths):
        return None
    return _resolve_artifact(paths[index])


def task_source_file(task: KnowledgeImportTask) -> Optional[Path]:
    """任务的原始文件（本地路径）：优先走存储适配器，存量回落受控目录校验。

    音视频媒体端点、原文件下载都从这里取；minio 任务会触发缓存下载。
    """
    resolved = resolve_source_path(task)
    if resolved and resolved.is_file():
        return resolved
    # 兜底：存量绝对路径（resolve_source_path 已含受控校验，这里再查一次盘）
    for root in (Path(settings.UPLOAD_DIR), Path(settings.PARSED_DIR)):
        path = _resolve_within(task.source_path, root)
        if path and path.is_file():
            return path
    return None


def task_source_available(task: KnowledgeImportTask) -> bool:
    """原文件是否可提供，**只查不取**。

    结果详情里的 `has_source` 只是给前端一个开关，不能为了算布尔值去下载：
    任务刚上传时前端会立刻选中它，这个查询会和解析 worker 争同一个 MinIO
    缓存文件（Windows 上重命名临时文件会 `WinError 32`）。
    """
    from app.services.storage import get_storage
    from app.services.storage.base import StorageError

    try:
        if parsed_store.is_parsed_key(getattr(task, "source_path", None)):
            if parsed_store.exists(task.source_path):
                return True
        key = getattr(task, "storage_key", None)
        driver = getattr(task, "storage_driver", None)
        if key and driver == "minio":
            store = get_storage()
            from app.services.storage.minio_s3 import MinioStorage

            if isinstance(store, MinioStorage):
                cached = store._cache_path(key)
                # 缓存命中就不必再打网络；否则只查远端对象是否存在，绝不下载
                if cached.is_file() and cached.stat().st_size > 0:
                    return True
                return store.exists(key)
            return False
        if key and driver == "local":
            store = get_storage()
            from app.services.storage.local import LocalStorage

            if isinstance(store, LocalStorage):
                return store.local_path(key).is_file()
            return False
    except (StorageError, ValueError, OSError):
        log.warning(
            "原文件可用性检查失败：task_id=%s key=%s",
            task.task_id,
            getattr(task, "storage_key", None),
            exc_info=True,
        )
        return False
    for root in (Path(settings.UPLOAD_DIR), Path(settings.PARSED_DIR)):
        path = _resolve_within(task.source_path or "", root)
        if path and path.is_file():
            return True
    return False


def _build_knowledge_graph(
    db: Session,
    task: KnowledgeImportTask,
    result: "ParseResult",
    chunk_permission: Optional[dict] = None,
) -> Optional[dict]:
    """向量化成功后的知识图谱后置任务（enable_kg 触发，可选分支）。

    新架构（app/services/knowledge_graph）：LLM 抽取课程结构 -> 向量对齐
    桥梁 -> ETL 写图库。内部全兜底（失败转 failed 结果），这里再套一层
    try/except 保险——任何异常都不允许传导到导入主流程。
    """
    if not _kg_requested(task):
        return None
    if not settings.KG_BUILD_ENABLED:
        log.info("知识图谱构建已被服务端关闭（KG_BUILD_ENABLED=false），跳过：task_id=%s",
                 task.task_id)
        return {"status": "disabled",
                "warning": "服务端未开启知识图谱构建（KG_BUILD_ENABLED=false）"}

    # 音视频不再排除：其 ParseResult.markdown 就是 ASR 转写文本（深度模式
    # 还含画面描述），与文档正文 / 图片 OCR 同一入口参与图谱抽取；
    # 图片的 markdown 即 OCR 文本，原本就走这里
    if not result.markdown or not result.markdown.strip():
        return None

    from app.services.knowledge_graph.ingestion import build_for_task, friendly_graph_error

    try:
        update_progress(
            db, task, stage=IMPORT_STAGE_GRAPH_BUILDING, progress=92,
            message="正在构建课程知识图谱",
        )
        return build_for_task(
            db, task=task, markdown=result.markdown,
            config=_parse_config(task),
            tenant_id=int(getattr(task, "tenant_id", None) or 1),
            progress=_progress_callback(db, task),
        )
    except Exception as exc:  # noqa: BLE001 - KG 绝不拖垮主流程，这是最后保险
        log.exception("知识图谱后置任务异常：task_id=%s", task.task_id)
        return {"status": "failed", "error": friendly_graph_error(exc)}


def _dispatch_document_map(task_id: str) -> None:
    """导入成功后投递文档地图生成；失败只告警，不影响导入结果。"""
    try:
        from app.tasks.import_tasks import build_document_map_task

        build_document_map_task.delay(task_id)
    except Exception:  # noqa: BLE001 - 地图是增强项，队列短暂不可用不能翻失败
        log.warning("文档地图任务投递失败：task_id=%s", task_id, exc_info=True)


def _summarize_document(
    db: Session, task: KnowledgeImportTask, result: "ParseResult"
) -> Optional[dict]:
    """向量化成功后的知识概览后置任务（文档 / 音视频 / 图片 OCR 通吃）。

    正文统一取解析出的 Markdown（音视频即转写文稿）。生成结果写进任务行的
    summary 可空列，状态写进 result_json。summary_service 对「环境未就绪」
    返回 skipped、对失败返回 failed，都不抛异常；这里再套一层 try/except 做
    最后保险——本函数的任何异常都不允许传导到导入主流程。
    """
    from app.services import summary_service

    try:
        if not (result.markdown or "").strip():
            return None  # 没有正文（理论上走不到，解析空正文不进成功路径）
        # 阶段提示放在生成期间：任务列表能看到「正在生成知识概览」；
        # 后续阶段（图谱 / 成功回写）会自然覆盖它
        update_progress(
            db, task, stage=IMPORT_STAGE_SUMMARIZING, progress=88,
            message="正在生成知识概览",
        )
        # 向导里用户可以指定一个「深度思考模型」来做知识概览（不指定就用全局
        # 默认记录）。取值放在 config 的 overview_model_id 上，和 enable_kg 同一处。
        config = _parse_config(task)
        # 只有**显式传 false** 才跳过。不传（老任务 / 旧前端）按开启处理 ——
        # 概览原本是恒开的，默认值改成关会把既有行为改掉
        if config.get("enable_overview") is False:
            log.info("知识概览按用户配置跳过：task_id=%s", task.task_id)
            return None
        raw_model_id = config.get("overview_model_id")
        try:
            overview_model_id = int(raw_model_id) if raw_model_id is not None else None
        except (TypeError, ValueError):
            # 值不合法就当没指定：概览走默认记录，比整条导入失败划算
            overview_model_id = None
        outcome, summary_text, key_points_json = summary_service.summarize_document(
            db,
            task_id=task.task_id,
            filename=task.filename,
            markdown=result.markdown,
            model_id=overview_model_id,
            tenant_id=ai_model_service.kb_tenant_id(db, task.kb_id),
        )
        if outcome.status == summary_service.SUMMARY_STATUS_BUILT:
            task.summary = summary_text
            # 结构化知识点（[{topic, core_concept, details}] 的 JSON 数组）与概览
            # 一起落库；模型没给出时列里写 NULL，展示层按「只有段落」处理
            task.key_points_json = key_points_json or None
        else:
            # 旧任务可能带着上一次运行的概览：重跑没生成（跳过/失败）时清掉，
            # 避免「新导入的内容」配着「上一次的概览」
            task.summary = None
            task.key_points_json = None
        return outcome.to_result()
    except Exception as exc:  # noqa: BLE001 - 总结绝不拖垮主流程，这是最后保险
        log.exception("内容总结后置任务异常：task_id=%s", task.task_id)
        return {"status": summary_service.SUMMARY_STATUS_FAILED,
                "error": str(exc).strip() or "处理失败"}


def _task_chunk_permission(db: Session, task: KnowledgeImportTask) -> dict:
    """任务 -> 向量/图谱写入用的权限标签。

    优先级：上传时任务行自己选的范围/可见性 > 所属知识库的设置 > 默认公开。
    查不到的值由 chunk_permission_from 兜底回落旧语义（默认租户 / 公开）。
    """
    from app.services import permission_service
    from app.models.knowledge import KnowledgeBase

    kb = db.get(KnowledgeBase, task.kb_id)
    scope_type = getattr(task, "scope_type", None) or (
        getattr(kb, "scope_type", None) if kb is not None else None
    )
    scope_id = getattr(task, "scope_id", None) or (
        getattr(kb, "scope_id", None) if kb is not None else None
    )
    visibility = getattr(task, "visibility", None) or (
        getattr(kb, "visibility", None) if kb is not None else None
    )
    return permission_service.chunk_permission_from(
        tenant_id=getattr(task, "tenant_id", None),
        owner_id=getattr(task, "owner_id", None),
        scope_type=scope_type,
        scope_id=scope_id,
        visibility=visibility,
    )


def _kg_requested(task: KnowledgeImportTask) -> bool:
    """任务配置有没有勾「构建知识图谱」。默认开启，显式 false 才关闭。

    宽松认布尔与 "true"/"1" 字符串；不传（老前端 / 直接调 API）按开启处理，
    与产品默认值一致。需要彻底停用时由 KG_BUILD_ENABLED 服务端总开关兜底。
    """
    value = _parse_config(task).get("enable_kg")
    if isinstance(value, bool):
        return value
    normalized = str(value or "").strip().lower()
    if not normalized:
        return True
    return normalized in {"true", "1", "yes"}



def _parse_document(
    task: KnowledgeImportTask,
    *,
    progress: Optional[Callable[[str, int, str], None]] = None,
    vlm_record: object = None,
) -> tuple["ParseResult", Path]:
    """执行文档解析，返回 (解析结果, 本地工作目录)。

    产物落在一个**一次性本地工作目录**里（docling / FunASR / ffmpeg 只认本地
    Path），目录由本函数创建并返回，调用方上传到对象存储后负责删除它。
    解析中途失败时本函数自己删掉工作目录再抛，不给调用方留半套产物。

    docling 体积较大，放在函数内部导入以免拖慢 API 进程启动。
    vlm_record 是模型中心登记的那条视觉模型记录，供画面理解取接口地址与密钥。
    """
    from app.services import document_parser

    # 原文档可能躺在对象存储：先解析成本地路径（minio=下载缓存，local=直取）。
    # 解析器 / FFmpeg / FunASR 都是本地文件消费者，这一步之后全部无感知
    local_source = resolve_source_path(task)
    if local_source is None:
        raise RuntimeError(
            f"原文档不可读（存储介质上找不到）：task_id={task.task_id} "
            f"key={getattr(task, 'storage_key', None)}"
        )
    work_dir = parsed_store.new_work_dir(str(task.output_dir))
    try:
        result = document_parser.parse_document(
            local_source,
            work_dir,
            _parse_config(task),
            progress=progress,
            vlm_record=vlm_record,
        )
    except BaseException:  # noqa: BLE001 - 含超时/中断，清理后原样抛出
        parsed_store.remove_work_dir(work_dir)
        raise
    return result, work_dir


def _persist_parsed_artifacts(
    task: KnowledgeImportTask,
    result: "ParseResult",
    work_dir: Path,
) -> "ParseResult":
    """把工作目录里的解析产物整目录上传到对象存储，并把结果里的路径改写为 key。

    整目录**递归**上传：视频抽帧在 `frames/` 子目录里，按已知文件清单会上漏。
    上传失败时 `upload_dir` 会先回滚已传对象再向上抛，交给 process_task 落成
    任务失败原因，不留半套产物。

    返回的 ParseResult 上 `markdown_path` / `image_paths` 已是 key **字符串**
    （不是 Path：Windows 下 str(Path) 会引入反斜杠，见 parsed_store 模块说明）。
    """
    from dataclasses import replace

    prefix = str(task.output_dir)
    parsed_store.upload_dir(work_dir, prefix=prefix)

    def to_key(path: Path) -> str:
        return parsed_store.key_for(prefix, Path(path).relative_to(work_dir))

    return replace(
        result,
        markdown_path=to_key(result.markdown_path),
        image_paths=[to_key(p) for p in result.image_paths],
    )


def _index_audio_segments(
    db: Session,
    task: KnowledgeImportTask,
    result: "ParseResult",
    embedding_config: Optional[EmbeddingConfig] = None,
    chunk_permission: Optional[dict] = None,
) -> Optional[object]:
    """音频转写产物向量化入库，返回索引 outcome（未启用向量化时为 None）。

    只有音频分支会带出 audio_segments；没配向量化服务（或总开关关掉）时直接跳过，
    好让还没搭 Milvus / bge-m3 的环境照样能导入音频。配了但写失败会抛异常，
    由调用方落到任务的失败原因里——「解析成功但没进向量库」的任务最容易埋坑。
    """
    if not result.audio_segments:
        return None

    from app.services import audio_indexer

    if not audio_indexer.is_configured(embedding_config):
        log.info(
            "未配置向量化（AUDIO_INDEX_ENABLED / 未解析到向量模型 / MILVUS_URI），"
            "跳过音频向量化：task_id=%s",
            task.task_id,
        )
        return None

    return audio_indexer.index_segments(
        kb_id=task.kb_id,
        task_id=task.task_id,
        filename=task.filename,
        segments=result.audio_segments,
        config=_parse_config(task),
        progress=_progress_callback(db, task),
        embedding_config=embedding_config,
        permission=chunk_permission,
    )


def _index_video_segments(
    db: Session,
    task: KnowledgeImportTask,
    result: "ParseResult",
    embedding_config: Optional[EmbeddingConfig] = None,
    chunk_permission: Optional[dict] = None,
) -> Optional[object]:
    """视频的转写文案与画面描述向量化入库，返回索引 outcome（未启用时为 None）。

    只有视频分支会带出 video_segments / visual_shots；没配向量化服务（或总开关
    关掉）时直接跳过，好让还没搭 Milvus / bge-m3 的环境照样能导入视频。
    配了但写失败会抛异常，理由同音频：解析成功却没进向量库最容易埋坑。
    """
    if not result.video_segments and not result.visual_shots:
        return None

    from app.services import video_indexer

    if not video_indexer.is_configured(embedding_config):
        log.info(
            "未配置向量化（VIDEO_INDEX_ENABLED / 未解析到向量模型 / MILVUS_URI），"
            "跳过视频向量化：task_id=%s",
            task.task_id,
        )
        return None

    return video_indexer.index_video(
        kb_id=task.kb_id,
        task_id=task.task_id,
        filename=task.filename,
        segments=result.video_segments,
        shots=result.visual_shots,
        config=_parse_config(task),
        progress=_progress_callback(db, task),
        embedding_config=embedding_config,
        permission=chunk_permission,
    )


def _index_document(
    db: Session,
    task: KnowledgeImportTask,
    result: "ParseResult",
    embedding_config: Optional[EmbeddingConfig] = None,
    chunk_permission: Optional[dict] = None,
) -> Optional[object]:
    """文档 / 图片 OCR 的正文向量化入库，返回索引 outcome（未启用时为 None）。

    只处理非音视频的文件——音视频有自己的时间轴分块链路（上面两个函数）。
    没配向量化服务（或总开关关掉）时直接跳过；配了但写失败会抛异常，
    理由同音视频：解析成功却没进向量库最容易埋坑。
    """
    # 音视频不再排除：其 ParseResult.markdown 就是 ASR 转写文本（深度模式
    # 还含画面描述），与文档正文 / 图片 OCR 同一入口参与图谱抽取；
    # 图片的 markdown 即 OCR 文本，原本就走这里
    if not result.markdown or not result.markdown.strip():
        return None

    from app.services import document_indexer

    if not document_indexer.is_configured(embedding_config):
        log.info(
            "未配置向量化（DOCUMENT_INDEX_ENABLED / 未解析到向量模型 / MILVUS_URI），"
            "跳过文档向量化：task_id=%s",
            task.task_id,
        )
        return None

    return document_indexer.index_markdown(
        kb_id=task.kb_id,
        task_id=task.task_id,
        filename=task.filename,
        markdown=result.markdown,
        config=_parse_config(task),
        progress=_progress_callback(db, task),
        embedding_config=embedding_config,
        # 问答对文档：一组问答一块，不走语义/定长切分（解析阶段已经放在 ParseResult 上）
        qa_pairs=result.qa_pairs,
        permission=chunk_permission,
    )
