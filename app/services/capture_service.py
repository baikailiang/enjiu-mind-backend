"""浏览器扩展采集：把网页/选中/图片/链接保存为知识库文档。

复用现有导入任务：采集内容落对象存储后建 task，后续解析/切分/向量/概览/地图/专题
全部由已有管线处理。这里只负责目标校验、内容清洗、幂等与去重。
"""
from __future__ import annotations

import base64
import hashlib
import io
import ipaddress
import json
import logging
import re
import socket
import uuid
from datetime import datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlparse

import httpx
from sqlalchemy.exc import IntegrityError

from app.core.config import settings
from app.models.capture import (
    CAPTURE_STATUS_DUPLICATE,
    CAPTURE_STATUS_FAILED,
    CAPTURE_STATUS_QUEUED,
    CAPTURE_TYPE_IMAGE,
    CAPTURE_TYPE_LINK,
    CAPTURE_TYPE_PAGE,
    CAPTURE_TYPE_SELECTION,
    CAPTURE_VISIBILITY_KB,
    CAPTURE_VISIBILITY_PRIVATE,
    KbCapture,
    UserCaptureSettings,
)
from app.models.import_task import (
    IMPORT_STATUS_FAILED,
    KnowledgeImportTask,
)
from app.models.knowledge import KnowledgeBase
from app.models.knowledge_folder import KnowledgeFolder
from app.services import import_task_service, knowledge_service, parsed_store, permission_service
from app.services.permission_service import VISIBILITY_PRIVATE
from app.services.storage import get_storage
from app.services.storage.base import build_object_key
from app.services.storage.local import LocalStorage

log = logging.getLogger(__name__)

MAX_HTML_CHARS = 1_200_000
MAX_TEXT_CHARS = 600_000
MAX_IMAGE_BYTES = 12 * 1024 * 1024
_CAPTURE_TYPES = {
    CAPTURE_TYPE_PAGE,
    CAPTURE_TYPE_SELECTION,
    CAPTURE_TYPE_IMAGE,
    CAPTURE_TYPE_LINK,
}


class CaptureError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


class _MarkdownParser(HTMLParser):
    """轻量 HTML -> Markdown：只保留正文结构，输出纯文本，天然避免 XSS。"""

    _SKIP = {
        "script",
        "style",
        "noscript",
        "nav",
        "footer",
        "aside",
        "form",
        "button",
        "svg",
        "iframe",
        "template",
    }
    _BLOCK = {
        "p",
        "div",
        "section",
        "article",
        "main",
        "header",
        "tr",
        "table",
        "ul",
        "ol",
        "blockquote",
        "pre",
    }
    _HEADING = {"h1": "# ", "h2": "## ", "h3": "### ", "h4": "#### ", "h5": "##### ", "h6": "###### "}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._out: list[str] = []
        self._skip_depth = 0
        self._hrefs: list[str] = []

    def _newline(self, count: int = 1) -> None:
        if not self._out:
            return
        text = "".join(self._out)
        if text.endswith("\n" * count):
            return
        self._out.append("\n" * count)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        tag = tag.lower()
        if tag in self._SKIP:
            self._skip_depth += 1
            return
        if self._skip_depth:
            return
        if tag in self._BLOCK:
            self._newline(2)
        elif tag == "li":
            self._newline(1)
            self._out.append("- ")
        elif tag == "br":
            self._out.append("\n")
        elif tag in self._HEADING:
            self._newline(2)
            self._out.append(self._HEADING[tag])
        elif tag == "a":
            href = dict(attrs).get("href") or ""
            self._hrefs.append(href)
        elif tag == "img":
            src = dict(attrs).get("src") or ""
            alt = dict(attrs).get("alt") or ""
            safe = _safe_link(src)
            if safe:
                self._out.append(f"![{alt}]({safe})")

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in self._SKIP:
            self._skip_depth = max(0, self._skip_depth - 1)
            return
        if self._skip_depth:
            return
        if tag == "a" and self._hrefs:
            href = self._hrefs.pop()
            safe = _safe_link(href)
            if safe:
                self._out.append(f" ({safe})")
        elif tag in self._HEADING:
            self._newline(2)
        elif tag in self._BLOCK or tag == "li":
            self._newline(2 if tag in self._BLOCK else 1)

    def handle_data(self, data: str) -> None:
        if self._skip_depth:
            return
        self._out.append(data)

    def markdown(self) -> str:
        text = "".join(self._out)
        text = re.sub(r"[ \t]+\n", "\n", text)
        text = re.sub(r"\n{3,}", "\n\n", text)
        return text.strip()


