"""
知识库管理接口。
"""
import json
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
from fastapi.responses import FileResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.api.deps import get_current_active_user, get_db
from app.core.config import settings
from app.models.import_task import IMPORT_STATUS_PROCESSING, KnowledgeImportTask
from app.models.url_source import UrlPage, UrlSource
from app.models.user import User
from app.schemas.import_task import (
    ImportBatchSummary,
    ImportTask,
    ImportTaskCreateResponse,
    ImportTaskListResponse,
    ImportCapabilitiesResponse,
    SkippedFile,
    UrlConfigOptionsResponse,
    UrlPageListResponse,
    UrlPageResponse,
    UrlSourceResponse,
    UrlSourceUpdate,
    ImportTaskResultDetail,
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
from app.services import ai_model_service, document_formats, import_capabilities, import_task_service, knowledge_service, url_crawler
from app.tasks.import_tasks import run_import_task, run_url_source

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
    try:
        kb = knowledge_service.create(db, kb_in=kb_in)
    except ai_model_service.ModelValidationError as exc:
        # 向量模型必选、且必须是启用中的向量模型（见 _validate_embedding_model）
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
        ) from exc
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
    try:
        kb = knowledge_service.update(db, kb, kb_in)
    except ai_model_service.ModelValidationError as exc:
        # 换绑的向量模型必须是启用中的向量模型（见 _validate_embedding_model）
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
        ) from exc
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

    if not files and not (url and url.strip()):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="请至少上传一个文件或输入一个网页链接",
        )

    has_url = bool(url and url.strip())
    try:
        parsed_config = json.loads(config or "{}")
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail="config 必须是合法 JSON") from exc
    if not isinstance(parsed_config, dict):
        raise HTTPException(status_code=400, detail="config 必须是 JSON 对象")

    # 一次上传可能同时带文件和链接，两条链路消费的是互不重叠的配置：
    # 按来源各取自己那一份，任何两边都不消费的键直接拒绝，而不是静默忽略。
    try:
        url_config = (
            import_capabilities.split_config(parsed_config, modality="url")
            if has_url
            else {}
        )
        file_config = (
            import_capabilities.split_config(parsed_config, modality="file")
            if files
            else {}
        )
        import_capabilities.reject_unconsumed_keys(
            parsed_config, has_url=has_url, has_files=bool(files)
        )
        if has_url:
            url_config = url_crawler.validate_url_config(url_config)
        file_config = import_capabilities.validate_file_config(file_config)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    file_config_json = json.dumps(file_config, ensure_ascii=False)

    url_source: Optional[UrlSource] = None
    parent_task: Optional[KnowledgeImportTask] = None
    batch_id = uuid.uuid4().hex
    if has_url:
        try:
            normalized_url = url_crawler.validate_url(
                url, allow_private_hosts=settings.URL_ALLOW_PRIVATE_HOSTS
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        frequency = str(url_config.get("syncFrequency", "manual"))
        url_source = UrlSource(
            kb_id=kb_id,
            root_url=normalized_url,
            config=json.dumps(url_config, ensure_ascii=False),
            sync_frequency=frequency,
            enabled=True,
            batch_id=batch_id,
            next_sync_at=url_crawler.next_sync_at(frequency),
        )
        db.add(url_source)
        db.flush()
        parent_task = import_task_service.create_url_parent_task(
            db,
            url_source,
            batch_id=batch_id,
        )

    upload_base = Path(settings.UPLOAD_DIR) / f"kb_{kb_id}"
    parsed_base = Path(settings.PARSED_DIR) / f"kb_{kb_id}"
    upload_base.mkdir(parents=True, exist_ok=True)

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
                    config=file_config_json,
                )
            )

        # 一个都没登记成功：只有 URL 时允许由 URL 来源任务负责后续抓取。
        if not tasks and url_source is None:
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
    if url_source is not None:
        try:
            run_url_source.delay(url_source.id, batch_id)
            dispatched.append(url_source)
        except Exception as exc:  # noqa: BLE001 - queue outage is reported consistently
            log.exception("URL 抓取任务投递失败：source_id=%s", url_source.id)
            import_task_service.fail_url_batch(
                db,
                source_id=url_source.id,
                batch_id=batch_id,
                message=f"任务投递失败：{type(exc).__name__}: {exc}",
            )
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="任务队列不可用，请稍后重试或联系管理员检查 Redis / Celery worker",
            ) from exc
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
    if url_source is not None:
        parts.append("URL 抓取任务已提交")
    if parts:
        message = f"{len(dispatched)} 个任务已提交，" + "，".join(parts)

    return ImportTaskCreateResponse(
        message=message,
        batch_id=batch_id,
        tasks=[ImportTask.model_validate(t) for t in tasks],
        url_source_id=url_source.id if url_source else None,
        parent_task_id=parent_task.task_id if parent_task else None,
        progress_url=f"/knowledge/{kb_id}/import-batches/{batch_id}",
        skipped=skipped,
    )


