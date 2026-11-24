"""Celery tasks for URL crawling and scheduled source synchronization."""
from __future__ import annotations

import logging
import os
import uuid
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Iterator

from celery import Task
from sqlalchemy import select

from app.core.celery_app import celery_app
from app.core.config import settings
from app.db.session import SessionLocal
from app.models.import_task import (
    IMPORT_STAGE_FAILED,
    IMPORT_STAGE_PARSING,
    IMPORT_STAGE_SUCCESS,
    IMPORT_STATUS_FAILED,
    IMPORT_STATUS_PENDING,
    IMPORT_STATUS_PROCESSING,
    IMPORT_STATUS_SUCCESS,
    KnowledgeImportTask,
)
from app.models.knowledge import KnowledgeBase
from app.models.url_source import UrlSource
from app.services import document_map_service, import_task_service, url_crawler

log = logging.getLogger(__name__)

URL_SOURCE_LOCK_TTL = max(60, settings.CELERY_TASK_TIME_LIMIT + 300)
_RELEASE_LOCK = "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) else return 0 end"


@contextmanager
def _source_lock(source_id: int) -> Iterator[bool]:
    """Prevent Beat or manual dispatch from crawling one source concurrently."""
    import redis

    client = redis.Redis.from_url(settings.CELERY_BROKER, decode_responses=True)
    key = f"enjiu:url-source-lock:{source_id}"
    token = uuid.uuid4().hex
    acquired = False
    try:
        acquired = bool(client.set(key, token, nx=True, ex=URL_SOURCE_LOCK_TTL))
        yield acquired
    finally:
        try:
            if acquired:
                client.eval(_RELEASE_LOCK, 1, key, token)
        except Exception:  # noqa: BLE001 - lock cleanup must not mask task result
            log.warning("URL 来源锁释放失败：source_id=%s", source_id, exc_info=True)
        finally:
            client.close()


@celery_app.task(name="import_tasks.run_import_task", bind=True)
def run_import_task(self: Task, task_id: str) -> str:
    """解析一个导入任务对应的文档，并把结果状态回写到数据库。"""
    worker_id = f"{self.request.hostname or 'unknown'}:{os.getpid()}"
    outcome = import_task_service.process_task(task_id, worker_id=worker_id)
    log.info("导入任务执行结束：task_id=%s outcome=%s", task_id, outcome)
    _maybe_schedule_topics(task_id)
    return outcome


def _maybe_schedule_topics(task_id: str) -> None:
    """批次全部终态后投递专题整理；失败只记日志，不影响导入结果。"""
    db = SessionLocal()
    try:
        task = import_task_service.get_by_task_id(db, task_id)
        if task is None or not task.batch_id or not task.kb_id:
            return
        if task.task_type in ("reindex", "url_source"):
            return
        batch = import_task_service.get_batch_summary(db, task.kb_id, task.batch_id)
        if batch.get("pending_tasks") or batch.get("processing_tasks"):
            return
        if not batch.get("success_tasks"):
            return
        from app.services import knowledge_topic_service

        knowledge_topic_service.enqueue_batch(task.kb_id, task.batch_id)
    except Exception:  # noqa: BLE001 - 专题整理绝不能影响导入
        log.warning("专题整理投递检查失败：task_id=%s", task_id, exc_info=True)
    finally:
        db.close()


@celery_app.task(name="import_tasks.build_document_map", bind=True)
def build_document_map_task(self: Task, task_id: str) -> str:
    """为导入成功的文档生成知识地图（目录/章节摘要/表格目录/简报）。

    独立任务：失败只写地图状态，绝不影响已经成功的导入与检索。
    """
    db = SessionLocal()
    try:
        task = import_task_service.get_by_task_id(db, task_id)
        if task is None:
            return "task_not_found"
        try:
            row = document_map_service.build_map(db, task)
            log.info("文档地图生成完成：task_id=%s status=%s", task_id, row.status)
            return row.status
        except Exception:  # noqa: BLE001
            log.exception("文档地图生成失败：task_id=%s", task_id)
            return "failed"
    finally:
        db.close()


@celery_app.task(name="import_tasks.run_reindex_task", bind=True)
def run_reindex_task(self: Task, task_id: str) -> str:
    """跑一条「按知识库重建索引」任务（用当前向量模型重新向量化一份文档）。

    与导入任务共用同一张表与状态机，只是执行体换成 `process_reindex_task`：
    它不重新解析，直接拿原任务的解析产物重新分块 + 向量化。
    """
    worker_id = f"{self.request.hostname or 'unknown'}:{os.getpid()}"
    outcome = import_task_service.process_reindex_task(task_id, worker_id=worker_id)
    log.info("重建索引任务执行结束：task_id=%s outcome=%s", task_id, outcome)
    return outcome