def _safe_link(raw: str) -> str:
    value = str(raw or "").strip()
    if not value:
        return ""
    parsed = urlparse(value)
    if parsed.scheme not in ("http", "https"):
        return ""
    return value[:2048]


def html_to_markdown(html: str) -> str:
    parser = _MarkdownParser()
    try:
        parser.feed(html[:MAX_HTML_CHARS])
        parser.close()
    except Exception:  # noqa: BLE001 - 脏 HTML 不阻断保存
        log.warning("HTML 转 Markdown 失败，退回空正文", exc_info=True)
        return ""
    return parser.markdown()[:MAX_TEXT_CHARS]


def _safe_filename(title: str, suffix: str) -> str:
    name = re.sub(r'[\\/:*?"<>|\r\n]+', "_", (title or "").strip())
    name = re.sub(r"\s+", " ", name).strip(" ._") or "网页收藏"
    return f"{name[:120]}{suffix}"


def _build_body(title: str, url: str, author: str, published: str, body: str) -> str:
    safe_title = re.sub(r"[\r\n]+", " ", re.sub(r"<[^>]+>", "", title or "")).strip()
    lines = [f"# {safe_title or '网页收藏'}", ""]
    safe_url = _safe_link(url)
    if safe_url:
        lines.append(f"> 来源：{safe_url}")
    meta = " · ".join(
        re.sub(r"[\r\n]+", " ", item).strip()
        for item in (author, published)
        if item and item.strip()
    )
    if meta:
        lines.append(f"> {meta}")
    lines.extend(["", body.strip(), ""])
    return "\n".join(lines)


def _is_public_host(host: str) -> bool:
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        return False
    for info in infos:
        address = info[4][0]
        try:
            ip = ipaddress.ip_address(address)
        except ValueError:
            return False
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
        ):
            return False
    return True


def _image_from_base64(raw: str) -> tuple[bytes, str]:
    data = str(raw or "").strip()
    if not data:
        raise CaptureError(400, "图片内容为空")
    if "," in data and data.startswith("data:"):
        data = data.split(",", 1)[1]
    try:
        payload = base64.b64decode(data, validate=True)
    except Exception as exc:  # noqa: BLE001
        raise CaptureError(400, "图片编码不正确") from exc
    return payload, ""


def _validate_image(data: bytes) -> tuple[str, str]:
    if len(data) > MAX_IMAGE_BYTES:
        raise CaptureError(413, "图片超过 12MB")
    try:
        from PIL import Image

        with Image.open(io.BytesIO(data)) as image:
            fmt = (image.format or "").upper()
            image.verify()
    except Exception as exc:  # noqa: BLE001
        raise CaptureError(400, "不是有效图片") from exc
    mapping = {
        "JPEG": (".jpg", "image/jpeg"),
        "PNG": (".png", "image/png"),
        "WEBP": (".webp", "image/webp"),
        "GIF": (".gif", "image/gif"),
    }
    if fmt not in mapping:
        raise CaptureError(400, f"暂不支持 {fmt or '未知'} 图片")
    suffix, mime = mapping[fmt]
    return suffix, mime


