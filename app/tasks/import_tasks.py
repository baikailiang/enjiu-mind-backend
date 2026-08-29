"""
知识文档导入相关的 Celery 任务。
"""
import logging
import os

from celery import Task

from app.core.celery_app import celery_app
from app.services import import_task_service

log = logging.getLogger(__name__)


@celery_app.task(name="import_tasks.run_import_task", bind=True)
def run_import_task(self: Task, task_id: str) -> str:
    """解析一个导入任务对应的文档，并把结果状态回写到数据库。

    任务本身是幂等的：重复投递会被 `claim_task` 的条件 UPDATE 拦住，
    所以配合 acks_late / reject_on_worker_lost 的重投是安全的。
    """
    worker_id = f"{self.request.hostname or 'unknown'}:{os.getpid()}"
    outcome = import_task_service.process_task(task_id, worker_id=worker_id)
    log.info("导入任务执行结束：task_id=%s outcome=%s", task_id, outcome)
    return outcome