def _create_parent_task(
    db,
    source: UrlSource,
    *,
    batch_id: str | None = None,
) -> KnowledgeImportTask:
    """兼容旧消息：获取或登记 URL 父任务，并切换到 processing。"""
    batch_id = batch_id or source.active_batch_id or source.batch_id or uuid.uuid4().hex
    parent = import_task_service.create_url_parent_task(
        db,
        source,
        batch_id=batch_id,
    )
    parent.status = IMPORT_STATUS_PROCESSING
    parent.current_stage = IMPORT_STAGE_PARSING
    parent.progress = max(parent.progress, 5)
    parent.stage_message = "准备抓取网页"
    parent.started_at = parent.started_at or datetime.now()
    source.sync_status = "running"
    db.commit()
    return parent


@celery_app.task(name="import_tasks.run_url_source", bind=True)
def run_url_source(
    self: Task,
    source_id: int,
    expected_batch_id: str | None = None,
) -> str:
    """执行已登记的 URL 批次；旧消息仍可兼容性地补登记父任务。"""
    db = SessionLocal()
    try:
        with _source_lock(source_id) as acquired:
            if not acquired:
                return "already_running"
            source = db.scalar(select(UrlSource).where(UrlSource.id == source_id))
            if source is None:
                return "source_not_found"
            batch_id = expected_batch_id or source.active_batch_id or source.batch_id
            if not batch_id:
                if not source.enabled:
                    return "source_disabled"
                batch_id = uuid.uuid4().hex
            if expected_batch_id and source.active_batch_id not in {None, expected_batch_id}:
                log.info("忽略过期 URL 批次：source_id=%s batch_id=%s", source_id, expected_batch_id)
                return "stale_batch"
            if source.active_batch_id and source.active_batch_id != batch_id:
                return "already_running"
            if not source.enabled and source.active_batch_id != batch_id:
                return "source_disabled"

            parent = import_task_service.get_url_parent_task(
                db,
                source_id=source.id,
                batch_id=batch_id,
            )
            if parent is None:
                parent = _create_parent_task(db, source, batch_id=batch_id)
            else:
                source.active_batch_id = batch_id
                source.batch_id = batch_id
                source.last_batch_id = batch_id
                source.sync_status = "running"
                parent.status = IMPORT_STATUS_PROCESSING
                parent.current_stage = IMPORT_STAGE_PARSING
                parent.progress = max(parent.progress, 5)
                parent.stage_message = "准备抓取网页"
                parent.started_at = parent.started_at or datetime.now()
                db.commit()
            try:
                result = url_crawler.run_source(
                    db,
                    source,
                    parent,
                    allow_private_hosts=settings.URL_ALLOW_PRIVATE_HOSTS,
                    progress=lambda progress, message: import_task_service.update_progress(
                        db, parent, stage=IMPORT_STAGE_PARSING, progress=progress, message=message
                    ),
                )
                dispatch_errors: list[str] = []
                for task_id in result.task_ids:
                    try:
                        run_import_task.delay(task_id)
                    except Exception as exc:  # noqa: BLE001 - persist each child failure
                        dispatch_errors.append(f"{task_id}: {type(exc).__name__}: {exc}")
                        child = import_task_service.get_by_task_id(db, task_id)
                        if child is not None:
                            import_task_service._mark_task_failed(
                                db, child, f"任务投递失败，消息队列不可用：{type(exc).__name__}: {exc}"
                            )

                if result.failed_count or dispatch_errors:
                    details = []
                    if result.failed_count:
                        details.append(f"{result.failed_count} 个页面抓取失败")
                    if dispatch_errors:
                        details.append(f"{len(dispatch_errors)} 个子任务投递失败")
                    parent.stage_message = "；".join(details)
                    parent.error_message = "；".join(details)[:2000]
                    parent.status = IMPORT_STATUS_FAILED if not result.task_ids else IMPORT_STATUS_PROCESSING
                    parent.current_stage = IMPORT_STAGE_FAILED if not result.task_ids else IMPORT_STAGE_PARSING
                    parent.progress = 100 if not result.task_ids else max(parent.progress, 80)
                    source.sync_status = "failed" if not result.task_ids else "running"
                    source.last_sync_status = "failed" if not result.task_ids else None
                    source.last_sync_failed = result.failed_count + len(dispatch_errors)
                else:
                    parent.status = IMPORT_STATUS_PROCESSING if result.task_ids else IMPORT_STATUS_SUCCESS
                    parent.current_stage = IMPORT_STAGE_PARSING if result.task_ids else IMPORT_STAGE_SUCCESS
                    parent.progress = 80 if result.task_ids else 100
                    parent.stage_message = (
                        f"抓取完成，等待导入：页面 {result.pages_imported} 个，附件 {result.attachments_imported} 个"
                        if result.task_ids
                        else "没有发现可导入页面"
                    )
                    parent.error_message = None
                    source.sync_status = "running" if result.task_ids else "idle"
                    source.last_sync_status = None if result.task_ids else "success"
                    source.last_sync_pages = result.pages_imported
                    source.last_sync_imported = result.pages_imported + result.attachments_imported
                    source.last_sync_failed = 0
                if result.notes:
                    # 页面数/总下载量触顶等说明要落到父任务上，用户能看到“为什么少了”
                    parent.stage_message = "；".join(
                        part for part in [parent.stage_message, *result.notes] if part
                    )[:255]
                parent.finished_at = None if result.task_ids else datetime.now()
                if source.active_batch_id == batch_id and not result.task_ids:
                    source.active_batch_id = None
                db.commit()
                return "processing" if result.task_ids else ("failed" if parent.status == IMPORT_STATUS_FAILED else "success")
            except Exception as exc:  # noqa: BLE001 - source task must persist failure
                log.exception("URL 来源抓取失败：source_id=%s", source_id)
                parent.status = IMPORT_STATUS_FAILED
                parent.current_stage = IMPORT_STAGE_FAILED
                parent.progress = 100
                parent.stage_message = "网页抓取失败"
                parent.error_message = f"{type(exc).__name__}: {exc}"[:2000]
                parent.finished_at = datetime.now()
                if source.active_batch_id == batch_id:
                    source.active_batch_id = None
                source.sync_status = "failed"
                source.last_sync_status = "failed"
                source.last_error = parent.error_message
                db.commit()
                return "failed"
    finally:
        db.close()


