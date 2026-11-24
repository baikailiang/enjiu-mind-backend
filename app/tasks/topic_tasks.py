"""智能专题整理任务：批次结束后异步聚类，失败不影响导入与检索。"""
from __future__ import annotations

import logging
import uuid
from datetime import datetime

from celery import Task

from app.core.celery_app import celery_app
from app.core.config import settings
from app.db.session import SessionLocal
from app.models.knowledge_topic import (
    TOPIC_JOB_MODE_INCREMENTAL,
    TOPIC_JOB_STATUS_FAILED,
    TOPIC_JOB_STATUS_RUNNING,
    TOPIC_JOB_STATUS_SUCCESS,
    KnowledgeTopicJob,
)
from app.services import knowledge_topic_service

log = logging.getLogger(__name__)

_LOCK_TTL = 1800
_RELEASE_LOCK = (
    "if redis.call('get', KEYS[1]) == ARGV[1] "
    "then return redis.call('del', KEYS[1]) else return 0 end"
)


class _KbLock:
    """同一知识库同时只跑一个专题整理任务；Redis 不可用时直接放行。"""

    def __init__(self, kb_id: int) -> None:
        self.kb_id = kb_id
        self.token = uuid.uuid4().hex
        self.client = None
        self.acquired = False

    def __enter__(self) -> bool:
        try:
            import redis

            self.client = redis.Redis.from_url(
                settings.CELERY_BROKER, decode_responses=True
            )
            self.acquired = bool(
                self.client.set(
                    f"enjiu:topic-lock:{self.kb_id}",
                    self.token,
                    nx=True,
                    ex=_LOCK_TTL,
                )
            )
            return self.acquired
        except Exception:  # noqa: BLE001 - 锁不可用时仍执行，由任务唯一性兜底
            log.warning("专题整理锁不可用，继续执行：kb_id=%s", self.kb_id)
            self.acquired = True
            return True

    def __exit__(self, *_exc) -> None:
        if self.client is None:
            return
        try:
            if self.acquired:
                self.client.eval(
                    _RELEASE_LOCK, 1, f"enjiu:topic-lock:{self.kb_id}", self.token
                )
        except Exception:  # noqa: BLE001
            log.warning("专题整理锁释放失败：kb_id=%s", self.kb_id, exc_info=True)
        finally:
            try:
                self.client.close()
            except Exception:  # noqa: BLE001
                pass


@celery_app.task(name="topic_tasks.organize_topics", bind=True)
def organize_topics_task(
    self: Task,
    kb_id: int,
    batch_id: str | None = None,
    mode: str = TOPIC_JOB_MODE_INCREMENTAL,
    job_id: int | None = None,
) -> str:
    if not settings.TOPIC_ENABLED:
        return "disabled"
    with _KbLock(kb_id) as acquired:
        if not acquired:
            if job_id:
                _mark_job_failed(job_id, "已有专题整理任务在运行")
            return "already_running"
        db = SessionLocal()
        job: KnowledgeTopicJob | None = None
        try:
            if job_id:
                job = db.get(KnowledgeTopicJob, job_id)
            if job is None:
                job = KnowledgeTopicJob(
                    tenant_id=None,
                    kb_id=kb_id,
                    batch_id=batch_id,
                    mode=mode,
                    status=TOPIC_JOB_STATUS_RUNNING,
                    progress=1,
                    total=0,
                    processed=0,
                )
                db.add(job)
                db.commit()
                db.refresh(job)
                job_id = job.id
            else:
                job.status = TOPIC_JOB_STATUS_RUNNING
                job.progress = 1
                job.error_message = None
                db.commit()
            result = knowledge_topic_service.run_organize(
                db, kb_id=kb_id, mode=mode, job=job
            )
            job.status = TOPIC_JOB_STATUS_SUCCESS
            job.progress = 100
            job.finished_at = datetime.now()
            db.commit()
            log.info(
                "专题整理任务完成：kb_id=%s batch=%s mode=%s result=%s",
                kb_id,
                batch_id,
                mode,
                result,
            )
            return "success"
        except Exception as exc:  # noqa: BLE001 - 专题失败不能影响其他链路
            db.rollback()
            log.exception("专题整理失败：kb_id=%s", kb_id)
            try:
                row = db.get(KnowledgeTopicJob, job_id) if job_id else None
                if row is not None:
                    row.status = TOPIC_JOB_STATUS_FAILED
                    row.error_message = f"{type(exc).__name__}: {exc}"[:500]
                    row.finished_at = datetime.now()
                    db.commit()
            except Exception:  # noqa: BLE001
                db.rollback()
            return "failed"
        finally:
            db.close()


def _mark_job_failed(job_id: int, message: str) -> None:
    db = SessionLocal()
    try:
        job = db.get(KnowledgeTopicJob, job_id)
        if job is None:
            return
        job.status = TOPIC_JOB_STATUS_FAILED
        job.error_message = message[:500]
        job.finished_at = datetime.now()
        db.commit()
    except Exception:  # noqa: BLE001
        db.rollback()
    finally:
        db.close()
