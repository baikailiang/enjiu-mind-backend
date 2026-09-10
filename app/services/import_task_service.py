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
import shutil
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
        status=IMPORT_STATUS_PENDING,
        image_paths_json="[]",
        attempt_count=0,
    )
    db.add(task)
    return task


def list_by_kb(
    db: Session,
    kb_id: int,
    *,
    page: int = 1,
    page_size: int = 10,
) -> tuple[list[KnowledgeImportTask], int]:
    """按知识库分页查询导入任务，最新提交的排在前面。"""
    stmt = select(KnowledgeImportTask).where(KnowledgeImportTask.kb_id == kb_id)
    total: int = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    items = db.scalars(
        stmt.order_by(KnowledgeImportTask.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    ).all()
    return list(items), total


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
    mark_failed(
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
            result = _parse_document(task, progress=_progress_callback(db, task))
            _index_audio_segments(db, task, result)
            _index_video_segments(db, task, result)
            _index_document(db, task, result)
        except SoftTimeLimitExceeded:
            log.error("导入任务解析超时：task_id=%s", task_id)
            mark_failed(
                db,
                task,
                f"解析超时（超过 {settings.CELERY_TASK_SOFT_TIME_LIMIT} 秒）",
            )
            return RESULT_TIMEOUT
        except Exception as exc:  # noqa: BLE001 - 任何解析异常都落到任务状态上
            log.exception("导入任务解析失败：task_id=%s", task_id)
            mark_failed(db, task, f"{type(exc).__name__}: {exc}")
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
    db: Session, task: KnowledgeImportTask, result: "ParseResult"
) -> int:
    """音频转写产物向量化入库，返回写入的分块数。

    只有音频分支会带出 audio_segments；没配向量化服务（或总开关关掉）时直接跳过，
    好让还没搭 Milvus / bge-m3 的环境照样能导入音频。配了但写失败会抛异常，
    由调用方落到任务失败原因里——「解析成功但没进向量库」的任务最容易埋坑。
    """
    if not result.audio_segments:
        return 0

    from app.services import audio_indexer

    if not audio_indexer.is_configured():
        log.info(
            "未配置向量化（AUDIO_INDEX_ENABLED / EMBEDDING_API_BASE / MILVUS_URI），"
            "跳过音频向量化：task_id=%s",
            task.task_id,
        )
        return 0

    outcome = audio_indexer.index_segments(
        kb_id=task.kb_id,
        task_id=task.task_id,
        filename=task.filename,
        segments=result.audio_segments,
        config=_parse_config(task),
        progress=_progress_callback(db, task),
    )
    return outcome.chunk_count


def _index_video_segments(
    db: Session, task: KnowledgeImportTask, result: "ParseResult"
) -> int:
    """视频的转写文案与画面描述向量化入库，返回写入的分块数。

    只有视频分支会带出 video_segments / visual_shots；没配向量化服务（或总开关
    关掉）时直接跳过，好让还没搭 Milvus / bge-m3 的环境照样能导入视频。
    配了但写失败会抛异常，理由同音频：解析成功却没进向量库最容易埋坑。
    """
    if not result.video_segments and not result.visual_shots:
        return 0

    from app.services import video_indexer

    if not video_indexer.is_configured():
        log.info(
            "未配置向量化（VIDEO_INDEX_ENABLED / EMBEDDING_API_BASE / MILVUS_URI），"
            "跳过视频向量化：task_id=%s",
            task.task_id,
        )
        return 0

    outcome = video_indexer.index_video(
        kb_id=task.kb_id,
        task_id=task.task_id,
        filename=task.filename,
        segments=result.video_segments,
        shots=result.visual_shots,
        config=_parse_config(task),
        progress=_progress_callback(db, task),
    )
    return outcome.total


def _index_document(
    db: Session, task: KnowledgeImportTask, result: "ParseResult"
) -> int:
    """文档 / 图片 OCR 的正文向量化入库，返回写入的分块数。

    只处理非音视频的文件——音视频有自己的时间轴分块链路（上面两个函数）。
    没配向量化服务（或总开关关掉）时直接跳过；配了但写失败会抛异常，
    理由同音视频：解析成功却没进向量库最容易埋坑。
    """
    from app.services.document_formats import is_audio, is_video

    if is_audio(task.filename) or is_video(task.filename):
        return 0
    if not result.markdown or not result.markdown.strip():
        return 0

    from app.services import document_indexer

    if not document_indexer.is_configured():
        log.info(
            "未配置向量化（DOCUMENT_INDEX_ENABLED / EMBEDDING_API_BASE / MILVUS_URI），"
            "跳过文档向量化：task_id=%s",
            task.task_id,
        )
        return 0

    outcome = document_indexer.index_markdown(
        kb_id=task.kb_id,
        task_id=task.task_id,
        filename=task.filename,
        markdown=result.markdown,
        config=_parse_config(task),
        progress=_progress_callback(db, task),
    )
    return outcome.chunk_count