@celery_app.task(name="import_tasks.sync_due_url_sources")
def sync_due_url_sources() -> int:
    """扫描到期且未禁用的来源；由外部 cron/Beat 周期调用。"""
    db = SessionLocal()
    try:
        now = datetime.now()
        sources = db.scalars(
            select(UrlSource)
            .join(KnowledgeBase, KnowledgeBase.id == UrlSource.kb_id)
            .where(
                UrlSource.enabled.is_(True),
                KnowledgeBase.is_deleted.is_(False),
                UrlSource.sync_frequency != "manual",
                (UrlSource.next_sync_at.is_(None)) | (UrlSource.next_sync_at <= now),
            )
        ).all()
        count = 0
        for source in sources:
            try:
                claimed = db.execute(
                    select(UrlSource.id)
                    .where(
                        UrlSource.id == source.id,
                        UrlSource.active_batch_id.is_(None),
                    )
                    .with_for_update()
                ).scalar_one_or_none()
                if claimed is None:
                    continue
                source.batch_id = uuid.uuid4().hex
                source.sync_status = "queued"
                run_url_source.delay(source.id)
            except Exception as exc:  # noqa: BLE001 - leave source eligible for retry
                log.exception("URL 来源同步任务投递失败：source_id=%s", source.id)
                source.last_error = f"任务投递失败：{type(exc).__name__}: {exc}"[:2000]
                db.commit()
                continue
            source.next_sync_at = url_crawler.next_sync_at(source.sync_frequency, now)
            db.commit()
            count += 1
        return count
    finally:
        db.close()

@celery_app.task(name="import_tasks.cleanup_deleted_task", bind=True)
def cleanup_deleted_task(self: Task, payload: dict) -> str:
    """删除任务记录之后的异步清理：落盘文件、Milvus 向量、图谱数据。

    删除接口只做「删记录」这一件快事（用户点完列表立刻少一条），
    清理交给这里 —— Milvus / Neo4j / 对象存储都是网络调用，同步做要好几秒。

    payload 是删行之前抓下来的信息（见 import_task_service.TaskCleanupPayload），
    因为到这里任务行已经不存在了，回查不到。
    清理是幂等的，失败只记日志：这是后台任务，没有请求方能收到异常。
    """
    from app.services import import_task_service

    data = import_task_service.TaskCleanupPayload.from_dict(payload)
    if not data.task_id:
        log.warning("删除清理任务收到空 payload，跳过")
        return ""
    log.info("[删除] 开始后台清理 task_id=%s", data.task_id)
    import_task_service.cleanup_task_artifacts(data)
    log.info("[删除] 后台清理完成 task_id=%s", data.task_id)
    return data.task_id