def _download_image(url: str) -> tuple[bytes, str, str]:
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise CaptureError(400, "图片地址不合法")
    if not _is_public_host(parsed.hostname):
        raise CaptureError(400, "图片地址不允许访问")
    try:
        with httpx.Client(trust_env=False, timeout=20.0, follow_redirects=True) as client:
            with client.stream("GET", url) as response:
                response.raise_for_status()
                content_type = response.headers.get("content-type", "")
                if content_type and not (
                    content_type.startswith("image/")
                    or content_type.startswith("application/octet-stream")
                ):
                    raise CaptureError(400, "目标不是图片")
                chunks: list[bytes] = []
                size = 0
                for chunk in response.iter_bytes():
                    size += len(chunk)
                    if size > MAX_IMAGE_BYTES:
                        raise CaptureError(413, "图片超过 12MB")
                    chunks.append(chunk)
    except CaptureError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise CaptureError(400, "图片下载失败") from exc
    data = b"".join(chunks)
    suffix, mime = _validate_image(data)
    return data, suffix, mime


def _target_kb(db: Any, ctx: Any, kb_id: int):
    kb = knowledge_service.get_by_id(db, kb_id)
    if kb is None or not ctx.can_read_row(
        tenant_id=kb.tenant_id,
        visibility=kb.visibility,
        scope_id=kb.scope_id,
        owner_id=kb.owner_id,
    ):
        raise CaptureError(404, "知识库不存在")
    if not permission_service.can_write_kb(db, kb, ctx):
        raise CaptureError(403, "没有该知识库的写权限")
    return kb


def _normalize_visibility(value: Optional[str]) -> str:
    return (
        CAPTURE_VISIBILITY_KB
        if value == CAPTURE_VISIBILITY_KB
        else CAPTURE_VISIBILITY_PRIVATE
    )


def get_or_create_settings(db: Any, user_id: int, tenant_id: Optional[int]) -> UserCaptureSettings:
    row = db.query(UserCaptureSettings).filter_by(user_id=user_id).one_or_none()
    if row is None:
        row = UserCaptureSettings(
            user_id=user_id,
            tenant_id=tenant_id,
            default_visibility=CAPTURE_VISIBILITY_PRIVATE,
        )
        db.add(row)
        db.commit()
        db.refresh(row)
    return row


def list_targets(db: Any, ctx: Any) -> dict[str, Any]:
    rows, _ = knowledge_service.list_knowledge_bases(
        db,
        page=1,
        page_size=100,
        sort="updated",
        extra_conditions=ctx.kb_read_conditions(KnowledgeBase),
    )
    writable = [kb for kb in rows if permission_service.can_write_kb(db, kb, ctx)]
    ids = [kb.id for kb in writable]
    folders = (
        db.query(KnowledgeFolder).filter(KnowledgeFolder.kb_id.in_(ids)).all()
        if ids
        else []
    )
    folder_map: dict[int, list[dict[str, Any]]] = {kb_id: [] for kb_id in ids}
    for folder in folders:
        folder_map.setdefault(folder.kb_id, []).append(
            {"id": folder.id, "name": folder.name, "parent_id": folder.parent_id}
        )
    settings_row = get_or_create_settings(db, ctx.user_id, ctx.tenant_id)
    items = [
        {
            "id": kb.id,
            "name": kb.name,
            "folders": folder_map.get(kb.id, []),
        }
        for kb in writable
    ]
    default_kb_id = settings_row.default_kb_id
    if default_kb_id not in ids:
        default_kb_id = ids[0] if ids else None
    return {
        "items": items,
        "default": {
            "kb_id": default_kb_id,
            "folder_id": settings_row.default_folder_id
            if default_kb_id == settings_row.default_kb_id
            else None,
            "visibility": _normalize_visibility(settings_row.default_visibility),
        },
    }


def save_settings(
    db: Any,
    ctx: Any,
    *,
    default_kb_id: Optional[int],
    default_folder_id: Optional[int],
    default_visibility: str,
) -> dict[str, Any]:
    folder_id = None
    if default_kb_id is not None:
        _target_kb(db, ctx, default_kb_id)
        if default_folder_id is not None:
            folder = db.get(KnowledgeFolder, default_folder_id)
            if folder is None or folder.kb_id != default_kb_id:
                raise CaptureError(400, "目录不存在")
            folder_id = default_folder_id
    row = get_or_create_settings(db, ctx.user_id, ctx.tenant_id)
    row.default_kb_id = default_kb_id
    row.default_folder_id = folder_id
    row.default_visibility = _normalize_visibility(default_visibility)
    db.commit()
    return {
        "kb_id": row.default_kb_id,
        "folder_id": row.default_folder_id,
        "visibility": row.default_visibility,
    }


