"""Celery worker and retention for desktop media."""

import logging
import time
from pathlib import Path
from tempfile import TemporaryDirectory

from sqlalchemy import delete, select, update

from app.core.celery_app import celery_app
from app.db.session import SessionLocal
from app.models.ai_model import MODEL_TYPE_VLM
from app.models.desktop_media import DesktopMediaJob
from app.services import ai_model_service, desktop_media
from app.services.storage import get_storage

log = logging.getLogger(__name__)


class Cancelled(Exception):
    pass


def update_job(asset_id, expected, **values):
    with SessionLocal() as db:
        changed = db.execute(update(DesktopMediaJob).where(
            DesktopMediaJob.id == asset_id, DesktopMediaJob.state == expected,
            DesktopMediaJob.expires_at > int(time.time()),
        ).values(**values)).rowcount
        db.commit()
        return changed == 1


def remove_source(asset_id, key):
    if key:
        try:
            get_storage().delete(key)
            with SessionLocal() as db:
                db.execute(update(DesktopMediaJob).where(
                    DesktopMediaJob.id == asset_id, DesktopMediaJob.source_key == key,
                ).values(source_key=None))
                db.commit()
        except Exception:
            log.exception("Desktop media source cleanup failed")


@celery_app.task(name="desktop_media.process", soft_time_limit=780, time_limit=810)
def process_media(asset_id):
    if not update_job(asset_id, "queued", state="processing", progress=5, message="正在准备媒体"):
        return

    def progress(percent, message):
        if not update_job(asset_id, "processing", progress=percent, message=message):
            raise Cancelled

    key = None
    try:
        with SessionLocal() as db:
            job = db.get(DesktopMediaJob, asset_id)
            if job is None:
                return
            key, suffix, kind = job.source_key, job.suffix, job.kind
            vision = (ai_model_service.get_default_model(db, MODEL_TYPE_VLM, tenant_id=job.tenant_id)
                      if kind in ("image", "video") else None)
        progress(10, "正在读取媒体")
        with TemporaryDirectory(prefix="enjiu_desktop_media_") as tmp:
            work = Path(tmp)
            source = get_storage().download_to(key, work / ("source" + suffix))
            result = desktop_media.analyze(source, work, kind, vision, progress)
        update_job(asset_id, "processing", state="ready", progress=100, message="解析完成", result=result)
    except Cancelled:
        pass
    except desktop_media.UnreadableMedia as exc:
        update_job(asset_id, "processing", state="failed", message=str(exc)[:255])
    except Exception:
        log.exception("Desktop media analysis failed")
        update_job(asset_id, "processing", state="failed", message="媒体解析失败，请核对文件或稍后重试")
    finally:
        remove_source(asset_id, key)


@celery_app.task(name="desktop_media.cleanup")
def cleanup_expired():
    now = int(time.time())
    with SessionLocal() as db:
        jobs = db.execute(select(DesktopMediaJob.id, DesktopMediaJob.source_key).where(
            DesktopMediaJob.expires_at <= now,
        ).order_by(DesktopMediaJob.expires_at).limit(200)).all()
    for asset_id, key in jobs:
        remove_source(asset_id, key)
        with SessionLocal() as db:
            db.execute(delete(DesktopMediaJob).where(
                DesktopMediaJob.id == asset_id, DesktopMediaJob.source_key.is_(None),
                DesktopMediaJob.expires_at <= now,
            ))
            db.commit()
