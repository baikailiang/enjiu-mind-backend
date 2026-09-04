"""
知识库管理接口。
"""
import logging
import shutil
import uuid
from datetime import datetime
from pathlib import Path
from typing import Annotated, Optional

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    Query,
    UploadFile,
    status,
)
from sqlalchemy.orm import Session

from app.api.deps import get_current_active_user, get_db
from app.core.config import settings
from app.models.import_task import IMPORT_STATUS_PROCESSING
from app.models.user import User
from app.schemas.import_task import (
    ImportTask,
    ImportTaskCreateResponse,
    ImportTaskListResponse,
    SkippedFile,
)
from app.schemas.knowledge import (
    DocTrendPoint,
    KnowledgeBase,
    KnowledgeBaseCreate,
    KnowledgeBaseDocStats,
    KnowledgeBaseListResponse,
    KnowledgeBaseStats,
    KnowledgeBaseUpdate,
)
from app.services import document_formats, import_task_service, knowledge_service
from app.tasks.import_tasks import run_import_task

log = logging.getLogger(__name__)

# 上传文件落盘的分块大小。一次导入可能同时上传多个大视频，
# 整份读进内存会把 API 进程撑爆，所以按块拷贝
UPLOAD_CHUNK_SIZE = 1024 * 1024

router = APIRouter(prefix="/knowledge", tags=["知识库"])


def _to_schema(kb, doc_count: int) -> KnowledgeBase:
    """把 ORM 对象转成响应体，并用真实文档数覆盖恒为 0 的 doc_count 列。"""
    return KnowledgeBase.model_validate(kb).model_copy(update={"doc_count": doc_count})


def _reject_duplicate_name(
    db: Session, name: str, *, exclude_id: Optional[int] = None
) -> None:
    """名称重复时直接 409。

    这里是服务层校验，并发创建同名仍有极小的竞态窗口；真要杜绝需要给
    knowledge_bases.name 加唯一索引（现有数据可能已有重名，得先清理再迁移）。
    """
    if knowledge_service.get_by_name(db, name, exclude_id=exclude_id):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"已存在同名知识库「{name}」",
        )


@router.get(
    "",
    response_model=KnowledgeBaseListResponse,
    summary="获取知识库列表",
)
def list_knowledge_bases(
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
    keyword: Optional[str] = Query(default=None, max_length=100, description="搜索关键词"),
    page: int = Query(default=1, ge=1, description="页码"),
    page_size: int = Query(default=20, ge=1, le=100, description="每页数量"),
) -> KnowledgeBaseListResponse:
    items, total = knowledge_service.list_knowledge_bases(
        db, keyword=keyword, page=page, page_size=page_size
    )
    doc_counts = knowledge_service.count_docs_by_kb(db, [kb.id for kb in items])
    return KnowledgeBaseListResponse(
        items=[_to_schema(kb, doc_counts.get(kb.id, 0)) for kb in items],
        total=total,
    )


@router.post(
    "",
    response_model=KnowledgeBase,
    status_code=status.HTTP_201_CREATED,
    summary="创建知识库",
)
def create_knowledge_base(
    kb_in: KnowledgeBaseCreate,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
) -> KnowledgeBase:
    _reject_duplicate_name(db, kb_in.name)
    kb = knowledge_service.create(db, kb_in=kb_in)
    # 刚创建，还没有任何文档
    return _to_schema(kb, 0)


@router.get(
    "/stats",
    response_model=KnowledgeBaseStats,
    summary="获取知识库概览统计",
)
def get_knowledge_base_stats(
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
) -> KnowledgeBaseStats:
    """列表接口分页后，概览数字不能再由前端按当前页汇总，统一走这里。

    注意：本路由必须声明在 `/{kb_id}` 之前，否则 "stats" 会被当成 kb_id 解析。
    """
    stats = knowledge_service.get_stats(db)
    return KnowledgeBaseStats(
        kb_total=stats.kb_total,
        doc_total=stats.doc_total,
        doc_today=stats.doc_today,
        last_updated_at=stats.last_updated_at,
        doc_trend=[DocTrendPoint(date=d, count=c) for d, c in stats.doc_trend],
    )


