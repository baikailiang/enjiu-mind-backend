"""工作流运行输入的用户上传资产：校验、存储、读取与过期清理。

为什么单独一层而不是直接在端点里存文件：运行输入会在**执行器**里被消费
（文档提取节点、LLM 图片输入），而执行器可能跑在后台任务里、没有请求会话。
这一层把「按 tenant + workflow 校验资产」收敛成唯一入口，端点与执行器都走它，
避免两边各写一套权限判断。

格式白名单取三处支持范围的交集：
- 文档节点：pdf / docx / pptx / xlsx / txt / md / csv / json（与 `document_extractor`
  的解析能力一致：docling 能直接读 pptx / xlsx）
- 图片输入：png / jpeg / webp
- 上传校验：以魔数为准，扩展名只是白名单的一部分
所以 log / tif / bmp / gif / svg / 老版 doc·ppt·xls 一律在上传时拒绝，而不是等到运行时
才在某个节点里失败 —— 后者会让用户以为「上传成功了」。
"""
from __future__ import annotations

import hashlib
import io
import json
import logging
import re
import uuid
import warnings
import zipfile
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, BinaryIO, Iterable, Optional

from app.core.config import settings
from app.db.session import SessionLocal
from app.models.workflow_input_asset import WfInputAsset
from app.services.storage import StorageError, get_storage

log = logging.getLogger(__name__)

KIND_DOCUMENT = "document"
KIND_IMAGE = "image"
ASSET_KINDS = (KIND_DOCUMENT, KIND_IMAGE)

DOCUMENT_EXTS = {".pdf", ".docx", ".pptx", ".xlsx", ".txt", ".md", ".csv", ".json"}
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp"}

_TEXT_EXTS = {".txt", ".md", ".csv", ".json"}
_PPTX_CONTENT_TYPE = "application/vnd.openxmlformats-officedocument.presentationml.presentation"
_XLSX_CONTENT_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
_DOCX_CONTENT_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
#: OOXML（docx / pptx / xlsx）都是 ZIP 包，必须带的成员与对应的人话名
_OOXML_REQUIRED = {
    ".docx": ("word/document.xml", "Word DOCX", ".docx 文件"),
    ".pptx": ("ppt/presentation.xml", "PowerPoint PPTX", ".pptx 文件"),
    ".xlsx": ("xl/workbook.xml", "Excel XLSX", ".xlsx 文件"),
}
_OOXML_MACRO_MEMBERS = ("word/vbaProject.bin", "ppt/vbaProject.bin", "xl/vbaProject.bin")
_CONTENT_TYPES = {
    ".pdf": "application/pdf",
    ".docx": _DOCX_CONTENT_TYPE,
    ".pptx": _PPTX_CONTENT_TYPE,
    ".xlsx": _XLSX_CONTENT_TYPE,
    ".txt": "text/plain; charset=utf-8",
    ".md": "text/markdown; charset=utf-8",
    ".csv": "text/csv; charset=utf-8",
    ".json": "application/json",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
}
_EXT_OF_MIME = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
}
_IMAGE_FORMATS = {"PNG": "image/png", "JPEG": "image/jpeg", "WEBP": "image/webp"}
_ASSET_REF_RE = re.compile(r"^asset://(\d+)$")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")


class InputAssetError(ValueError):
    """资产不存在 / 已过期 / 类型不符 / 内容不合法（端点转 400/404，执行器转可读错误）。"""

    def __init__(self, message: str, suggestion: str = "") -> None:
        super().__init__(message)
        self.suggestion = suggestion


class InputAssetStorageError(RuntimeError):
    """对象存储不可用（端点转 503，不让服务崩）。"""


@dataclass(frozen=True)
class PreparedUpload:
    kind: str
    original_name: str
    ext: str
    content_type: str
    data: bytes


@dataclass(frozen=True)
class InputAssetInfo:
    id: int
    tenant_id: int
    workflow_id: int
    kind: str
    original_name: str
    content_type: str
    size_bytes: int
    storage_key: str
    expires_at: datetime


