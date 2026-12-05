"""Private, short-lived media analysis for an Enjiu desktop task."""

import hashlib
import re
import time
from pathlib import PurePosixPath
from tempfile import TemporaryFile
from typing import Annotated
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.api.deps import PermissionDep
from app.db.session import get_db
from app.models.desktop_media import DesktopMediaJob
from app.services.desktop_media import FORMATS, MAX_BYTES, RETENTION_SECONDS, valid_signature
from app.services.storage import get_storage
from app.tasks.desktop_media_tasks import process_media, remove_source

router = APIRouter(prefix="/desktop-media", tags=["桌面媒体解析"])
Db = Annotated[Session, Depends(get_db)]


def owner_query(asset_id, ctx):
    if not re.fullmatch(r"[0-9a-f]{32}", asset_id):
        raise HTTPException(404, "媒体任务不存在")
    return (
        DesktopMediaJob.id == asset_id,
        DesktopMediaJob.tenant_id == ctx.tenant_id,
        DesktopMediaJob.user_id == ctx.user_id,
        DesktopMediaJob.expires_at > int(time.time()),
    )


def status(job):
    return {"id": job.id, "kind": job.kind, "state": job.state,
            "progress": job.progress, "message": job.message, "result": job.result}


@router.post("/{asset_id}", status_code=202)
async def upload(asset_id: str, request: Request, ctx: PermissionDep, db: Db,
                 filename: str = Query(min_length=1, max_length=255)):
    match = owner_query(asset_id, ctx)
    existing = db.scalar(select(DesktopMediaJob).where(*match))
    if existing is not None:
        return status(existing)

    db.rollback()
    name = PurePosixPath(filename.replace(chr(92), "/")).name
    suffix = PurePosixPath(name).suffix.lower()
    if suffix not in FORMATS:
        raise HTTPException(415, "不支持的媒体格式")
    kind, mime = FORMATS[suffix]
    digest = hashlib.sha256()
    size = 0
    key = None
    with TemporaryFile() as stream:
        async for block in request.stream():
            size += len(block)
            if size > MAX_BYTES:
                raise HTTPException(413, "媒体文件超过 32 MB")
            digest.update(block)
            stream.write(block)
        stream.seek(0)
        if not valid_signature(suffix, stream.read(32)):
            raise HTTPException(415, "媒体内容与扩展名不符")
        sha256 = digest.hexdigest()
        candidates = db.scalars(select(DesktopMediaJob).where(
            DesktopMediaJob.tenant_id == ctx.tenant_id, DesktopMediaJob.user_id == ctx.user_id,
            DesktopMediaJob.sha256 == sha256, DesktopMediaJob.suffix == suffix,
            DesktopMediaJob.state == "ready", DesktopMediaJob.expires_at > int(time.time()),
        ).order_by(DesktopMediaJob.expires_at.desc()).limit(5))
        reused = next((job.result for job in candidates if job.result and not job.result.get("warnings")), None)
        if reused is None:
            key = f"tenants/{ctx.tenant_id}/desktop_media/{uuid4().hex}/source{suffix}"
            stream.seek(0)
            await run_in_threadpool(get_storage().save_stream, stream, key=key, length=size, content_type=mime)
        job = DesktopMediaJob(
            id=asset_id, tenant_id=ctx.tenant_id, user_id=ctx.user_id, name=name, suffix=suffix,
            kind=kind, sha256=sha256, source_key=key, state="ready" if reused else "queued",
            progress=100 if reused else 0, message="已复用解析结果" if reused else "等待解析",
            result=reused, expires_at=int(time.time()) + RETENTION_SECONDS,
        )
        db.add(job)
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            if key:
                await run_in_threadpool(get_storage().delete, key)
            existing = db.scalar(select(DesktopMediaJob).where(*match))
            if existing is not None:
                return status(existing)
            raise HTTPException(409, "媒体任务编号冲突") from None
        except Exception:
            db.rollback()
            if key:
                await run_in_threadpool(get_storage().delete, key)
            raise
    if not reused:
        try:
            process_media.delay(asset_id)
        except Exception:
            job.state = "failed"
            job.message = "暂时无法提交解析任务，请重新发送"
            db.commit()
    return status(job)


@router.get("/{asset_id}")
def get_status(asset_id: str, ctx: PermissionDep, db: Db):
    job = db.scalar(select(DesktopMediaJob).where(*owner_query(asset_id, ctx)))
    if job is None:
        raise HTTPException(404, "媒体任务不存在或已过期")
    return status(job)


@router.delete("/{asset_id}", status_code=204)
def cancel(asset_id: str, ctx: PermissionDep, db: Db):
    match = owner_query(asset_id, ctx)
    job = db.scalar(select(DesktopMediaJob).where(*match))
    if job is None or job.state not in ("queued", "processing"):
        return
    state, key = job.state, job.source_key
    result = db.execute(update(DesktopMediaJob).where(
        *match, DesktopMediaJob.state == state,
    ).values(state="cancelled", message="解析已取消"))
    if not result.rowcount and state == "queued":
        db.execute(update(DesktopMediaJob).where(
            *match, DesktopMediaJob.state == "processing",
        ).values(state="cancelled", message="解析已取消"))
    db.commit()
    if result.rowcount and state == "queued":
        remove_source(asset_id, key)