@router.get(
    "/{kb_id}/import-capabilities",
    response_model=ImportCapabilitiesResponse,
    summary="获取知识导入能力清单",
)
def list_import_capabilities(
    kb_id: int,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
) -> ImportCapabilitiesResponse:
    if not knowledge_service.get_by_id(db, kb_id):
        raise HTTPException(status_code=404, detail="知识库不存在")
    return ImportCapabilitiesResponse(items=import_capabilities.import_capabilities())


@router.get(
    "/{kb_id}/url-config-options",
    response_model=UrlConfigOptionsResponse,
    summary="获取 URL 高级配置支持情况",
)
def list_url_config_options(
    kb_id: int,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
) -> UrlConfigOptionsResponse:
    if not knowledge_service.get_by_id(db, kb_id):
        raise HTTPException(status_code=404, detail="知识库不存在")
    return UrlConfigOptionsResponse(items=url_crawler.url_config_options())


@router.get(
    "/{kb_id}/url-sources",
    response_model=list[UrlSourceResponse],
    summary="获取 URL 来源列表",
)
def list_url_sources(
    kb_id: int,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
) -> list[UrlSourceResponse]:
    if not knowledge_service.get_by_id(db, kb_id):
        raise HTTPException(status_code=404, detail="知识库不存在")
    sources = db.scalars(
        select(UrlSource).where(UrlSource.kb_id == kb_id).order_by(UrlSource.id.desc())
    ).all()
    return [UrlSourceResponse.model_validate(source) for source in sources]


@router.get(
    "/{kb_id}/url-sources/{source_id}",
    response_model=UrlSourceResponse,
    summary="获取 URL 来源详情",
)
def get_url_source(
    kb_id: int,
    source_id: int,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
) -> UrlSourceResponse:
    source = db.scalar(select(UrlSource).where(UrlSource.id == source_id, UrlSource.kb_id == kb_id))
    if source is None:
        raise HTTPException(status_code=404, detail="URL 来源不存在")
    return UrlSourceResponse.model_validate(source)


@router.patch(
    "/{kb_id}/url-sources/{source_id}",
    response_model=UrlSourceResponse,
    summary="修改 URL 来源配置",
)
def update_url_source(
    kb_id: int,
    source_id: int,
    source_in: UrlSourceUpdate,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
) -> UrlSourceResponse:
    source = db.scalar(select(UrlSource).where(UrlSource.id == source_id, UrlSource.kb_id == kb_id))
    if source is None:
        raise HTTPException(status_code=404, detail="URL 来源不存在")
    if source_in.root_url is not None:
        try:
            source.root_url = url_crawler.validate_url(
                source_in.root_url, allow_private_hosts=settings.URL_ALLOW_PRIVATE_HOSTS
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    if source_in.config is not None:
        try:
            parsed = json.loads(source_in.config)
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail="config 必须是合法 JSON") from exc
        if not isinstance(parsed, dict):
            raise HTTPException(status_code=400, detail="config 必须是 JSON 对象")
        try:
            parsed = url_crawler.validate_url_config(parsed)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        source.config = json.dumps(parsed, ensure_ascii=False)
    if source_in.sync_frequency is not None:
        source.sync_frequency = source_in.sync_frequency
        source.next_sync_at = url_crawler.next_sync_at(source.sync_frequency)
    db.commit()
    db.refresh(source)
    return UrlSourceResponse.model_validate(source)


