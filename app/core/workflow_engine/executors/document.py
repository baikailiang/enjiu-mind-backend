"""富文档解析（PDF/DOCX/PPTX/XLSX → Markdown）。

工作流文档节点已移除，这里只保留被协作仓库文件解析复用的 `_do_extract`。
解析走可插拔的 docling；未安装时给出明确错误。pptx 每页标题导出为一级标题、
表格导出为 Markdown 表格；xlsx 每个工作表的表格导出为 Markdown 表格，公式
单元格取工作簿内缓存值（文件从未被 Excel 保存过时为空）。
"""
import logging
import os

from app.core.workflow_engine.errors import ClassifiedError, ErrorCode
from app.services import model_env

log = logging.getLogger(__name__)

def _do_extract(file_bytes: bytes, ext: str) -> str:
    """富文档解析（PDF/DOCX/PPTX/XLSX，可注入替换）。默认走 docling。"""
    # 必须在 import docling 之前配置：huggingface_hub 在 import 时就把
    # HF_HOME/HF_ENDPOINT 读成模块级常量，晚一步仍会去默认缓存/官网找模型。
    model_env.configure()
    try:
        from docling.document_converter import DocumentConverter  # type: ignore
    except ImportError as exc:
        raise ClassifiedError(
            ErrorCode.DOCUMENT_PARSE_ERROR,
            f"解析 {ext} 文档需要 docling 组件（当前运行环境未安装）",
            suggestion="在服务环境安装 docling（pip install docling），或改用 TXT/MD/CSV/JSON 格式。",
        ) from exc
    import tempfile

    with tempfile.NamedTemporaryFile(suffix=ext, delete=False) as tmp:
        tmp.write(file_bytes)
        tmp_path = tmp.name
    try:
        converter = DocumentConverter()
        result = converter.convert(tmp_path)
        return result.document.export_to_markdown()
    finally:
        # delete=False 拿到的临时文件不会被自动回收：每解析一个 PDF/DOCX 都会在
        # 系统临时目录留下完整原文件，长期运行必然把磁盘占满（审计 #17）。
        # 无论解析成功还是抛错，都在这里删干净；删不掉只记日志，不能盖住真正的失败原因。
        try:
            os.unlink(tmp_path)
        except OSError as exc:
            log.warning("文档解析临时文件删除失败（%s）：%s", tmp_path, exc)
