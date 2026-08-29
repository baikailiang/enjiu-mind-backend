"""
可导入文档的格式白名单。

这里刻意**不** import docling：上传接口跑在 API 进程里，而 docling 体积很大，
首次 import 要好几秒（`import_task_service._parse_document` 里也是为了这个原因
才把 import 放进函数体）。所以格式清单在本模块声明，worker 侧的
`document_parser` 按同一份清单配置转换器，两边靠 `DOCLING_FORMAT_NAMES` 对齐。
"""
from pathlib import Path
from typing import Optional

# docling `InputFormat` 的成员名。document_parser 会用 getattr 逐个取，
# 装的 docling 版本没有某个成员就跳过——不同小版本枚举成员会增减。
DOCLING_FORMAT_NAMES: tuple[str, ...] = (
    "PDF",
    "DOCX",
    "PPTX",
    "XLSX",
    "IMAGE",
    "HTML",
    "MD",
    "CSV",
    "ASCIIDOC",
)

# 音频不经 docling，由 FunASR 转写成 Markdown（见 audio_transcriber）。
# 解析入口按这个元组分流，同时它也是下面白名单里「音频」那几项的唯一来源。
AUDIO_EXTENSIONS: tuple[str, ...] = (
    ".mp3",
    ".wav",
    ".m4a",
    ".aac",
    ".flac",
    ".ogg",
    ".opus",
    ".wma",
)

# 视频不经 docling：先做语音转写，深度模式再用 FFmpeg 间隔抽帧（见 video_processor）。
VIDEO_EXTENSIONS: tuple[str, ...] = (
    ".mp4",
    ".mov",
    ".avi",
    ".mkv",
    ".wmv",
    ".flv",
    ".webm",
)

# 纯文本不经 docling（docling 的 InputFormat 里没有 TXT），直接读成 Markdown 正文。
PLAIN_TEXT_EXTENSIONS: tuple[str, ...] = (".txt",)

# 整个文件就是一张图：走 docling 的 IMAGE 分支，靠 OCR 认出图里的文字。
# 向量化时 media_type 记成 image（正文全部来自 OCR），与普通文档区分开
IMAGE_EXTENSIONS: tuple[str, ...] = (
    ".png",
    ".jpg",
    ".jpeg",
    ".tif",
    ".tiff",
    ".bmp",
    ".webp",
)

# 扩展名 -> 展示给用户的格式名。顺序即提示里的展示顺序。
SUPPORTED_EXTENSIONS: dict[str, str] = {
    ".pdf": "PDF",
    ".docx": "Word",
    ".pptx": "PowerPoint",
    ".xlsx": "Excel",
    ".csv": "CSV",
    ".md": "Markdown",
    ".markdown": "Markdown",
    ".html": "HTML",
    ".htm": "HTML",
    ".xhtml": "HTML",
    ".adoc": "AsciiDoc",
    ".asciidoc": "AsciiDoc",
    **{ext: "图片" for ext in IMAGE_EXTENSIONS},
    **{ext: "音频" for ext in AUDIO_EXTENSIONS},
    **{ext: "视频" for ext in VIDEO_EXTENSIONS},
    **{ext: "纯文本" for ext in PLAIN_TEXT_EXTENSIONS},
}

# 用户很容易传上来、但确实解析不了的格式，给一句能照着做的提示，
# 而不是丢一个笼统的「不支持」。
UNSUPPORTED_HINTS: dict[str, str] = {
    ".doc": "旧版 Word 格式无法解析，请用 Word 另存为 .docx 后再上传",
    ".ppt": "旧版 PowerPoint 格式无法解析，请另存为 .pptx 后再上传",
    ".xls": "旧版 Excel 格式无法解析，请另存为 .xlsx 后再上传",
    ".pages": "Pages 文档无法解析，请导出为 PDF 或 .docx 后再上传",
    ".key": "Keynote 文档无法解析，请导出为 PDF 或 .pptx 后再上传",
    ".numbers": "Numbers 文档无法解析，请导出为 .xlsx 或 CSV 后再上传",
    ".rtf": "RTF 无法解析，请另存为 .docx 或 PDF 后再上传",
    ".epub": "EPUB 暂未接入，请先转成 PDF",
    ".gif": "GIF 暂不支持，请转成 PNG 或 JPG 后再上传",
    ".zip": "请解压后单独上传每个文档",
    ".rar": "请解压后单独上传每个文档",
    ".7z": "请解压后单独上传每个文档",
}


def is_audio(filename: str) -> bool:
    """是不是要走 ASR 转写的音频文件。只看扩展名，和 rejection_reason 同一套口径。"""
    return Path(filename).suffix.lower() in AUDIO_EXTENSIONS


def is_video(filename: str) -> bool:
    """是不是要走「语音转写 + 可选抽帧」的视频文件。"""
    return Path(filename).suffix.lower() in VIDEO_EXTENSIONS


def is_plain_text(filename: str) -> bool:
    """是不是直接当正文读走、不经 docling 的纯文本文件。"""
    return Path(filename).suffix.lower() in PLAIN_TEXT_EXTENSIONS


def is_image(filename: str) -> bool:
    """整个文件是不是一张图（正文全靠 OCR 认出来）。"""
    return Path(filename).suffix.lower() in IMAGE_EXTENSIONS


def supported_extensions_hint() -> str:
    """给用户看的「支持哪些格式」文案，按格式名去重。"""
    seen: list[str] = []
    for label in SUPPORTED_EXTENSIONS.values():
        if label not in seen:
            seen.append(label)
    return "、".join(seen)


def rejection_reason(filename: str) -> Optional[str]:
    """检查文件名能否被接收；返回拒绝理由，None 表示可以。

    只看扩展名。真正的格式校验在 worker 里完成（文档交给 docling，音视频交给
    FunASR / FFmpeg，纯文本直接读）——扩展名骗人的情况（比如把 .zip 改名成 .pdf）
    会在解析阶段失败并写进任务的 error_message。
    """
    suffix = Path(filename).suffix.lower()

    if not suffix:
        return f"无法识别文件类型（缺少扩展名）: {filename}"

    if suffix in SUPPORTED_EXTENSIONS:
        return None

    hint = UNSUPPORTED_HINTS.get(suffix)
    if hint:
        return f"{hint}（{filename}）"

    return f"不支持的文件格式 {suffix}，当前支持：{supported_extensions_hint()}（{filename}）"
