"""插件市场接口：目录、引擎、安装与进度。"""

from __future__ import annotations

import asyncio
import json
from typing import Annotated, Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.deps import OrgAdminDep, PermissionDep
from app.db.session import SessionLocal, get_db
from app.models.plugin_market import (
    PLUGIN_STATUS_ACTIVE,
    PLUGIN_STATUS_FAILED,
    PLUGIN_STATUS_REMOVED,
    PluginInstallation,
)
from app.services import plugin_market_service as svc

router = APIRouter(prefix="/plugins", tags=["plugins"])

DbDep = Annotated[Session, Depends(get_db)]
_TERMINAL = {PLUGIN_STATUS_ACTIVE, PLUGIN_STATUS_FAILED, PLUGIN_STATUS_REMOVED}


def _http(exc: svc.PluginMarketError) -> HTTPException:
    return HTTPException(
        status_code=exc.status_code,
        detail={"code": exc.code, "message": exc.message},
    )


class InstallBody(BaseModel):
    version: str = ""
    engine_instance_id: Optional[int] = None


class UninstallBody(BaseModel):
    engine_instance_id: Optional[int] = None


@router.get("/catalog", summary="插件目录（自建审核索引）")
def list_catalog(
    ctx: PermissionDep,
    q: str = Query(default="", max_length=100),
    category: str = Query(default="", max_length=64),
) -> dict[str, Any]:
    try:
        return svc.search_catalog(q, category)
    except svc.PluginMarketError as exc:
        raise _http(exc)


@router.get("/catalog/{name}", summary="插件详情")
def get_catalog_plugin(name: str, ctx: PermissionDep) -> dict[str, Any]:
    try:
        return svc.get_plugin(name)
    except svc.PluginMarketError as exc:
        raise _http(exc)


@router.get("/engines", summary="可安装插件的任务引擎")
def list_engines(ctx: PermissionDep, db: DbDep) -> dict:
    return {"engines": svc.list_task_engines(db, ctx)}


@router.get("/installed", summary="已安装插件")
def list_installed(
    ctx: PermissionDep,
    db: DbDep,
    engine_instance_id: Optional[int] = Query(default=None),
) -> dict:
    rows = svc.active_installations(db, ctx, engine_instance_id)
    return {"installed": [svc.serialize_installation(row) for row in rows]}


@router.get("/installations", summary="安装历史")
def list_installations(
    ctx: PermissionDep,
    db: DbDep,
    limit: int = Query(default=20, ge=1, le=100),
) -> dict:
    rows = db.scalars(
        select(PluginInstallation)
        .where(PluginInstallation.tenant_id == ctx.tenant_id)
        .order_by(PluginInstallation.id.desc())
        .limit(limit)
    ).all()
    return {"installations": [svc.serialize_installation(row) for row in rows]}


@router.post("/{name}/install", status_code=status.HTTP_202_ACCEPTED,
             summary="安装插件")
def install_plugin(
    name: str,
    body: InstallBody,
    ctx: OrgAdminDep,
    db: DbDep,
) -> dict[str, Any]:
    try:
        record = svc.start_install(
            db, ctx, plugin_name=name, version=body.version,
            engine_instance_id=body.engine_instance_id,
        )
    except svc.PluginMarketError as exc:
        raise _http(exc)
    return svc.serialize_installation(record)


@router.post("/{name}/uninstall", status_code=status.HTTP_202_ACCEPTED,
             summary="卸载插件")
def uninstall_plugin(
    name: str,
    body: UninstallBody,
    ctx: OrgAdminDep,
    db: DbDep,
) -> dict[str, Any]:
    try:
        record = svc.start_uninstall(
            db, ctx, plugin_name=name, engine_instance_id=body.engine_instance_id,
        )
    except svc.PluginMarketError as exc:
        raise _http(exc)
    return svc.serialize_installation(record)


@router.get("/installations/{record_id}", summary="安装任务状态")
def get_installation(record_id: int, ctx: PermissionDep, db: DbDep) -> dict:
    try:
        record = svc.get_installation(db, ctx, record_id)
    except svc.PluginMarketError as exc:
        raise _http(exc)
    return svc.serialize_installation(record)


@router.get("/installations/{record_id}/events", summary="安装进度（SSE）")
async def installation_events(record_id: int, request: Request, ctx: PermissionDep):
    try:
        with SessionLocal() as db:
            svc.get_installation(db, ctx, record_id)  # 先校验归属
    except svc.PluginMarketError as exc:
        raise _http(exc)

    async def stream():
        last: str = ""
        while True:
            if await request.is_disconnected():
                return
            payload = await asyncio.to_thread(_read_progress, record_id, ctx)
            if payload is None:
                yield "event: error\ndata: {\"message\": \"任务不存在\"}\n\n"
                return
            encoded = json.dumps(payload, ensure_ascii=False)
            if encoded != last:
                last = encoded
                event = "done" if payload["status"] in _TERMINAL else "progress"
                yield f"event: {event}\ndata: {encoded}\n\n"
            if payload["status"] in _TERMINAL:
                return
            await asyncio.sleep(1.0)

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


def _read_progress(record_id: int, ctx) -> Optional[dict]:
    with SessionLocal() as db:
        try:
            record = svc.get_installation(db, ctx, record_id)
        except svc.PluginMarketError:
            return None
        return {
            "id": record.id,
            "plugin_name": record.plugin_name,
            "version": record.version,
            "kind": record.kind,
            "status": record.status,
            "stage": record.stage,
            "message": record.message or "",
        }