def _max_bytes() -> int:
    try:
        return max(1, int(getattr(settings, "WORKFLOW_INPUT_MAX_BYTES", 20 * 1024 * 1024)))
    except (TypeError, ValueError):
        return 20 * 1024 * 1024


def _ttl_hours() -> int:
    try:
        return max(1, int(getattr(settings, "WORKFLOW_INPUT_ASSET_TTL_HOURS", 24)))
    except (TypeError, ValueError):
        return 24


def max_bytes_for_kind(kind: str) -> int:
    return _max_bytes()


def asset_ref(asset_id: int) -> str:
    return f"asset://{int(asset_id)}"


def sanitize_filename(raw: str) -> str:
    """去掉路径与控制字符，保留可读文件名（扩展名只保留一次）。"""
    name = (raw or "").replace("\\", "/").split("/")[-1]
    name = _CONTROL_RE.sub("", name).strip().strip(".")
    if not name:
        name = "file"
    suffix = Path(name).suffix[:16]
    stem = name[: -len(suffix)] if suffix else name
    stem = stem[: max(1, 200 - len(suffix))].rstrip(".") or "file"
    return f"{stem}{suffix}"


def _ext_of(filename: str) -> str:
    return Path(filename).suffix.lower()


def prepare_upload(kind: str, filename: str, data: bytes) -> PreparedUpload:
    """按 kind 白名单校验内容，返回可直接落存储的字节。

    图片会重新编码（剥离 EXIF / ICC / 动画帧），文档只做校验不转码。
    """
    if kind not in ASSET_KINDS:
        raise InputAssetError("不支持的上传类型：只允许 document 或 image")
    if not data:
        raise InputAssetError("上传的文件是空的", "换一个非空文件再试。")
    if len(data) > _max_bytes():
        raise InputAssetError(
            f"文件超过上限 {_max_bytes() // 1024 // 1024}MB",
            "压缩或拆分文件后再上传。",
        )

    name = sanitize_filename(filename)
    ext = _ext_of(name)
    if kind == KIND_DOCUMENT:
        return _prepare_document(name, ext, data)
    return _prepare_image(name, ext, data)


def _prepare_document(name: str, ext: str, data: bytes) -> PreparedUpload:
    if ext not in DOCUMENT_EXTS:
        raise InputAssetError(
            f"不支持的文档格式：{ext or '(无扩展名)'}",
            "支持 PDF / DOCX / PPTX / XLSX / TXT / MD / CSV / JSON；"
            "LOG、老的 .doc/.ppt/.xls 请另存为上述格式后上传。",
        )
    if ext == ".pdf":
        if b"%PDF-" not in data[:1024]:
            raise InputAssetError("文件内容不是 PDF（缺少 %PDF 文件头）", "确认文件没有损坏或被改了扩展名。")
        return PreparedUpload(KIND_DOCUMENT, name, ".pdf", _CONTENT_TYPES[".pdf"], data)
    if ext in _OOXML_REQUIRED:
        _validate_ooxml(ext, data)
        return PreparedUpload(KIND_DOCUMENT, name, ext, _CONTENT_TYPES[ext], data)

    text = _decode_text(data, ext)
    if ext == ".json":
        try:
            json.loads(text)
        except json.JSONDecodeError as exc:
            raise InputAssetError(
                f"JSON 文件无法解析（第 {exc.lineno} 行）：{exc.msg}",
                "修正 JSON 语法后再上传。",
            ) from exc
    normalized = text.encode("utf-8")
    return PreparedUpload(KIND_DOCUMENT, name, ext, _CONTENT_TYPES[ext], normalized)


def _decode_text(data: bytes, ext: str) -> str:
    if b"\x00" in data:
        raise InputAssetError(f"{ext} 文件里含有空字节，看起来不是纯文本", "另存为 UTF-8 文本后再上传。")
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        try:
            text = data.decode("gb18030")
        except UnicodeDecodeError as exc:
            raise InputAssetError(
                f"{ext} 文件不是 UTF-8 或 GB18030 文本",
                "用记事本 / VS Code 另存为 UTF-8 后再上传。",
            ) from exc
    # 允许 \t \n \r，其余控制字符占比过高说明是二进制文件改了扩展名
    controls = sum(1 for ch in text if ord(ch) < 0x20 and ch not in "\t\n\r")
    if text and controls / max(1, len(text)) > 0.01:
        raise InputAssetError(
            f"{ext} 文件含大量不可打印字符，看起来不是文本文件",
            "确认文件格式与扩展名一致后再上传。",
        )
    return text


