"""分享页品牌素材：LOGO、背景、头像、浮窗图标、引导图。

与运行输入文件分开管理：素材是应用级长期资源，没有过期时间；key 带随机串，
公开读取走 `/public/app-assets/{key}`（分享页/嵌入页/浮窗都直接引用）。

对象存储由 `get_storage()` 决定，生产为 MinIO；校验只看文件头，不信任
客户端声明的 content-type，也不接受 SVG（可携带脚本）。
"""
from __future__ import annotations

import uuid
from typing import Any, Optional

from fastapi import HTTPException

from app.services.storage import StorageError, StorageUnavailable, get_storage

MAX_ASSET_BYTES = 10 * 1024 * 1024
ASSET_PREFIX = "workflow-apps/"
PUBLIC_ASSET_PATH = "/api/v1/public/app-assets/"

#: 上传用途 -> 应用表字段
ASSET_FIELDS: dict[str, str] = {
    "logo": "logo_url",
    "background": "background_url",
    "user_avatar": "user_avatar_url",
    "assistant_avatar": "assistant_avatar_url",
    "float_icon": "float_icon_url",
    "guide_image": "guide_image_url",
}

_EXT_CONTENT_TYPES = {
    "png": "image/png",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "gif": "image/gif",
    "webp": "image/webp",
}


def sniff_image(data: bytes) -> Optional[tuple[str, str]]:
    """按文件头识别图片类型，返回 (content_type, 扩展名)；不支持的类型返回 None。"""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png", "png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg", "jpg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif", "gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp", "webp"
    return None


def asset_url(key: str) -> str:
    return f"{PUBLIC_ASSET_PATH}{key}"


def key_from_url(url: str) -> Optional[str]:
    """从自己生成的素材地址里取回对象 key；外部 URL 返回 None。"""
    value = (url or "").strip()
    if not value.startswith(PUBLIC_ASSET_PATH):
        return None
    key = value[len(PUBLIC_ASSET_PATH):]
    if not key.startswith(ASSET_PREFIX) or ".." in key:
        return None
    return key


def _build_key(tenant_id: int, app_id: int, purpose: str, ext: str) -> str:
    return f"{ASSET_PREFIX}{int(tenant_id)}/{int(app_id)}/{purpose}-{uuid.uuid4().hex}.{ext}"


def save_app_asset(
    app,
    *,
    purpose: str,
    data: bytes,
) -> dict[str, Any]:
    """校验并写入对象存储，返回访问地址。

    只写对象、不改应用字段：素材与其它设置一样走「保存」统一提交，
    这样在弹窗里点「取消」不会把已保存的配置改掉。
    """
    field = ASSET_FIELDS.get(str(purpose or "").strip().lower())
    if field is None:
        raise HTTPException(status_code=400, detail="不支持的素材类型")
    purpose = str(purpose).strip().lower()
    if not data:
        raise HTTPException(status_code=400, detail="文件为空")
    if len(data) > MAX_ASSET_BYTES:
        limit = MAX_ASSET_BYTES // 1024 // 1024
        raise HTTPException(status_code=413, detail=f"图片超过上限 {limit}MB")
    sniffed = sniff_image(data)
    if sniffed is None:
        raise HTTPException(
            status_code=400, detail="只支持 PNG、JPG、GIF、WEBP 图片"
        )
    content_type, ext = sniffed
    key = _build_key(app.tenant_id, app.id, purpose, ext)
    try:
        get_storage().save_bytes(key, data, content_type=content_type)
    except StorageUnavailable as exc:
        raise HTTPException(status_code=503, detail="对象存储不可用，请稍后重试") from exc
    except StorageError as exc:
        raise HTTPException(status_code=503, detail="图片保存失败，请稍后重试") from exc
    return {
        "purpose": purpose,
        "url": asset_url(key),
        "content_type": content_type,
        "size": len(data),
    }


def release_replaced_asset(old_url: str, new_url: str) -> None:
    """替换素材后删除旧对象；外部 URL 或未变化时不动。"""
    if not old_url or old_url == new_url:
        return
    key = key_from_url(old_url)
    if key:
        _delete_quietly(key)


def _delete_quietly(key: str) -> None:
    try:
        get_storage().delete(key)
    except Exception:  # noqa: BLE001 - 清理失败不影响本次保存
        pass


def open_public_asset(key: str):
    """打开公开素材；不存在或越界返回 None。"""
    value = str(key or "").strip().lstrip("/")
    if not value.startswith(ASSET_PREFIX) or ".." in value:
        return None
    ext = value.rsplit(".", 1)[-1].lower() if "." in value else ""
    content_type = _EXT_CONTENT_TYPES.get(ext)
    if content_type is None:
        return None
    try:
        store = get_storage()
        stat = store.stat(value)
        if stat is None:
            return None
        return store.open(value), int(stat.get("size") or 0), content_type
    except StorageUnavailable:
        raise
    except StorageError:
        return None
    except Exception:  # noqa: BLE001 - 存储实现差异统一按缺失处理
        return None