@router.post(
    "/{kb_id}/url-sources/{source_id}/enable",
    response_model=UrlSourceResponse,
    summary="启用 URL 来源",
)
def enable_url_source(
    kb_id: int,
    source_id: int,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
) -> UrlSourceResponse:
    source = db.scalar(select(UrlSource).where(UrlSource.id == source_id, UrlSource.kb_id == kb_id))
    if source is None:
        raise HTTPException(status_code=404, detail="URL 来源不存在")
    source.enabled = True
    db.commit()
    db.refresh(source)
    return UrlSourceResponse.model_validate(source)


@router.post(
    "/{kb_id}/url-sources/{source_id}/disable",
    response_model=UrlSourceResponse,
    summary="禁用 URL 来源",
)
def disable_url_source(
    kb_id: int,
    source_id: int,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
) -> UrlSourceResponse:
    source = db.scalar(select(UrlSource).where(UrlSource.id == source_id, UrlSource.kb_id == kb_id))
    if source is None:
        raise HTTPException(status_code=404, detail="URL 来源不存在")
    source.enabled = False
    db.commit()
    db.refresh(source)
    return UrlSourceResponse.model_validate(source)


@router.post(
    "/{kb_id}/url-sources/{source_id}/sync",
    response_model=ImportTaskCreateResponse,
    status_code=status.HTTP_202_ACCEPTED,
    summary="手动同步 URL 来源",
)
def sync_url_source(
    kb_id: int,
    source_id: int,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
) -> ImportTaskCreateResponse:
    source = db.scalar(
        select(UrlSource)
        .where(UrlSource.id == source_id, UrlSource.kb_id == kb_id)
        .with_for_update()
    )
    if source is None:
        raise HTTPException(status_code=404, detail="URL 来源不存在")
    if not source.enabled:
        raise HTTPException(status_code=409, detail="URL 来源已禁用")
    if source.active_batch_id:
        raise HTTPException(status_code=409, detail="该 URL 来源已有同步任务正在运行")
    batch_id = uuid.uuid4().hex
    source.next_sync_at = None
    parent_task = import_task_service.create_url_parent_task(
        db,
        source,
        batch_id=batch_id,
    )
    db.commit()
    try:
        run_url_source.delay(source.id, batch_id)
    except Exception as exc:  # noqa: BLE001 - queue failure to caller
        import_task_service.fail_url_batch(
            db,
            source_id=source.id,
            batch_id=batch_id,
            message=f"任务投递失败：{type(exc).__name__}: {exc}",
        )
        raise HTTPException(status_code=503, detail="任务队列不可用") from exc
    return ImportTaskCreateResponse(
        message="URL 同步任务已提交，正在后台抓取",
        batch_id=batch_id,
        tasks=[],
        url_source_id=source.id,
        parent_task_id=parent_task.task_id,
        progress_url=f"/knowledge/{kb_id}/import-batches/{batch_id}",
    )


@router.delete(
    "/{kb_id}/url-sources/{source_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="禁用 URL 来源",
)
def delete_url_source(
    kb_id: int,
    source_id: int,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
) -> None:
    source = db.scalar(select(UrlSource).where(UrlSource.id == source_id, UrlSource.kb_id == kb_id))
    if source is None:
        raise HTTPException(status_code=404, detail="URL 来源不存在")
    source.enabled = False
    db.commit()