def _validate_ooxml(ext: str, data: bytes) -> None:
    """校验 docx / pptx / xlsx：ZIP 魔数、必备成员、宏、加密、路径、解压炸弹。

    三者是同一套 OOXML 容器，只有「必备成员」不同。共用一份实现是为了让
    zip bomb / 加密 / 宏这些安全门槛只维护一次 —— 各写一份迟早漏一个。
    """
    required_member, label, ext_hint = _OOXML_REQUIRED[ext]
    if not data.startswith(b"PK\x03\x04"):
        raise InputAssetError(
            f"文件内容不是 {label}（缺少 ZIP 文件头）", "确认文件没有损坏或被改了扩展名。"
        )
    max_uncompressed = int(getattr(settings, "WORKFLOW_INPUT_DOCX_MAX_UNCOMPRESSED_BYTES", 200 * 1024 * 1024))
    max_entries = int(getattr(settings, "WORKFLOW_INPUT_DOCX_MAX_ENTRIES", 2000))
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            infos = zf.infolist()
            if len(infos) > max_entries:
                raise InputAssetError(f"{label} 内部文件数量超过上限（{max_entries}）", f"换一个正常的 {ext_hint}。")
            names = {info.filename for info in infos}
            if "[Content_Types].xml" not in names or required_member not in names:
                raise InputAssetError(
                    f"这个 ZIP 不是 {label}（缺少 {required_member}）", f"请上传 {ext_hint}。"
                )
            if any(member in names for member in _OOXML_MACRO_MEMBERS):
                raise InputAssetError(
                    f"不支持带宏的 {label}（含 vbaProject.bin）", f"另存为普通 {ext_hint} 再上传。"
                )
            for info in infos:
                if info.flag_bits & 0x1:
                    raise InputAssetError(f"{label} 是加密的，无法读取", "取消密码保护后再上传。")
                if info.filename.startswith(("/", "\\")) or ".." in Path(info.filename).parts:
                    raise InputAssetError(f"{label} 内部路径不合法", f"换一个正常的 {ext_hint}。")
            total = 0
            # 逐条真实解压计数：central directory 里的 file_size 可以伪造，
            # 只信它会漏掉 zip bomb。读到上限就停，不把内容留在内存里。
            for info in infos:
                if info.is_dir():
                    continue
                with zf.open(info) as handle:
                    while True:
                        chunk = handle.read(1024 * 1024)
                        if not chunk:
                            break
                        total += len(chunk)
                        if total > max_uncompressed:
                            raise InputAssetError(
                                f"{label} 解压后超过 {max_uncompressed // 1024 // 1024}MB，已拒绝",
                                "压缩图片或拆分文档后再上传。",
                            )
    except zipfile.BadZipFile as exc:
        raise InputAssetError(f"{label} 压缩包已损坏", f"重新另存为 {ext_hint} 后再上传。") from exc


