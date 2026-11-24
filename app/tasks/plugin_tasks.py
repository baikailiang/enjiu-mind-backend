"""插件安装/卸载任务：调用引擎管理接口并回写进度。"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime

from celery import Task

from app.core.celery_app import celery_app
from app.core.config import settings
from app.db.session import SessionLocal
from app.models.plugin_market import (
    PLUGIN_STATUS_ACTIVE,
    PLUGIN_STATUS_FAILED,
    PLUGIN_STATUS_INSTALLING,
    PLUGIN_STATUS_PENDING,
    PLUGIN_STATUS_REMOVED,
    PluginInstallation,
)
from app.services import plugin_market_service as svc
from app.services.agent_engine_client import (
    EngineAdminError,
    admin_job,
    admin_plugin_install,
    admin_plugin_uninstall,
)

log = logging.getLogger(__name__)

_TERMINAL = ("succeeded", "failed")


def _now() -> datetime:
    return datetime.utcnow()


def _finish(db, record, status: str, stage: str, message: str) -> None:
    record.status = status
    record.stage = stage
    record.message = message
    record.finished_at = _now()
    db.commit()


def _job_had_rollback(job: dict) -> bool:
    return any(
        isinstance(item, dict) and item.get("stage") == "rolled_back"
        for item in (job.get("logs") or [])
    )


def _apply_job(db, record, job: dict) -> None:
    record.engine_job_id = str(job.get("job_id") or record.engine_job_id or "")
    record.stage = str(job.get("stage") or record.stage or "")
    db.commit()


def _submit(record, target) -> dict:
    if record.kind == "uninstall":
        return asyncio.run(admin_plugin_uninstall(
            target, name=record.plugin_name, requested_by=str(record.requested_by)))
    return asyncio.run(admin_plugin_install(
        target,
        name=record.plugin_name,
        version=record.version,
        source_type=record.source_type or "npm",
        source_url=record.source_url,
        source_commit=record.source_commit,
        requested_by=str(record.requested_by),
    ))


def _poll(record, target) -> dict:
    job_id = record.engine_job_id
    if not job_id:
        raise RuntimeError("引擎没有返回任务 id")
    deadline = time.time() + max(60, settings.PLUGIN_JOB_TIMEOUT_S)
    while True:
        job = asyncio.run(admin_job(target, job_id))
        if job.get("status") in _TERMINAL:
            return job
        if time.time() >= deadline:
            raise TimeoutError("plugin job timeout")
        time.sleep(max(0.5, float(settings.PLUGIN_JOB_POLL_S)))


@celery_app.task(name="plugin_tasks.run_plugin_job", bind=True)
def run_plugin_job(self: Task, installation_id: int) -> dict:
    with SessionLocal() as db:
        record = db.get(PluginInstallation, installation_id)
        if record is None:
            return {"ok": False, "reason": "missing"}
        if record.status not in (PLUGIN_STATUS_PENDING, PLUGIN_STATUS_INSTALLING):
            return {"ok": False, "reason": "stale"}

        record.status = PLUGIN_STATUS_INSTALLING
        record.stage = "submitting"
        record.message = ""
        db.commit()

        try:
            target = svc.resolve_record_target(db, record)
            job = _submit(record, target)
            record.engine_job_id = str(job.get("job_id") or "")
            record.stage = str(job.get("stage") or "queued")
            db.commit()

            job = _poll(record, target)
            _apply_job(db, record, job)
            record.rollback_version = str(job.get("previous_version") or "")
            db.commit()

            if job.get("status") != "succeeded":
                message = svc.friendly_error(str(job.get("error_code") or ""))
                if _job_had_rollback(job):
                    message += "；已自动回滚到操作前状态"
                _finish(db, record, PLUGIN_STATUS_FAILED, "failed", message)
                return {"ok": False, "status": "failed"}

            if record.kind == "uninstall":
                svc.mark_previous_active_removed(db, record)
                _finish(db, record, PLUGIN_STATUS_REMOVED, "done",
                        f"已卸载 {record.plugin_name}")
            else:
                _finish(db, record, PLUGIN_STATUS_ACTIVE, "done",
                        f"已安装 {record.plugin_name}@{record.version}")
            db.commit()
            return {"ok": True, "status": record.status}
        except EngineAdminError as exc:
            log.warning("插件任务被引擎拒绝：id=%s code=%s", installation_id, exc.code)
            _finish(db, record, PLUGIN_STATUS_FAILED, "failed",
                    svc.friendly_error(exc.code))
        except TimeoutError:
            _finish(db, record, PLUGIN_STATUS_FAILED, "failed",
                    "安装超时，已终止；请刷新状态后确认引擎是否已恢复")
        except Exception:  # noqa: BLE001 - 任务必须落失败态，不能卡在 installing
            log.exception("插件任务异常：id=%s", installation_id)
            _finish(db, record, PLUGIN_STATUS_FAILED, "failed",
                    "安装失败，请稍后重试或联系平台管理员")
        return {"ok": False, "status": "failed"}
