"""文档上传校验（协作仓库项目文件复用）。

工作流输入资产功能已移除，但协作仓库在把项目文件喂给任务智能体前仍要做同一套
内容校验：扩展名白名单、PDF / OOXML 魔数、宏 / 加密 / 路径 / 解压炸弹检查。
原工作流输入资产的校验逻辑里，文档这一支保留下来作为唯一出处。
"""
import io
import json
import logging
import re
import zipfile
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger(__name__)

#: 单个文本文档的上限（协作仓库本身另限制 8MB，这里兜底）。
MAX_DOCUMENT_BYTES = 20 * 1024 * 1024

DOCUMENT_EXTS = {".pdf", ".docx", ".pptx", ".xlsx", ".txt", ".md", ".csv", ".json"}

_DOCX_CONTENT_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
_PPTX_CONTENT_TYPE = "application/vnd.openxmlformats-officedocument.presentationml.presentation"
_XLSX_CONTENT_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
_CONTENT_TYPES = {
    ".pdf": "application/pdf",
    ".docx": _DOCX_CONTENT_TYPE,
    ".pptx": _PPTX_CONTENT_TYPE,
    ".xlsx": _XLSX_CONTENT_TYPE,
    ".txt": "text/plain; charset=utf-8",
    ".md": "text/markdown; charset=utf-8",
    ".csv": "text/csv; charset=utf-8",
    ".json": "application/json",
}
#: OOXML（docx / pptx / xlsx）都是 ZIP 包，必须带的成员与对应的人话名
_OOXML_REQUIRED = {
    ".docx": ("word/document.xml", "Word DOCX", ".docx 文件"),
    ".pptx": ("ppt/presentation.xml", "PowerPoint PPTX", ".pptx 文件"),
    ".xlsx": ("xl/workbook.xml", "Excel XLSX", ".xlsx 文件"),
}
_OOXML_MACRO_MEMBERS = ("word/vbaProject.bin", "ppt/vbaProject.bin", "xl/vbaProject.bin")
_OOXML_MAX_UNCOMPRESSED_BYTES = 200 * 1024 * 1024
_OOXML_MAX_ENTRIES = 2000
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")


class DocumentUploadError(ValueError):
    """文件内容不合法（调用方转 422 / 400 并给出可读原因）。"""

    def __init__(self, message: str, suggestion: str = "") -> None:
        super().__init__(message)
        self.suggestion = suggestion


@dataclass(frozen=True)
class PreparedDocument:
    original_name: str
    ext: str
    content_type: str
    data: bytes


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


def prepare_document(filename: str, data: bytes) -> PreparedDocument:
    """按文档白名单校验内容，返回可直接解析的字节。"""
    if not data:
        raise DocumentUploadError("上传的文件是空的", "换一个非空文件再试。")
    if len(data) > MAX_DOCUMENT_BYTES:
        raise DocumentUploadError(
            f"文件超过上限 {MAX_DOCUMENT_BYTES // 1024 // 1024}MB",
            "压缩或拆分文件后再上传。",
        )

    name = sanitize_filename(filename)
    ext = Path(name).suffix.lower()
    if ext not in DOCUMENT_EXTS:
        raise DocumentUploadError(
            f"不支持的文档格式：{ext or '(无扩展名)'}",
            "支持 PDF / DOCX / PPTX / XLSX / TXT / MD / CSV / JSON；"
            "LOG、老的 .doc/.ppt/.xls 请另存为上述格式后上传。",
        )
    if ext == ".pdf":
        if b"%PDF-" not in data[:1024]:
            raise DocumentUploadError("文件内容不是 PDF（缺少 %PDF 文件头）", "确认文件没有损坏或被改了扩展名。")
        return PreparedDocument(name, ".pdf", _CONTENT_TYPES[".pdf"], data)
    if ext in _OOXML_REQUIRED:
        _validate_ooxml(ext, data)
        return PreparedDocument(name, ext, _CONTENT_TYPES[ext], data)

    text = _decode_text(data, ext)
    if ext == ".json":
        try:
            json.loads(text)
        except json.JSONDecodeError as exc:
            raise DocumentUploadError(
                f"JSON 文件无法解析（第 {exc.lineno} 行）：{exc.msg}",
                "修正 JSON 语法后再上传。",
            ) from exc
    normalized = text.encode("utf-8")
    return PreparedDocument(name, ext, _CONTENT_TYPES[ext], normalized)


def _decode_text(data: bytes, ext: str) -> str:
    if b"\x00" in data:
        raise DocumentUploadError(f"{ext} 文件里含有空字节，看起来不是纯文本", "另存为 UTF-8 文本后再上传。")
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        try:
            text = data.decode("gb18030")
        except UnicodeDecodeError as exc:
            raise DocumentUploadError(
                f"{ext} 文件不是 UTF-8 或 GB18030 文本",
                "用记事本 / VS Code 另存为 UTF-8 后再上传。",
            ) from exc
    # 允许 \t \n \r，其余控制字符占比过高说明是二进制文件改了扩展名
    controls = sum(1 for ch in text if ord(ch) < 0x20 and ch not in "\t\n\r")
    if text and controls / max(1, len(text)) > 0.01:
        raise DocumentUploadError(
            f"{ext} 文件含大量不可打印字符，看起来不是文本文件",
            "确认文件格式与扩展名一致后再上传。",
        )
    return text


def _validate_ooxml(ext: str, data: bytes) -> None:
    """校验 docx / pptx / xlsx：ZIP 魔数、必备成员、宏、加密、路径、解压炸弹。"""
    required_member, label, ext_hint = _OOXML_REQUIRED[ext]
    if not data.startswith(b"PK\x03\x04"):
        raise DocumentUploadError(
            f"文件内容不是 {label}（缺少 ZIP 文件头）", "确认文件没有损坏或被改了扩展名。"
        )
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            infos = zf.infolist()
            if len(infos) > _OOXML_MAX_ENTRIES:
                raise DocumentUploadError(f"{label} 内部文件数量超过上限（{_OOXML_MAX_ENTRIES}）", f"换一个正常的 {ext_hint}。")
            names = {info.filename for info in infos}
            if "[Content_Types].xml" not in names or required_member not in names:
                raise DocumentUploadError(
                    f"这个 ZIP 不是 {label}（缺少 {required_member}）", f"请上传 {ext_hint}。"
                )
            if any(member in names for member in _OOXML_MACRO_MEMBERS):
                raise DocumentUploadError(
                    f"不支持带宏的 {label}（含 vbaProject.bin）", f"另存为普通 {ext_hint} 再上传。"
                )
            for info in infos:
                if info.flag_bits & 0x1:
                    raise DocumentUploadError(f"{label} 是加密的，无法读取", "取消密码保护后再上传。")
                if info.filename.startswith(("/", "\\")) or ".." in Path(info.filename).parts:
                    raise DocumentUploadError(f"{label} 内部路径不合法", f"换一个正常的 {ext_hint}。")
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
                        if total > _OOXML_MAX_UNCOMPRESSED_BYTES:
                            raise DocumentUploadError(
                                f"{label} 解压后超过 {_OOXML_MAX_UNCOMPRESSED_BYTES // 1024 // 1024}MB，已拒绝",
                                "压缩图片或拆分文档后再上传。",
                            )
    except zipfile.BadZipFile as exc:
        raise DocumentUploadError(f"{label} 压缩包已损坏", f"重新另存为 {ext_hint} 后再上传。") from exc