def _prepare_image(name: str, ext: str, data: bytes) -> PreparedUpload:
    if ext not in IMAGE_EXTS:
        raise InputAssetError(
            f"不支持的图片格式：{ext or '(无扩展名)'}",
            "只支持 PNG / JPG / JPEG / WEBP；GIF、SVG、BMP、TIFF 请先转换。",
        )
    try:
        from PIL import Image, ImageOps, UnidentifiedImageError
    except ImportError as exc:  # pragma: no cover - 部署缺依赖时给出可读错误
        raise InputAssetError("服务端缺少图片处理组件（Pillow）", "请联系管理员安装 Pillow。") from exc

    max_pixels = int(getattr(settings, "WORKFLOW_INPUT_IMAGE_MAX_PIXELS", 40_000_000))
    output_limit = int(getattr(settings, "WORKFLOW_INPUT_IMAGE_OUTPUT_MAX_BYTES", 10 * 1024 * 1024))
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(data)) as probe:
                fmt = (probe.format or "").upper()
                if fmt not in _IMAGE_FORMATS:
                    raise InputAssetError(
                        f"图片实际是 {fmt or '未知格式'}，不在支持范围内",
                        "只支持 PNG / JPG / WEBP。",
                    )
                if getattr(probe, "n_frames", 1) > 1:
                    raise InputAssetError("不支持动图", "导出为单帧 PNG / JPG / WEBP 后再上传。")
                width, height = probe.size
                if width <= 0 or height <= 0:
                    raise InputAssetError("图片尺寸不合法", "换一张图片再试。")
                if width * height > max_pixels:
                    raise InputAssetError(
                        f"图片像素 {width}×{height} 超过上限 {max_pixels // 1_000_000}MP",
                        "缩小尺寸后再上传。",
                    )
                probe.verify()
            # verify() 之后对象不可复用，重新打开做实际解码/转码
            with Image.open(io.BytesIO(data)) as source:
                image = ImageOps.exif_transpose(source)
                mime = _IMAGE_FORMATS[fmt]
                if fmt == "JPEG":
                    image = image.convert("RGB") if image.mode != "RGB" else image
                elif image.mode not in ("RGB", "RGBA", "L"):
                    image = image.convert("RGBA")
                encoded = _encode_image(image, fmt, output_limit)
    except InputAssetError:
        raise
    except (Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
        raise InputAssetError("图片像素过大，已拒绝解码", "缩小尺寸后再上传。") from exc
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        raise InputAssetError(
            "图片内容无法解码，可能已损坏或不是真实图片",
            "换一张 PNG / JPG / WEBP 图片再上传。",
        ) from exc

    return PreparedUpload(
        KIND_IMAGE,
        name,
        _EXT_OF_MIME[mime],
        mime,
        encoded,
    )


def _encode_image(image: Any, fmt: str, output_limit: int) -> bytes:
    """重新编码并逐级缩小，直到不超过上限。不传 exif/icc，元数据自然被剥离。"""
    from PIL import Image

    original = image
    for max_side in (None, 4096, 3072, 2048, 1600, 1200):
        target = original
        if max_side is not None and max(original.size) > max_side:
            target = original.copy()
            target.thumbnail((max_side, max_side), Image.LANCZOS)
        buffer = io.BytesIO()
        if fmt == "JPEG":
            target.save(buffer, "JPEG", quality=90, optimize=True, progressive=True)
        elif fmt == "PNG":
            target.save(buffer, "PNG", optimize=True)
        else:
            target.save(buffer, "WEBP", quality=90, method=4)
        if buffer.tell() <= output_limit:
            return buffer.getvalue()
    raise InputAssetError(
        f"图片重新编码后仍超过 {output_limit // 1024 // 1024}MB",
        "缩小图片尺寸或降低质量后再上传。",
    )


def store_upload(
    db,
    *,
    tenant_id: int,
    workflow_id: int,
    uploader_id: int,
    kind: str,
    filename: str,
    data: bytes,
) -> WfInputAsset:
    prepared = prepare_upload(kind, filename, data)
    key = (
        f"tenants/{int(tenant_id)}/workflows/{int(workflow_id)}/inputs/"
        f"{uuid.uuid4().hex}{prepared.ext}"
    )
    try:
        get_storage().save_bytes(key, prepared.data, prepared.content_type)
    except (StorageError, OSError) as exc:
        raise InputAssetStorageError("对象存储不可用，文件没有保存成功") from exc

    asset = WfInputAsset(
        tenant_id=int(tenant_id),
        workflow_id=int(workflow_id),
        uploader_id=int(uploader_id),
        kind=prepared.kind,
        original_name=prepared.original_name[:255],
        content_type=prepared.content_type,
        size_bytes=len(prepared.data),
        sha256=hashlib.sha256(prepared.data).hexdigest(),
        storage_key=key,
        expires_at=datetime.now() + timedelta(hours=_ttl_hours()),
    )
    try:
        db.add(asset)
        db.commit()
        db.refresh(asset)
    except Exception:
        db.rollback()
        try:
            get_storage().delete(key)
        except Exception:  # noqa: BLE001 - 清理失败不能盖住原始异常
            log.warning("上传资产入库失败后删除对象也失败：%s", key, exc_info=True)
        raise
    try:
        purge_expired(db, limit=20)
    except Exception:  # noqa: BLE001 - 机会式清理不能影响本次上传
        log.warning("过期输入资产清理失败", exc_info=True)
        try:
            db.rollback()
        except Exception:  # noqa: BLE001
            log.debug("清理失败后回滚会话也失败", exc_info=True)
    return asset


def asset_descriptor(asset: WfInputAsset | InputAssetInfo) -> dict[str, Any]:
    return {
        "asset_id": int(asset.id),
        "kind": asset.kind,
        "name": asset.original_name,
        "content_type": asset.content_type,
        "size": int(asset.size_bytes),
        "ref": asset_ref(asset.id),
        "expires_at": asset.expires_at.isoformat(timespec="seconds"),
    }


def _asset_id_of(value: Any) -> Optional[int]:
    """从字符串 / 描述对象里取资产 id；不是资产引用返回 None。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        match = _ASSET_REF_RE.match(text)
        if match:
            return int(match.group(1))
        if text.isdigit():
            return int(text)
        return None
    if isinstance(value, dict):
        for key in ("asset_id", "ref"):
            if key in value:
                parsed = _asset_id_of(value.get(key))
                if parsed is not None:
                    return parsed
    return None


def describe_asset_ref(value: Any) -> Optional[int]:
    """识别配置里的资产引用。

    与 `image_input.normalize_refs` 的错误口径一致：结构化对象里没有可识别字段时
    直接报错，绝不静默当成空值 —— 否则用户看到的是「节点跑成功了，但没读到文件」。
    """
    asset_id = _asset_id_of(value)
    if asset_id is not None:
        return asset_id
    if isinstance(value, dict):
        raise InputAssetError(
            "文件输入对象里没有 asset_id / ref",
            "从开始节点的文件变量取值，或使用上传接口返回的 ref（形如 asset://123）。",
        )
    return None


def _candidate_ids(value: Any, *, max_items: int) -> list[int]:
    items: Iterable[Any] = value if isinstance(value, (list, tuple)) else [value]
    ids: list[int] = []
    for item in items:
        if item is None or (isinstance(item, str) and not item.strip()):
            continue
        asset_id = describe_asset_ref(item)
        if asset_id is None:
            text = str(item)[:120]
            raise InputAssetError(
                f"文件输入不是上传资产引用：{text}",
                "先用上传接口把文件传成资产，再在运行输入里传 asset://id（或上传接口返回的对象）。",
            )
        ids.append(asset_id)
    if len(ids) > max_items:
        raise InputAssetError(
            f"一次最多引用 {max_items} 个文件，当前 {len(ids)} 个",
            "减少文件数量后再试。",
        )
    return ids


def _session():
    return SessionLocal()


def resolve_input_assets(
    value: Any,
    *,
    tenant_id: Optional[int],
    workflow_id: Optional[int],
    kind: str,
    max_items: int = 1,
) -> list[dict[str, Any]]:
    """把运行输入里的资产引用解析成可信描述（按 tenant + workflow 复核）。"""
    asset_ids = _candidate_ids(value, max_items=max_items)
    if not asset_ids:
        return []
    if tenant_id is None or workflow_id is None:
        raise InputAssetError("文件输入只能在已保存的工作流运行中使用", "请先保存工作流，再重新上传并运行。")
    with _session() as db:  # type: ignore[call-arg]
        rows = (
            db.query(WfInputAsset)
            .filter(
                WfInputAsset.id.in_(asset_ids),
                WfInputAsset.tenant_id == int(tenant_id),
                WfInputAsset.workflow_id == int(workflow_id),
            )
            .all()
        )
    by_id = {row.id: row for row in rows}
    now = datetime.now()
    out: list[dict[str, Any]] = []
    for asset_id in asset_ids:
        row = by_id.get(asset_id)
        if row is None or row.expires_at <= now:
            raise InputAssetError(
                f"文件不存在或已过期（资产 #{asset_id}）",
                "重新上传文件后再运行。上传的临时文件默认保留 24 小时。",
            )
        if row.kind != kind:
            raise InputAssetError(
                f"资产 #{asset_id} 是{'图片' if row.kind == KIND_IMAGE else '文档'}，"
                f"不能填到{'文档' if kind == KIND_DOCUMENT else '图片'}输入里",
                "检查开始节点的变量类型与上传入口是否一致。",
            )
        out.append(asset_descriptor(row))
    return out


def _info_of(row: WfInputAsset) -> InputAssetInfo:
    return InputAssetInfo(
        id=row.id,
        tenant_id=row.tenant_id,
        workflow_id=row.workflow_id,
        kind=row.kind,
        original_name=row.original_name,
        content_type=row.content_type,
        size_bytes=row.size_bytes,
        storage_key=row.storage_key,
        expires_at=row.expires_at,
    )


def load_asset(
    asset_id: int,
    *,
    tenant_id: Optional[int],
    workflow_id: Optional[int],
    kind: Optional[str] = None,
) -> InputAssetInfo:
    if tenant_id is None or workflow_id is None:
        raise InputAssetError("文件输入只能在已保存的工作流运行中使用", "请先保存工作流，再重新上传并运行。")
    with _session() as db:  # type: ignore[call-arg]
        row = (
            db.query(WfInputAsset)
            .filter(
                WfInputAsset.id == int(asset_id),
                WfInputAsset.tenant_id == int(tenant_id),
                WfInputAsset.workflow_id == int(workflow_id),
            )
            .one_or_none()
        )
        if row is None or row.expires_at <= datetime.now():
            raise InputAssetError(
                f"文件不存在或已过期（资产 #{asset_id}）",
                "重新上传文件后再运行。上传的临时文件默认保留 24 小时。",
            )
        if kind is not None and row.kind != kind:
            raise InputAssetError(
                f"资产 #{asset_id} 不是{'文档' if kind == KIND_DOCUMENT else '图片'}",
                "检查节点配置里引用的变量类型。",
            )
        return _info_of(row)


def read_asset_bytes(
    asset_id: int,
    *,
    tenant_id: Optional[int],
    workflow_id: Optional[int],
    kind: Optional[str] = None,
) -> tuple[bytes, InputAssetInfo]:
    info = load_asset(asset_id, tenant_id=tenant_id, workflow_id=workflow_id, kind=kind)
    try:
        with get_storage().open(info.storage_key) as handle:
            data = _read_limited(handle, _max_bytes())
    except FileNotFoundError as exc:
        raise InputAssetError(
            f"文件内容已丢失（资产 #{asset_id}）",
            "重新上传文件后再运行。",
        ) from exc
    except StorageError as exc:
        raise InputAssetStorageError("对象存储不可用，暂时读不到文件") from exc
    except OSError as exc:
        raise InputAssetError(
            f"文件内容读取失败（资产 #{asset_id}）",
            "稍后重试；若持续失败，请重新上传文件。",
        ) from exc
    return data, info


def _read_limited(handle: BinaryIO, limit: int) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = handle.read(1024 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > limit:
            raise InputAssetError(f"文件超过上限 {limit // 1024 // 1024}MB", "重新上传更小的文件。")
        chunks.append(chunk)
    return b"".join(chunks)


def purge_expired(db, *, limit: int = 100) -> int:
    """删除过期资产记录与对象。单次限量，避免一次清理卡住请求。"""
    try:
        limit = max(1, min(int(limit), 1000))
    except (TypeError, ValueError):
        limit = 100
    rows = (
        db.query(WfInputAsset)
        .filter(WfInputAsset.expires_at <= datetime.now())
        .order_by(WfInputAsset.expires_at.asc())
        .limit(limit)
        .all()
    )
    if not rows:
        return 0
    storage = get_storage()
    removed = 0
    for row in rows:
        try:
            storage.delete(row.storage_key)
        except Exception:  # noqa: BLE001 - 对象可能已不存在 / 存储暂时不可用
            log.warning("过期输入资产对象删除失败：%s", row.storage_key, exc_info=True)
        db.delete(row)
        removed += 1
    db.commit()
    return removed
