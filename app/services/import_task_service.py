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
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Optional

from celery.exceptions import SoftTimeLimitExceeded
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.core.config import settings
from app.db.session import SessionLocal
from app.models.import_task import (
    IMPORT_STAGE_CHUNKING,
    IMPORT_STAGE_EMBEDDING,
    IMPORT_STAGE_FAILED,
    IMPORT_STAGE_INDEXING,
    IMPORT_STAGE_OCR,
    IMPORT_STAGE_PARSING,
    IMPORT_STAGE_SUCCESS,
    IMPORT_STAGE_TRANSCRIBING,
    IMPORT_STAGE_UNDERSTANDING_IMAGES,
    IMPORT_STATUS_FAILED,
    IMPORT_STATUS_PENDING,
    IMPORT_STATUS_PROCESSING,
    IMPORT_STATUS_SUCCESS,
    KnowledgeImportTask,
)
from app.models.url_source import UrlPage, UrlSource

from app.services import ai_model_service, embedding_client, milvus_client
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
    source_path: Path,
    output_dir: Path,
    config: str,
    url_source_id: Optional[int] = None,
    source_url: Optional[str] = None,
    canonical_url: Optional[str] = None,
    parent_task_id: Optional[str] = None,
    task_type: str = "document",
) -> KnowledgeImportTask:
    """登记一条待处理的导入任务（不提交事务，由调用方统一 commit）。"""
    task = KnowledgeImportTask(
        task_id=task_id,
        batch_id=batch_id,
        kb_id=kb_id,
        filename=filename,
        file_size=file_size,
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
    )
    db.add(task)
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
    parent_dir = (
        Path(settings.PARSED_DIR) / f"url_{source.id}" / f"parent_{parent_task_id}"
    )
    parent = create_task(
        db,
        kb_id=source.kb_id,
        batch_id=batch_id,
        task_id=parent_task_id,
        filename=f"URL: {source.root_url}"[:255],
        file_size=0,
        source_path=parent_dir / "source.url",
        output_dir=parent_dir,
        config=source.config,
        url_source_id=source.id,
        source_url=source.root_url,
        canonical_url=source.root_url,
        task_type="url_source",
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
) -> tuple[list[KnowledgeImportTask], int]:
    """按知识库分页查询任务，并支持批次/来源/状态过滤。"""
    filters = [KnowledgeImportTask.kb_id == kb_id]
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
    """尽力清掉任务落盘的上传文件与解析产物；删不掉只记日志，不阻塞删除记录。"""
    source = _resolve_within(task.source_path, Path(settings.UPLOAD_DIR))
    if source and source.is_file():
        try:
            source.unlink()
        except OSError:
            log.warning("上传文件删除失败：%s", source, exc_info=True)

    output = _resolve_within(task.output_dir, Path(settings.PARSED_DIR))
    if output and output.is_dir():
        shutil.rmtree(output, ignore_errors=True)


def delete_task(db: Session, task: KnowledgeImportTask) -> None:
    """删除一条导入任务：先清文件，再删记录。

    `pending` 的任务队列里可能还有消息，worker 领取时查不到任务行会走
    CLAIM_NOT_FOUND 丢弃，不会出错；`processing` 的任务由调用方拦住，
    因为那时 worker 正在读这些文件。
    """
    _remove_task_files(task)
    if settings.MILVUS_URI.strip():
        try:
            milvus_client.delete_by_task(task.task_id)
        except Exception:  # noqa: BLE001 - database row deletion must still complete
            log.warning("删除任务向量失败：task_id=%s", task.task_id, exc_info=True)
    db.delete(task)
    db.commit()


