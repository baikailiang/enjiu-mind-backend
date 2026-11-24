"""浏览器扩展采集 API：目标、默认设置与保存入口。"""
from __future__ import annotations

import secrets
from typing import Annotated, Any, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.api.deps import PermissionDep, get_db
from app.core.config import settings
from app.core.security import create_access_token
from app.models.user import User
from app.services import capture_service

router = APIRouter(prefix="/capture", tags=["内容采集"])
_CONNECT_TTL_SECONDS = 300


class CaptureIn(BaseModel):
    client_capture_id: str = Field(min_length=1, max_length=64)
    capture_type: Literal["page", "selection", "image", "link"] = "page"
    kb_id: int = Field(ge=1)
    folder_id: Optional[int] = None
    visibility: Literal["private", "kb"] = "private"
    source_url: str = Field(default="", max_length=2048)
    canonical_url: Optional[str] = Field(default=None, max_length=2048)
    title: str = Field(default="", max_length=512)
    author: str = Field(default="", max_length=255)
    published_at: str = Field(default="", max_length=64)
    content_html: str = Field(default="", max_length=1_300_000)
    content_text: str = Field(default="", max_length=650_000)
    image_url: str = Field(default="", max_length=2048)
    image_base64: str = Field(default="", max_length=20_000_000)
    metadata: dict[str, Any] = Field(default_factory=dict)


class CaptureSettingsIn(BaseModel):
    default_kb_id: Optional[int] = None
    default_folder_id: Optional[int] = None
    default_visibility: Literal["private", "kb"] = "private"


class ExtensionConnectIn(BaseModel):
    code: str = Field(min_length=8, max_length=128)


def _redis_client():
    try:
        import redis

        return redis.Redis.from_url(settings.REDIS_URI, decode_responses=True)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=503, detail="连接服务暂不可用") from exc


def _api_base(request: Request) -> str:
    return str(request.base_url).rstrip("/")


@router.get("/extension/config", summary="浏览器插件安装与连接配置")
def extension_config(request: Request) -> dict:
    return {
        "extension_id": settings.BROWSER_EXTENSION_ID.strip(),
        "chrome_store_url": settings.BROWSER_EXTENSION_CHROME_STORE_URL.strip(),
        "edge_store_url": settings.BROWSER_EXTENSION_EDGE_STORE_URL.strip(),
        "api_base": _api_base(request),
    }


@router.post("/connect-code", summary="生成插件一次性连接码")
def create_connect_code(
    request: Request,
    ctx: PermissionDep,
) -> dict:
    code = secrets.token_urlsafe(24)
    client = _redis_client()
    try:
        client.set(f"enjiu:ext-connect:{code}", str(ctx.user_id), ex=_CONNECT_TTL_SECONDS)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=503, detail="连接服务暂不可用") from exc
    finally:
        try:
            client.close()
        except Exception:  # noqa: BLE001
            pass
    return {
        "code": code,
        "expires_in": _CONNECT_TTL_SECONDS,
        "api_base": _api_base(request),
    }


@router.post("/connect", summary="插件用一次性连接码换取令牌")
def connect_extension(
    body: ExtensionConnectIn,
    db: Annotated[Session, Depends(get_db)],
) -> dict:
    client = _redis_client()
    key = f"enjiu:ext-connect:{body.code}"
    try:
        raw_user_id = client.get(key)
        if raw_user_id:
            client.delete(key)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=503, detail="连接服务暂不可用") from exc
    finally:
        try:
            client.close()
        except Exception:  # noqa: BLE001
            pass
    if not raw_user_id:
        raise HTTPException(status_code=400, detail="连接码已失效，请重新生成")
    try:
        user_id = int(raw_user_id)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail="连接码无效") from exc
    user = db.get(User, user_id)
    if user is None or not user.is_active:
        raise HTTPException(status_code=403, detail="账号不可用")
    return {
        "access_token": create_access_token(subject=user.id),
        "token_type": "bearer",
        "user": {"id": user.id, "username": user.username},
    }


def _raise(exc: capture_service.CaptureError) -> None:
    raise HTTPException(status_code=exc.status, detail=exc.message) from exc


@router.get("/targets", summary="扩展可用的保存目标")
def capture_targets(
    db: Annotated[Session, Depends(get_db)],
    ctx: PermissionDep,
) -> dict:
    return capture_service.list_targets(db, ctx)


@router.put("/settings", summary="保存默认目标")
def save_capture_settings(
    body: CaptureSettingsIn,
    db: Annotated[Session, Depends(get_db)],
    ctx: PermissionDep,
) -> dict:
    try:
        return capture_service.save_settings(
            db,
            ctx,
            default_kb_id=body.default_kb_id,
            default_folder_id=body.default_folder_id,
            default_visibility=body.default_visibility,
        )
    except capture_service.CaptureError as exc:
        _raise(exc)


@router.post("", summary="保存网页/选中/图片/链接到知识库")
def save_capture(
    body: CaptureIn,
    db: Annotated[Session, Depends(get_db)],
    ctx: PermissionDep,
) -> dict:
    try:
        return capture_service.create_capture(
            db,
            ctx,
            user_id=ctx.user_id,
            client_capture_id=body.client_capture_id,
            capture_type=body.capture_type,
            kb_id=body.kb_id,
            folder_id=body.folder_id,
            visibility=body.visibility,
            source_url=body.source_url,
            canonical_url=body.canonical_url,
            title=body.title,
            author=body.author,
            published_at=body.published_at,
            content_html=body.content_html,
            content_text=body.content_text,
            image_url=body.image_url,
            image_base64=body.image_base64,
            metadata=body.metadata,
        )
    except capture_service.CaptureError as exc:
        _raise(exc)
