"""技能包交付任务。"""

from __future__ import annotations

import asyncio
import logging

from celery import Task

from app.core.celery_app import celery_app
from app.db.session import SessionLocal
from app.services import skill_delivery_service

log = logging.getLogger(__name__)


@celery_app.task(name="skill_delivery.sync_tenant", bind=True)
def sync_tenant_skills(self: Task, tenant_id: int) -> dict:
    with SessionLocal() as db:
        try:
            result = asyncio.run(skill_delivery_service.sync_tenant(db, int(tenant_id)))
            log.info("技能交付完成：tenant=%s result=%s", tenant_id, result)
            return result
        except Exception:  # noqa: BLE001
            log.exception("技能交付失败：tenant=%s", tenant_id)
            return {"tenant_id": tenant_id, "ok": False}