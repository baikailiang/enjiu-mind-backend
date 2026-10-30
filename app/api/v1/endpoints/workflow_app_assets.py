"""公开品牌素材的只读访问。

分享页、嵌入页和浮窗直接引用这些地址；对象存储在 MinIO，由后端代理输出，
不依赖存储桶的公开读策略。
"""
from __future__ import annotations

from typing import Iterator

from fastapi import APIRouter, HTTPException
from fastapi.responses import StreamingResponse

from app.services import workflow_app_asset_service as asset_service
from app.services.storage import StorageUnavailable

router = APIRouter(prefix="/public/app-assets", tags=["公开工作流应用"])

_CHUNK = 64 * 1024


def _iter_stream(stream) -> Iterator[bytes]:
    try:
        while True:
            chunk = stream.read(_CHUNK)
            if not chunk:
                break
            yield chunk
    finally:
        try:
            stream.close()
        except Exception:  # noqa: BLE001
            pass


@router.get("/{key:path}", summary="读取分享页品牌素材")
def get_public_app_asset(key: str) -> StreamingResponse:
    try:
        opened = asset_service.open_public_asset(key)
    except StorageUnavailable as exc:
        raise HTTPException(status_code=503, detail="对象存储不可用，请稍后重试") from exc
    if opened is None:
        raise HTTPException(status_code=404, detail="素材不存在")
    stream, size, content_type = opened
    return StreamingResponse(
        _iter_stream(stream),
        media_type=content_type,
        headers={
            # key 带随机串，内容不会原地变化，可以放心长缓存
            "Cache-Control": "public, max-age=31536000, immutable",
            "X-Content-Type-Options": "nosniff",
            "Content-Length": str(size),
        },
    )