@router.get(
    "/{kb_id}/url-sources/{source_id}/pages",
    response_model=UrlPageListResponse,
    summary="获取 URL 来源页面",
)
def list_url_pages(
    kb_id: int,
    source_id: int,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    status_filter: Optional[str] = Query(default=None, alias="status"),
    keyword: Optional[str] = Query(default=None, max_length=200),
) -> UrlPageListResponse:
    source = db.scalar(select(UrlSource).where(UrlSource.id == source_id, UrlSource.kb_id == kb_id))
    if source is None:
        raise HTTPException(status_code=404, detail="URL 来源不存在")
    filters = [UrlPage.source_id == source_id]
    if status_filter:
        filters.append(UrlPage.status == status_filter)
    if keyword:
        filters.append(UrlPage.canonical_url.contains(keyword))
    stmt = select(UrlPage).where(*filters)
    total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    items = db.scalars(
        stmt.order_by(UrlPage.updated_at.desc()).offset((page - 1) * page_size).limit(page_size)
    ).all()
    page_items = []
    for item in items:
        response = UrlPageResponse.model_validate(item)
        response.has_snapshot = url_crawler.snapshot_exists(source_id, item.content_hash)
        page_items.append(response)
    return UrlPageListResponse(
        items=page_items,
        total=total,
        page=page,
        page_size=page_size,
    )


@router.get(
    "/{kb_id}/url-sources/{source_id}/pages/{page_id}/snapshot",
    summary="获取 URL 页面的原始 HTML 快照",
)
def get_url_page_snapshot(
    kb_id: int,
    source_id: int,
    page_id: int,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
    download: bool = Query(default=False, description="true 时按附件下载返回"),
) -> FileResponse:
    """返回抓取当时保存的原始 HTML，供引用溯源比对。

    快照来自任意的第三方网站，绝不能在本站源内渲染执行：默认响应带
    `CSP: sandbox`（无脚本、不透明源）；前端展示时再套一层 iframe sandbox
    双保险。带 download=1 时走附件下载，由用户在本地自行打开。
    """
    source = db.scalar(select(UrlSource).where(UrlSource.id == source_id, UrlSource.kb_id == kb_id))
    if source is None:
        raise HTTPException(status_code=404, detail="URL 来源不存在")
    page = db.scalar(
        select(UrlPage).where(UrlPage.id == page_id, UrlPage.source_id == source_id)
    )
    if page is None:
        raise HTTPException(status_code=404, detail="URL 页面不存在")
    if not url_crawler.snapshot_exists(source_id, page.content_hash):
        raise HTTPException(status_code=404, detail="该页面没有已保存的快照")
    snapshot = url_crawler.snapshot_file(source_id, page.content_hash)
    headers = {"Content-Security-Policy": "sandbox"}
    if download:
        headers["Content-Disposition"] = f'attachment; filename="snapshot-{page.id}.html"'
    return FileResponse(snapshot, media_type="text/html", headers=headers)


@router.get(
    "/{kb_id}/import-batches/{batch_id}",
    response_model=ImportBatchSummary,
    summary="获取导入批次进度",
)
def get_import_batch(
    kb_id: int,
    batch_id: str,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
) -> ImportBatchSummary:
    if not knowledge_service.get_by_id(db, kb_id):
        raise HTTPException(status_code=404, detail="知识库不存在")
    summary = import_task_service.get_batch_summary(db, kb_id, batch_id)
    if summary["created_at"] is None:
        raise HTTPException(status_code=404, detail="导入批次不存在")
    return ImportBatchSummary.model_validate(summary)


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
    batch_id: Optional[str] = Query(default=None, max_length=32),
    url_source_id: Optional[int] = Query(default=None, ge=1),
    task_status: Optional[str] = Query(default=None, alias="status"),
    include_parent: bool = Query(default=True),
) -> ImportTaskListResponse:
    kb = knowledge_service.get_by_id(db, kb_id)
    if not kb:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="知识库不存在",
        )

    items, total = import_task_service.list_by_kb(
        db,
        kb_id,
        page=page,
        page_size=page_size,
        batch_id=batch_id,
        url_source_id=url_source_id,
        status=task_status,
        include_parent=include_parent,
    )
    return ImportTaskListResponse(
        items=[ImportTask.model_validate(t) for t in items],
        total=total,
        page=page,
        page_size=page_size,
    )