def mark_failed(db: Session, task: KnowledgeImportTask, message: str) -> None:
    """把任务置为失败并记录原因。"""
    task.status = IMPORT_STATUS_FAILED
    task.current_stage = IMPORT_STAGE_FAILED
    task.stage_message = "处理失败"
    task.error_message = message[:2000]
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

        try:
            update_progress(
                db, task, stage=IMPORT_STAGE_PARSING, progress=10, message="正在解析文件"
            )
            # 本库实际使用的向量模型：知识库显式配置优先，其次模型中心的默认
            # 向量模型，都没有时 embedding_config 为 None，走 settings 兜底
            embedding_model = ai_model_service.resolve_kb_embedding_model(db, task.kb_id)
            embedding_config = (
                embedding_client.config_from_model(embedding_model)
                if embedding_model is not None
                else None
            )
            result = _parse_document(task, progress=_progress_callback(db, task))
            audio_outcome = _index_audio_segments(db, task, result, embedding_config)
            video_outcome = _index_video_segments(db, task, result, embedding_config)
            doc_outcome = _index_document(db, task, result, embedding_config)
            # 结果详情（分块/向量数量、使用的模型）只在成功路径落库；失败任务
            # 的详情就是失败原因本身，由 error_message 承担
            task.result_json = _build_result_json(
                result,
                doc_outcome=doc_outcome,
                audio_outcome=audio_outcome,
                video_outcome=video_outcome,
                embedding_model_name=(
                    embedding_model.model_name
                    if embedding_model is not None
                    else settings.EMBEDDING_MODEL
                ),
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
            _mark_task_failed(db, task, f"{type(exc).__name__}: {exc}")
            return RESULT_FAILED

        task.status = IMPORT_STATUS_SUCCESS
        task.current_stage = IMPORT_STAGE_SUCCESS
        task.progress = 100
        task.stage_message = "导入完成"
        task.error_message = None
        task.markdown_path = str(result.markdown_path)
        task.image_paths_json = json.dumps(
            [str(p) for p in result.image_paths], ensure_ascii=False
        )
        task.finished_at = datetime.now()
        db.commit()
        _refresh_url_page_after_task(db, task, success=True)
        _refresh_url_parent(db, task)
        return RESULT_SUCCESS
    finally:
        db.close()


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


def _build_result_json(
    parse_result,
    *,
    doc_outcome: Optional[object],
    audio_outcome: Optional[object],
    video_outcome: Optional[object],
    embedding_model_name: str,
) -> str:
    """汇总任务结果详情：分块/向量数量与各阶段使用的模型，成功后落库供结果详情展示。

    三条索引链路（文档/音频/视频）对单个任务互斥，谁返回了 outcome 就用谁的计数；
    都为 None 说明未启用向量化，数量留空而不是凑一个 0。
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
    return json.dumps(
        {"chunk_count": chunk_count, "vector_count": vector_count, "models": models},
        ensure_ascii=False,
    )


# document_parser 把配图文字写成「> **标签**：内容」引用块，紧跟在图片链接后面。
# 抽取按同一格式读回，两处格式必须一起改
_PICTURE_TEXT_RE = re.compile(r"^>\s*\*\*(.+?)\*\*：\s*(.*)$")
_IMAGE_LINK_RE = re.compile(r"!\[[^\]]*\]\(([^)]+)\)")


def extract_picture_texts(markdown: str) -> list[dict[str, Optional[str]]]:
    """从解析后的 Markdown 里抽取配图 OCR / 深度理解内容，供结果详情单独展示。

    返回 [{image: 图片文件名|null, label: 标签, text: 内容}]；图片名取自最近
    一次出现的图片链接，识别不到时为 None。
    """
    items: list[dict[str, Optional[str]]] = []
    current_image: Optional[str] = None
    for line in markdown.splitlines():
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


def task_markdown_file(task: KnowledgeImportTask) -> Optional[Path]:
    """把任务记录的 Markdown 路径解析成受控目录内真实存在的文件，防越界读取。"""
    path = _resolve_within(task.markdown_path, Path(settings.PARSED_DIR))
    return path if path and path.is_file() else None


def task_image_file(task: KnowledgeImportTask, index: int) -> Optional[Path]:
    """按序号取任务的图片产物，同样限制在受控目录内。"""
    paths = task.image_paths
    if index < 0 or index >= len(paths):
        return None
    path = _resolve_within(paths[index], Path(settings.PARSED_DIR))
    return path if path and path.is_file() else None


def task_source_file(task: KnowledgeImportTask) -> Optional[Path]:
    """任务的原始文件：上传件在 UPLOAD_DIR，URL 页面/附件落盘在 PARSED_DIR。

    两处都按受控目录校验，越界路径一律不返回。
    """
    for root in (Path(settings.UPLOAD_DIR), Path(settings.PARSED_DIR)):
        path = _resolve_within(task.source_path, root)
        if path and path.is_file():
            return path
    return None


def _parse_document(
    task: KnowledgeImportTask,
    *,
    progress: Optional[Callable[[str, int, str], None]] = None,
) -> "ParseResult":
    """执行文档解析，返回解析结果。

    docling 体积较大，放在函数内部导入以免拖慢 API 进程启动。
    """
    from app.services import document_parser

    return document_parser.parse_document(
        Path(task.source_path),
        Path(task.output_dir),
        _parse_config(task),
        progress=progress,
    )


def _index_audio_segments(
    db: Session,
    task: KnowledgeImportTask,
    result: "ParseResult",
    embedding_config: Optional[EmbeddingConfig] = None,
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
            "未配置向量化（AUDIO_INDEX_ENABLED / EMBEDDING_API_BASE / MILVUS_URI），"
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
    )


def _index_video_segments(
    db: Session,
    task: KnowledgeImportTask,
    result: "ParseResult",
    embedding_config: Optional[EmbeddingConfig] = None,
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
            "未配置向量化（VIDEO_INDEX_ENABLED / EMBEDDING_API_BASE / MILVUS_URI），"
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
    )


def _index_document(
    db: Session,
    task: KnowledgeImportTask,
    result: "ParseResult",
    embedding_config: Optional[EmbeddingConfig] = None,
) -> Optional[object]:
    """文档 / 图片 OCR 的正文向量化入库，返回索引 outcome（未启用时为 None）。

    只处理非音视频的文件——音视频有自己的时间轴分块链路（上面两个函数）。
    没配向量化服务（或总开关关掉）时直接跳过；配了但写失败会抛异常，
    理由同音视频：解析成功却没进向量库最容易埋坑。
    """
    from app.services.document_formats import is_audio, is_video

    if is_audio(task.filename) or is_video(task.filename):
        return None
    if not result.markdown or not result.markdown.strip():
        return None

    from app.services import document_indexer

    if not document_indexer.is_configured(embedding_config):
        log.info(
            "未配置向量化（DOCUMENT_INDEX_ENABLED / EMBEDDING_API_BASE / MILVUS_URI），"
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
    )