def _existing_capture(db: Any, user_id: int, client_capture_id: str) -> Optional[KbCapture]:
    return (
        db.query(KbCapture)
        .filter_by(user_id=user_id, client_capture_id=client_capture_id)
        .one_or_none()
    )


def _capture_result(
    capture: KbCapture,
    *,
    kb_name: str,
    duplicate_task_id: Optional[str] = None,
) -> dict[str, Any]:
    return {
        "capture_id": capture.id,
        "task_id": capture.task_id,
        "kb_id": capture.kb_id,
        "kb_name": kb_name,
        "status": capture.status,
        "duplicate": capture.status == CAPTURE_STATUS_DUPLICATE,
        "message": capture.error_message
        or (
            "内容已存在，已打开原文档"
            if capture.status == CAPTURE_STATUS_DUPLICATE
            else "已保存，正在后台导入"
        ),
    }


def create_capture(
    db: Any,
    ctx: Any,
    *,
    user_id: int,
    client_capture_id: str,
    capture_type: str,
    kb_id: int,
    folder_id: Optional[int],
    visibility: Optional[str],
    source_url: str,
    canonical_url: Optional[str],
    title: str,
    author: str = "",
    published_at: str = "",
    content_html: str = "",
    content_text: str = "",
    image_url: str = "",
    image_base64: str = "",
    metadata: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    if capture_type not in _CAPTURE_TYPES:
        raise CaptureError(400, "不支持的保存类型")
    if not client_capture_id.strip():
        raise CaptureError(400, "缺少保存标识")

    existing = _existing_capture(db, user_id, client_capture_id)
    if existing is not None:
        kb = knowledge_service.get_by_id(db, existing.kb_id)
        return _capture_result(existing, kb_name=getattr(kb, "name", ""))

    kb = _target_kb(db, ctx, kb_id)
    if folder_id is not None:
        folder = db.get(KnowledgeFolder, folder_id)
        if folder is None or folder.kb_id != kb_id:
            raise CaptureError(400, "目录不存在")
    visibility_mode = _normalize_visibility(visibility)

    title = re.sub(r"<[^>]+>", "", (title or "")).strip()[:512] or "网页收藏"
    source_url = (source_url or "").strip()[:2048]
    canonical_url = (canonical_url or "").strip()[:2048] or None

    image_mime = ""
    suffix = ".md"
    hash_source: bytes
    if capture_type == CAPTURE_TYPE_IMAGE:
        if image_base64:
            raw, _ = _image_from_base64(image_base64)
            suffix, image_mime = _validate_image(raw)
        elif image_url:
            raw, suffix, image_mime = _download_image(image_url)
        else:
            raise CaptureError(400, "没有图片内容")
        content_bytes = raw
        hash_source = raw
    else:
        if content_html.strip():
            body = html_to_markdown(content_html)
        else:
            body = (content_text or "").strip()[:MAX_TEXT_CHARS]
        if not body:
            raise CaptureError(400, "没有可保存的正文")
        if capture_type == CAPTURE_TYPE_LINK:
            body = body or f"[{title}]({source_url})"
        markdown = _build_body(title, source_url, author, published_at, body)
        content_bytes = markdown.encode("utf-8")
        # 去重只看正文：同一篇文章换标题/换平台链接也应视为同一内容
        hash_source = body.encode("utf-8")

    content_hash = hashlib.sha256(hash_source).hexdigest()
    duplicate = db.query(KnowledgeImportTask).filter(
        KnowledgeImportTask.kb_id == kb_id,
        KnowledgeImportTask.content_hash == content_hash,
        KnowledgeImportTask.status != IMPORT_STATUS_FAILED,
    ).order_by(KnowledgeImportTask.id.desc()).first()
    if duplicate is not None:
        capture = KbCapture(
            tenant_id=ctx.tenant_id,
            user_id=user_id,
            kb_id=kb_id,
            task_id=duplicate.task_id,
            client_capture_id=client_capture_id.strip(),
            capture_type=capture_type,
            source_url=source_url,
            canonical_url=canonical_url,
            title=title,
            author=(author or "")[:255] or None,
            published_at=(published_at or "")[:64] or None,
            content_hash=content_hash,
            status=CAPTURE_STATUS_DUPLICATE,
            metadata_json=json.dumps(metadata or {}, ensure_ascii=False)[:20000],
        )
        db.add(capture)
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            raced = _existing_capture(db, user_id, client_capture_id)
            if raced is not None:
                return _capture_result(raced, kb_name=kb.name)
            raise
        db.refresh(capture)
        return _capture_result(capture, kb_name=kb.name)

    task_id = uuid.uuid4().hex
    filename = _safe_filename(title, suffix)
    key = build_object_key(
        tenant_id=ctx.tenant_id or kb.tenant_id or 1,
        kb_id=kb_id,
        task_id=task_id,
        filename=filename,
    )
    storage = get_storage()
    try:
        stored = storage.save_bytes(
            key,
            content_bytes,
            content_type=image_mime or "text/markdown; charset=utf-8",
        )
    except Exception as exc:  # noqa: BLE001
        log.exception("采集内容写入存储失败：kb_id=%s", kb_id)
        raise CaptureError(503, "文件存储暂不可用") from exc

    source_path = (
        storage.local_path(key) if isinstance(storage, LocalStorage) else key
    )
    task = import_task_service.create_task(
        db,
        kb_id=kb_id,
        batch_id=uuid.uuid4().hex,
        task_id=task_id,
        filename=filename,
        file_size=stored.size,
        source_path=source_path,
        output_dir=parsed_store.task_prefix(kb_id=kb_id, task_id=task_id),
        config="{}",
        tenant_id=ctx.tenant_id,
        owner_id=user_id,
        scope_type=None,
        scope_id=None,
        visibility=VISIBILITY_PRIVATE if visibility_mode == CAPTURE_VISIBILITY_PRIVATE else None,
        storage_key=key,
        storage_driver=storage.driver,
        content_hash=content_hash,
        folder_id=folder_id,
        source_url=source_url or None,
        canonical_url=canonical_url,
    )
    capture = KbCapture(
        tenant_id=ctx.tenant_id,
        user_id=user_id,
        kb_id=kb_id,
        task_id=task_id,
        client_capture_id=client_capture_id.strip(),
        capture_type=capture_type,
        source_url=source_url,
        canonical_url=canonical_url,
        title=title,
        author=(author or "")[:255] or None,
        published_at=(published_at or "")[:64] or None,
        content_hash=content_hash,
        status=CAPTURE_STATUS_QUEUED,
        metadata_json=json.dumps(metadata or {}, ensure_ascii=False)[:20000],
    )
    db.add(capture)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raced = _existing_capture(db, user_id, client_capture_id)
        if raced is not None:
            try:
                storage.delete(key)
            except Exception:  # noqa: BLE001
                pass
            return _capture_result(raced, kb_name=kb.name)
        try:
            storage.delete(key)
        except Exception:  # noqa: BLE001
            pass
        raise
    except Exception:
        db.rollback()
        try:
            storage.delete(key)
        except Exception:  # noqa: BLE001
            pass
        raise
    db.refresh(task)
    db.refresh(capture)
    try:
        from app.tasks.import_tasks import run_import_task

        run_import_task.delay(task.task_id)
    except Exception:  # noqa: BLE001 - 队列不可用时任务仍留在 pending，可由运维重投
        log.warning("采集导入任务投递失败：task_id=%s", task.task_id, exc_info=True)
    return _capture_result(capture, kb_name=kb.name)
