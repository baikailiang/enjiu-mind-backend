"""
文档提取器（Document Extractor）：URL 拉取 + 解析为纯文本。

支持格式：.txt / .md / .csv / .json 原生解析；.pdf / .docx 经可插拔解析器
（默认 docling，未安装时给出明确错误；可注入替换用于测试）。
安全：复用 HTTP 节点的私网防护；下载超时与 50MB 大小上限。
"""
import asyncio
import json
import logging
import os
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import urlparse

import httpx

from app.core.workflow_engine.errors import ClassifiedError, ErrorCode
from app.core.workflow_engine.executors.base import (
    NodeExecutionContext,
    NodeExecutionResult,
    NodeExecutor,
)

log = logging.getLogger(__name__)

_MAX_BYTES = 50 * 1024 * 1024
_TEXT_EXTS = {".txt", ".md", ".markdown", ".csv", ".json", ".log"}


def _do_extract(file_bytes: bytes, ext: str) -> str:
    """PDF/DOCX 解析（可注入替换）。默认走 docling。"""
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


class DocumentExtractorExecutor(NodeExecutor):
    node_type = "document_extractor"

    async def execute(self, ctx: NodeExecutionContext) -> NodeExecutionResult:
        from app.core.workflow_engine.executors.http import (
            _guard_private_host,
            _guard_redirect_hop,
        )

        url = str(ctx.resolve(ctx.get("url") or "")).strip()
        if not url.startswith(("http://", "https://")):
            raise ClassifiedError(
                ErrorCode.UNSUPPORTED_FILE_TYPE,
                f"文档地址非法：{url[:100]}",
                suggestion="url 需为 http(s) 直链，且以可识别的扩展名结尾（.txt/.md/.csv/.json/.pdf/.docx）。",
            )
        try:
            timeout = float(ctx.get("timeout") or 30.0)
        except (TypeError, ValueError):
            timeout = 30.0
        timeout = max(1.0, min(timeout, 300.0))
        try:
            max_chars = int(ctx.get("max_chars") or 100000)
        except (TypeError, ValueError):
            max_chars = 100000

        ext = _ext_of(url)
        if ext not in _TEXT_EXTS and ext not in (".pdf", ".docx"):
            raise ClassifiedError(
                ErrorCode.UNSUPPORTED_FILE_TYPE,
                f"不支持的文件类型：{ext or '(无扩展名)'}（支持 .txt/.md/.csv/.json/.pdf/.docx）",
                detail={"url": url[:200]},
            )

        await _guard_private_host(url)
        # 同 http 节点：重定向的每一跳都要重新做 SSRF 校验（安全审计 F-004）
        client = httpx.AsyncClient(
            timeout=timeout,
            follow_redirects=True,
            event_hooks={"request": [_guard_redirect_hop]},
        )
        async with client:
            try:
                resp = await client.get(url)
            except httpx.TimeoutException as exc:
                raise ClassifiedError(
                    ErrorCode.FILE_DOWNLOAD_TIMEOUT,
                    f"文档下载超时（{timeout:g}s）：{url[:120]}",
                    suggestion="增大节点 timeout；或换用更快的文件直链。",
                    detail={"url": url[:200]},
                ) from exc
            except httpx.HTTPError as exc:
                raise ClassifiedError(
                    ErrorCode.DOCUMENT_PARSE_ERROR,
                    f"文档下载失败：{exc}",
                    detail={"url": url[:200]},
                ) from exc
        if resp.status_code >= 400:
            raise ClassifiedError(
                ErrorCode.DOCUMENT_PARSE_ERROR,
                f"文档下载返回 {resp.status_code}",
                detail={"url": url[:200], "status": resp.status_code},
            )
        content_length = len(resp.content)
        download_truncated = content_length > _MAX_BYTES
        if download_truncated:
            # 审计 B4：此前超 50MB 静默截断，用户拿到的是「看起来完整」的解析结果
            ctx.emit_log(
                "warn",
                f"文档体积超过上限 {_MAX_BYTES // (1024 * 1024)}MB（实际 {content_length} 字节），仅解析前 {_MAX_BYTES} 字节",
            )
        file_bytes = resp.content[:_MAX_BYTES]

        if ext in _TEXT_EXTS:
            text = _decode_text(file_bytes, ext)
        else:
            text = await asyncio.to_thread(_do_extract, file_bytes, ext)

        truncated = len(text) > max_chars
        ctx.emit_log("info", f"解析完成：{ext}，{len(text)} 字符" + ("（已截断）" if truncated else ""))
        return NodeExecutionResult(
            outputs={"text": text[:max_chars], "char_count": len(text), "file_type": ext.lstrip(".")},
            metadata={
                "inputs": {"url": url, "timeout": timeout},
                "bytes": len(file_bytes),
                "truncated": truncated,
                "download_truncated": download_truncated,
                "content_length": content_length,
            },
        )


def _ext_of(url: str) -> str:
    path = urlparse(url).path
    return PurePosixPath(path).suffix.lower()


def _decode_text(data: bytes, ext: str) -> str:
    text = data.decode("utf-8", errors="replace")
    if ext == ".json":
        try:
            return json.dumps(json.loads(text), ensure_ascii=False, indent=2)
        except json.JSONDecodeError:
            return text
    if ext == ".csv":
        # 简单规范化：保留原行结构，去除空行
        return "\n".join(line for line in text.splitlines() if line.strip())
    return text