@router.get(
    "/{kb_id}",
    response_model=KnowledgeBase,
    summary="获取知识库详情",
)
def get_knowledge_base(
    kb_id: int,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
) -> KnowledgeBase:
    kb = knowledge_service.get_by_id(db, kb_id)
    if not kb:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="知识库不存在",
        )
    doc_counts = knowledge_service.count_docs_by_kb(db, [kb.id])
    return _to_schema(kb, doc_counts.get(kb.id, 0))


@router.get(
    "/{kb_id}/stats",
    response_model=KnowledgeBaseDocStats,
    summary="获取单个知识库的文档统计汇总",
)
def get_knowledge_base_doc_stats(
    kb_id: int,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
) -> KnowledgeBaseDocStats:
    kb = knowledge_service.get_by_id(db, kb_id)
    if not kb:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="知识库不存在",
        )
    stats = knowledge_service.get_doc_stats(db, kb_id)
    # 「最近更新」取两者较晚的一个：改名/改描述会动知识库行，导入文档只会动任务行
    last_activity_at = kb.updated_at
    if stats.last_task_at and stats.last_task_at > last_activity_at:
        last_activity_at = stats.last_task_at
    return KnowledgeBaseDocStats(
        kb_id=kb_id,
        doc_total=stats.doc_total,
        doc_today=stats.doc_today,
        importing=stats.importing,
        failed=stats.failed,
        total_size=stats.total_size,
        last_imported_at=stats.last_imported_at,
        last_activity_at=last_activity_at,
        created_at=kb.created_at,
        doc_trend=[DocTrendPoint(date=d, count=c) for d, c in stats.doc_trend],
    )


@router.put(
    "/{kb_id}",
    response_model=KnowledgeBase,
    summary="编辑知识库",
)
def update_knowledge_base(
    kb_id: int,
    kb_in: KnowledgeBaseUpdate,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
) -> KnowledgeBase:
    kb = knowledge_service.get_by_id(db, kb_id)
    if not kb:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="知识库不存在",
        )
    _reject_duplicate_name(db, kb_in.name, exclude_id=kb_id)
    kb = knowledge_service.update(db, kb, kb_in)
    doc_counts = knowledge_service.count_docs_by_kb(db, [kb.id])
    return _to_schema(kb, doc_counts.get(kb.id, 0))


@router.delete(
    "/{kb_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="删除知识库",
)
def delete_knowledge_base(
    kb_id: int,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
) -> None:
    kb = knowledge_service.get_by_id(db, kb_id)
    if not kb:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="知识库不存在",
        )
    knowledge_service.delete(db, kb)


