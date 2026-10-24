"""工作流运行输入资产的过期清理。

上传端点每次会顺手清一批（机会式，保证没有 Celery 时也不至于无限堆积）；
这里再由 beat 定时扫一遍，处理「上传后没人再用」的存量。
"""
import logging

from app.core.celery_app import celery_app
from app.db.session import SessionLocal
from app.services import workflow_input_service

log = logging.getLogger(__name__)


@celery_app.task(name="workflow_inputs.cleanup_expired")
def cleanup_expired_input_assets() -> int:
    removed = 0
    with SessionLocal() as db:  # type: ignore[call-arg]
        for _ in range(10):  # 每轮 100 条，单次任务最多 1000 条，避免长时间占用 worker
            count = workflow_input_service.purge_expired(db, limit=100)
            removed += count
            if count < 100:
                break
    if removed:
        log.info("[输入资产] 清理过期文件 %d 个", removed)
    return removed