@router.get(
    "/{kb_id}/import-tasks/{task_id}/result",
    response_model=ImportTaskResultDetail,
    summary="获取导入任务结果详情",
)
def get_import_task_result(
    kb_id: int,
    task_id: str,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
) -> ImportTaskResultDetail:
    """任务结束后的产物清单：分块/向量数量、使用的模型、图片列表与配图 OCR 内容。"""
    task = db.scalar(
        select(KnowledgeImportTask).where(
            KnowledgeImportTask.task_id == task_id,
            KnowledgeImportTask.kb_id == kb_id,
        )
    )
    if task is None:
        raise HTTPException(status_code=404, detail="导入任务不存在")

    result = task.result or {}
    # 旧数据/脏数据兜底：数量取不到留空，模型条目逐个校验形状
    chunk_count = result.get("chunk_count")
    vector_count = result.get("vector_count")
    models = [
        {"purpose": str(item.get("purpose", "")), "model": str(item.get("model", ""))}
        for item in result.get("models") or []
        if isinstance(item, dict)
    ]

    markdown_file = import_task_service.task_markdown_file(task)
    markdown_text = ""
    if markdown_file is not None:
        try:
            markdown_text = markdown_file.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            log.warning("结果详情读取 Markdown 失败：%s", markdown_file, exc_info=True)

    return ImportTaskResultDetail(
        task_id=task.task_id,
        task_type=task.task_type,
        chunk_count=int(chunk_count) if isinstance(chunk_count, (int, float)) else None,
        vector_count=int(vector_count) if isinstance(vector_count, (int, float)) else None,
        models=models,
        images=[Path(p).name for p in task.image_paths],
        has_markdown=markdown_file is not None,
        has_source=import_task_service.task_source_file(task) is not None,
        is_transcript=document_formats.is_audio(task.filename)
        or document_formats.is_video(task.filename),
        ocr_items=import_task_service.extract_picture_texts(markdown_text),
    )


@router.get(
    "/{kb_id}/import-tasks/{task_id}/result/markdown",
    summary="获取解析后的 Markdown 内容",
)
def get_import_task_markdown(
    kb_id: int,
    task_id: str,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
) -> FileResponse:
    task = db.scalar(
        select(KnowledgeImportTask).where(
            KnowledgeImportTask.task_id == task_id,
            KnowledgeImportTask.kb_id == kb_id,
        )
    )
    if task is None:
        raise HTTPException(status_code=404, detail="导入任务不存在")
    path = import_task_service.task_markdown_file(task)
    if path is None:
        raise HTTPException(status_code=404, detail="该任务没有解析出的 Markdown")
    return FileResponse(path, media_type="text/markdown; charset=utf-8")


@router.get(
    "/{kb_id}/import-tasks/{task_id}/result/images/{index}",
    summary="获取解析产出的图片",
)
def get_import_task_image(
    kb_id: int,
    task_id: str,
    index: int,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
) -> FileResponse:
    task = db.scalar(
        select(KnowledgeImportTask).where(
            KnowledgeImportTask.task_id == task_id,
            KnowledgeImportTask.kb_id == kb_id,
        )
    )
    if task is None:
        raise HTTPException(status_code=404, detail="导入任务不存在")
    path = import_task_service.task_image_file(task, index)
    if path is None:
        raise HTTPException(status_code=404, detail="图片不存在")
    return FileResponse(path)


@router.get(
    "/{kb_id}/import-tasks/{task_id}/result/source",
    summary="下载导入任务的原始文件",
)
def get_import_task_source(
    kb_id: int,
    task_id: str,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
) -> FileResponse:
    """原始上传件（或 URL 页面/附件的落盘文件），按附件下载、保留原文件名。"""
    task = db.scalar(
        select(KnowledgeImportTask).where(
            KnowledgeImportTask.task_id == task_id,
            KnowledgeImportTask.kb_id == kb_id,
        )
    )
    if task is None:
        raise HTTPException(status_code=404, detail="导入任务不存在")
    path = import_task_service.task_source_file(task)
    if path is None:
        raise HTTPException(status_code=404, detail="原始文件不存在")
    return FileResponse(path, filename=task.filename)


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
