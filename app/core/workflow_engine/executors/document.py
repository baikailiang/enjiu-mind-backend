"""
文档提取器（Document Extractor）：URL 拉取 + 解析为纯文本。

支持格式分两类：
- 纯文本（`.txt` / `.md` / `.markdown` / `.csv` / `.json` / `.log`）直接解码，
  不依赖 docling；
- 富文档（`.pdf` / `.docx` / `.pptx` / `.xlsx`）经可插拔解析器转 Markdown，
  默认 docling（未安装时给出明确错误；可注入替换用于测试）。其中 pptx 每页
  标题导出为一级标题、表格导出为 Markdown 表格；xlsx 每个工作表的表格导出为
  Markdown 表格，公式单元格取工作簿内缓存值（文件从未被 Excel 保存过时为空）。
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
from app.services import model_env

log = logging.getLogger(__name__)

_MAX_BYTES = 50 * 1024 * 1024
_TEXT_EXTS = {".txt", ".md", ".markdown", ".csv", ".json", ".log"}
#: 交给 docling 的富文档格式。pptx / xlsx 与 pdf / docx 走同一条链路：
#: `DocumentConverter()` 不带参数时，docling 默认允许的输入格式里本来就包含
#: PPTX 与 XLSX（见 `allowed_formats`），不需要额外的转换器配置。
_RICH_EXTS = {".pdf", ".docx", ".pptx", ".xlsx"}
#: 报错文案里的格式清单。集中一处，避免门禁与提示再次出现不一致。
_SUPPORTED_HINT = (
    "纯文本 .txt/.md/.markdown/.csv/.json/.log；"
    "文档 .pdf/.docx/.pptx/.xlsx"
)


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


class DocumentExtractorExecutor(NodeExecutor):
    node_type = "document_extractor"

    async def execute(self, ctx: NodeExecutionContext) -> NodeExecutionResult:
        """url 既可以是单个文档，也可以是文档列表；列表按顺序拼接为一段文本。"""
        raw = ctx.resolve(ctx.get("url") or "")
        values = list(raw) if isinstance(raw, (list, tuple)) else [raw]
        values = [item for item in values if item not in (None, "")]
        if not values:
            raise ClassifiedError(
                ErrorCode.UNSUPPORTED_FILE_TYPE,
                "文档节点没有可读取的文件",
                suggestion="在开始节点上传文档，或在文档节点里填写 http(s) 直链。",
            )
        results = [await self._execute_single(ctx, item) for item in values]
        if len(results) == 1:
            return results[0]
        try:
            max_chars = int(ctx.get("max_chars") or 100000)
        except (TypeError, ValueError):
            max_chars = 100000
        texts = [str(result.outputs.get("text") or "") for result in results]
        combined = "\n\n".join(text for text in texts if text)
        file_types = {str(result.outputs.get("file_type") or "") for result in results}
        ctx.emit_log("info", f"合并解析 {len(results)} 个文档，共 {len(combined)} 字符")
        return NodeExecutionResult(
            outputs={
                "text": combined[:max_chars],
                "char_count": len(combined),
                "file_type": file_types.pop() if len(file_types) == 1 else "mixed",
                "document_count": len(results),
            },
            metadata={
                "documents": [result.metadata for result in results],
                "count": len(results),
                "truncated": len(combined) > max_chars,
            },
        )

    async def _execute_single(self, ctx: NodeExecutionContext, raw: Any) -> NodeExecutionResult:
        from app.core.workflow_engine.executors.http import (
            _guard_private_host,
            _guard_redirect_hop,
        )
        from app.services import workflow_input_service as assets

        try:
            asset_id = assets.describe_asset_ref(raw)
        except assets.InputAssetError as exc:
            raise ClassifiedError(
                ErrorCode.INPUT_ASSET_INVALID,
                str(exc),
                suggestion=exc.suggestion,
            ) from exc

        try:
            download_timeout = float(
                ctx.get("download_timeout") or ctx.get("timeout") or 30.0
            )
        except (TypeError, ValueError):
            download_timeout = 30.0
        download_timeout = max(1.0, min(download_timeout, 300.0))
        try:
            max_chars = int(ctx.get("max_chars") or 100000)
        except (TypeError, ValueError):
            max_chars = 100000

        asset_name = ""
        if asset_id is not None:
            # 用户上传的资产：不联网、不做 SSRF 校验；按 tenant + workflow 复核后
            # 直接从对象存储读。运行输入只带 asset://id，文件本身早在上传时校验过。
            url = assets.asset_ref(asset_id)
            try:
                file_bytes, info = await asyncio.to_thread(
                    assets.read_asset_bytes,
                    asset_id,
                    tenant_id=ctx.tenant_id,
                    workflow_id=ctx.workflow_id,
                    kind=assets.KIND_DOCUMENT,
                )
            except assets.InputAssetError as exc:
                raise ClassifiedError(
                    ErrorCode.INPUT_ASSET_INVALID,
                    str(exc),
                    suggestion=exc.suggestion,
                ) from exc
            except assets.InputAssetStorageError as exc:
                raise ClassifiedError(
                    ErrorCode.DOCUMENT_PARSE_ERROR,
                    str(exc),
                    suggestion="稍后重试；若持续失败，请联系管理员检查对象存储。",
                ) from exc
            asset_name = info.original_name
            ext = _ext_of(asset_name)
            ctx.emit_log("info", f"读取上传文档：{asset_name}（{len(file_bytes) // 1024}KB）")
            content_length = len(file_bytes)
            download_truncated = False
        else:
            url = str(raw or "").strip()
            if not url.startswith(("http://", "https://")):
                raise ClassifiedError(
                    ErrorCode.UNSUPPORTED_FILE_TYPE,
                    f"文档地址非法：{url[:100]}",
                    suggestion=(
                        "url 可以是 http(s) 直链，或开始节点的文档变量；"
                        f"支持 {_SUPPORTED_HINT}。"
                    ),
                )
            ext = _ext_of(url)
            if ext not in _TEXT_EXTS and ext not in _RICH_EXTS:
                raise ClassifiedError(
                    ErrorCode.UNSUPPORTED_FILE_TYPE,
                    f"不支持的文件类型：{ext or '(无扩展名)'}（支持 {_SUPPORTED_HINT}）",
                    detail={"url": url[:200]},
                )

            await _guard_private_host(url)
            # 同 http 节点：重定向的每一跳都要重新做 SSRF 校验（安全审计 F-004）
            client = httpx.AsyncClient(
                timeout=download_timeout,
                follow_redirects=True,
                event_hooks={"request": [_guard_redirect_hop]},
            )
            async with client:
                try:
                    resp = await client.get(url)
                except httpx.TimeoutException as exc:
                    raise ClassifiedError(
                        ErrorCode.FILE_DOWNLOAD_TIMEOUT,
                        f"文档下载超时（{download_timeout:g}s）：{url[:120]}",
                        suggestion="增大下载超时；或换用更快的文件直链。",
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

        if ext not in _TEXT_EXTS and ext not in _RICH_EXTS:
            # 上传白名单与提取器白名单的交集理论上已经保证到这里；留一道兜底，
            # 防止历史资产 / 手工改库把不支持的类型喂给 docling。
            raise ClassifiedError(
                ErrorCode.UNSUPPORTED_FILE_TYPE,
                f"不支持的文件类型：{ext or '(无扩展名)'}（支持 {_SUPPORTED_HINT}）",
                detail={"url": url[:200], "name": asset_name[:200]},
            )

        if ext in _TEXT_EXTS:
            text = _decode_text(file_bytes, ext)
        else:
            text = await asyncio.to_thread(_do_extract, file_bytes, ext)

        truncated = len(text) > max_chars
        ctx.emit_log("info", f"解析完成：{ext}，{len(text)} 字符" + ("（已截断）" if truncated else ""))
        inputs_meta = {"url": url, "download_timeout": download_timeout}
        if asset_id is not None:
            inputs_meta.update({"asset_id": asset_id, "name": asset_name})
        return NodeExecutionResult(
            outputs={"text": text[:max_chars], "char_count": len(text), "file_type": ext.lstrip(".")},
            metadata={
                "inputs": inputs_meta,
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