@router.post(
    "/{kb_id}/documents",
    response_model=ImportTaskCreateResponse,
    status_code=status.HTTP_202_ACCEPTED,
    summary="导入知识文档",
)
def import_knowledge_documents(
    kb_id: int,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
    files: list[UploadFile] = File(default=[], description="上传的文件列表"),
    url: Optional[str] = Form(default=None, description="网页链接"),
    config: str = Form(default="{}", description="解析与索引配置（JSON 字符串）"),
) -> ImportTaskCreateResponse:
    """接收上传文件、登记导入任务后立即返回，文档解析在后台异步执行。"""
    kb = knowledge_service.get_by_id(db, kb_id)
    if not kb:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="知识库不存在",
        )

    if not files:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="请至少上传一个文件",
        )

    upload_base = Path(settings.UPLOAD_DIR) / f"kb_{kb_id}"
    parsed_base = Path(settings.PARSED_DIR) / f"kb_{kb_id}"
    upload_base.mkdir(parents=True, exist_ok=True)

    batch_id = uuid.uuid4().hex
    tasks = []
    skipped: list[SkippedFile] = []
    # 已落盘的文件：任务行还没 commit 就出错时要把它们删掉，别留一堆孤儿文件
    written_paths: list[Path] = []

    try:
        for file in files:
            filename = file.filename or ""
            reason = document_formats.rejection_reason(filename)
            if reason:
                # 一批里有一个格式不支持，不该让其余文件也进不来——
                # 记下原因跳过，最后在响应里逐个告诉前端
                log.info("跳过不支持的文件：%s（%s）", filename, reason)
                skipped.append(SkippedFile(filename=filename, reason=reason))
                continue

            task_id = uuid.uuid4().hex
            timestamp = datetime.now().strftime("%Y%m%d%H%M%S")
            safe_name = Path(filename).name
            upload_path = upload_base / f"{timestamp}_{task_id}_{safe_name}"

            try:
                # 分块拷贝而不是 file.file.read()：一次传几个大视频时，
                # 整份读进内存会把 API 进程直接撑爆
                with open(upload_path, "wb") as target:
                    shutil.copyfileobj(file.file, target, UPLOAD_CHUNK_SIZE)
                written_paths.append(upload_path)
                file_size = upload_path.stat().st_size
            except OSError as exc:
                log.exception("上传文件落盘失败：%s", filename)
                upload_path.unlink(missing_ok=True)
                skipped.append(
                    SkippedFile(
                        filename=filename, reason=f"文件保存失败：{type(exc).__name__}"
                    )
                )
                continue

            tasks.append(
                import_task_service.create_task(
                    db,
                    kb_id=kb_id,
                    batch_id=batch_id,
                    task_id=task_id,
                    filename=filename,
                    file_size=file_size,
                    source_path=upload_path,
                    output_dir=parsed_base / task_id,
                    config=config,
                )
            )

        # 一个都没登记成功：要么全是不支持的格式，要么全都存不下来
        if not tasks:
            detail = "；".join(f"{s.filename}：{s.reason}" for s in skipped)
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=detail or "没有可导入的文件",
            )

        # 任务全部登记成功后再提交，避免中途报错留下半批记录。
        # 必须先 commit 再投递，否则 worker 可能先跑起来却查不到任务行
        db.commit()
    except Exception:
        # commit 之前出任何问题，把这一批已经写进磁盘的文件清掉
        db.rollback()
        for path in written_paths:
            path.unlink(missing_ok=True)
        raise

    dispatched, failed = [], []
    for task in tasks:
        try:
            run_import_task.delay(task.task_id)
            dispatched.append(task)
        except Exception as exc:  # noqa: BLE001 - 队列不可用时降级为失败任务
            log.exception("导入任务投递失败：task_id=%s", task.task_id)
            import_task_service.mark_failed(
                db, task, f"任务投递失败，消息队列不可用：{type(exc).__name__}: {exc}"
            )
            failed.append(task)

    # 一条都没投出去，说明队列整体不可用，直接报错而不是让用户对着一屏失败任务发愁
    if not dispatched:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="任务队列不可用，请稍后重试或联系管理员检查 Redis / Celery worker",
        )

    message = "导入任务已提交，正在后台解析"
    parts: list[str] = []
    if failed:
        parts.append(f"{len(failed)} 个投递失败")
    if skipped:
        parts.append(f"{len(skipped)} 个文件已跳过")
    if parts:
        message = f"{len(dispatched)} 个任务已提交，" + "，".join(parts)

    return ImportTaskCreateResponse(
        message=message,
        batch_id=batch_id,
        tasks=[ImportTask.model_validate(t) for t in tasks],
        skipped=skipped,
    )


@router.get(
    "/{kb_id}/import-tasks",
    response_model=ImportTaskListResponse,
    summary="获取知识库导入任务列表",
)
def list_knowledge_import_tasks(
    kb_id: int,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
    page: int = Query(default=1, ge=1, description="页码"),
    page_size: int = Query(default=10, ge=1, le=100, description="每页数量"),
) -> ImportTaskListResponse:
    kb = knowledge_service.get_by_id(db, kb_id)
    if not kb:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="知识库不存在",
        )

    items, total = import_task_service.list_by_kb(
        db, kb_id, page=page, page_size=page_size
    )
    return ImportTaskListResponse(
        items=[ImportTask.model_validate(t) for t in items],
        total=total,
        page=page,
        page_size=page_size,
    )


@router.delete(
    "/{kb_id}/import-tasks/{task_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="删除知识库导入任务",
)
def delete_knowledge_import_task(
    kb_id: int,
    task_id: str,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
) -> None:
    """删除一条导入记录，同时清掉它落盘的上传文件与解析产物。不可恢复。"""
    kb = knowledge_service.get_by_id(db, kb_id)
    if not kb:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="知识库不存在",
        )

    task = import_task_service.get_by_task_id(db, task_id)
    # 校验归属：不能拿 A 知识库的 id 去删 B 知识库的任务
    if not task or task.kb_id != kb_id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="导入任务不存在",
        )

    # worker 正在读这些文件，删了会让解析中途炸掉
    if task.status == IMPORT_STATUS_PROCESSING:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="该文档正在解析中，请等待解析结束后再删除",
        )

    import_task_service.delete_task(db, task)
