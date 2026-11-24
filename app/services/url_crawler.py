"""Safe, dependency-light crawling for knowledge-base URL imports."""
from __future__ import annotations

import fnmatch
import hashlib
import html
import ipaddress
import json
import logging
import socket
import time
import uuid
from collections import deque
from datetime import datetime, timedelta
from html.parser import HTMLParser
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import parse_qsl, unquote, urlencode, urljoin, urlsplit, urlunsplit

import httpx
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.import_task import KnowledgeImportTask
from app.models.url_source import UrlPage, UrlSource
from app.services import document_formats, import_task_service, parsed_store
from app.services import url_config_options as _url_config

log = logging.getLogger(__name__)

MAX_REDIRECTS = 5
DEFAULT_TIMEOUT = 30.0
# 配置声明与校验都在 url_config_options 里，这里只做转出，保持既有调用点不变。
SUPPORTED_ATTACHMENT_FORMATS = _url_config.SUPPORTED_ATTACHMENT_FORMATS
URL_CONFIG_OPTIONS = _url_config.URL_CONFIG_OPTIONS
url_config_options = _url_config.url_config_options
validate_url_config = _url_config.validate_url_config


def normalize_url(value: str) -> str:
    """Return a stable HTTP URL suitable for crawl de-duplication."""
    raw = value.strip()
    parts = urlsplit(raw)
    scheme = parts.scheme.lower()
    if scheme not in {"http", "https"} or not parts.netloc:
        raise ValueError("URL 仅支持 http 或 https")
    host = (parts.hostname or "").lower().rstrip(".")
    if not host:
        raise ValueError("URL 缺少主机名")
    try:
        port = parts.port
    except ValueError as exc:
        raise ValueError("URL 端口无效") from exc
    default_port = (scheme == "http" and port == 80) or (scheme == "https" and port == 443)
    netloc = host if not port or default_port else f"{host}:{port}"
    path = parts.path or "/"
    while "//" in path:
        path = path.replace("//", "/")
    if path != "/" and path.endswith("/"):
        path = path.rstrip("/")
    query = urlencode(sorted(parse_qsl(parts.query, keep_blank_values=True)))
    normalized = urlunsplit((scheme, netloc, path, query, ""))
    if len(normalized) > 2048:
        raise ValueError("URL 长度不能超过 2048 个字符")
    return normalized


def _host_is_public(host: str) -> bool:
    lowered = host.lower().rstrip(".")
    if lowered in {"localhost", "localhost.localdomain", "ip6-localhost"}:
        return False
    try:
        addresses = {info[4][0] for info in socket.getaddrinfo(lowered, None)}
    except socket.gaierror as exc:
        raise ValueError(f"无法解析 URL 主机：{host}") from exc
    for address in addresses:
        ip = ipaddress.ip_address(address)
        if (
            ip.is_loopback
            or ip.is_private
            or ip.is_link_local
            or ip.is_reserved
            or ip.is_multicast
            or ip.is_unspecified
        ):
            return False
    return True


def validate_url(value: str, *, allow_private_hosts: bool = False) -> str:
    normalized = normalize_url(value)
    host = urlsplit(normalized).hostname or ""
    if not allow_private_hosts and not _host_is_public(host):
        raise ValueError("为防止 SSRF，不允许访问本机、内网或链路本地地址")
    return normalized


def _patterns(value: object) -> list[str]:
    return [item.strip() for item in str(value or "").replace(",", "\n").splitlines() if item.strip()]


def _path_allowed(url: str, config: dict) -> bool:
    path = urlsplit(url).path or "/"
    includes = _patterns(config.get("includePaths"))
    excludes = _patterns(config.get("excludePaths"))
    if excludes and any(fnmatch.fnmatch(path, pattern) for pattern in excludes):
        return False
    return not includes or any(fnmatch.fnmatch(path, pattern) for pattern in includes)


def _attachment_suffix(url: str) -> str:
    return Path(urlsplit(url).path.lower()).suffix


def snapshot_key(source_id: int, content_hash: str) -> str:
    """某来源快照的对象存储 key。写入（crawl）与下载（API）共用同一份规则。

    快照按内容哈希命名：同一份字节只有一份对象，页面行上存着对应的 hash。
    """
    return parsed_store.snapshot_key(source_id, content_hash)


def snapshot_file(source_id: int, content_hash: str) -> Optional[Path]:
    """快照的**本地可读**路径（对象存储按需取回）；不存在返回 None。"""
    return parsed_store.localize(snapshot_key(source_id, content_hash))


def snapshot_exists(source_id: int, content_hash: Optional[str]) -> bool:
    if not content_hash:
        return False
    return parsed_store.exists(snapshot_key(source_id, content_hash))


def _attachment_allowed(url: str, config: dict) -> bool:
    suffix = _attachment_suffix(url)
    selected = config.get("attachmentFormats") or []
    if selected:
        allowed = set().union(*(SUPPORTED_ATTACHMENT_FORMATS.get(str(item), set()) for item in selected))
        return suffix in allowed
    return suffix in document_formats.SUPPORTED_EXTENSIONS and not document_formats.is_audio(suffix) and not document_formats.is_video(suffix)


def _size_allowed(size: int, config: dict) -> bool:
    minimum = max(0, float(config.get("fileSizeMin", 0) or 0)) * 1024 * 1024
    maximum = max(0, float(config.get("fileSizeMax", 100) or 100)) * 1024 * 1024
    return size >= minimum and (maximum <= 0 or size <= maximum)


class _PageParser(HTMLParser):
    """Extract links and readable text without an extra HTML dependency."""

    _SKIP = {"script", "style", "noscript", "svg", "template", "nav", "footer", "header", "aside"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.title_parts: list[str] = []
        self.text_parts: list[str] = []
        self.links: list[str] = []
        self._skip = 0
        self._in_title = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        tag = tag.lower()
        if tag in self._SKIP:
            self._skip += 1
        if tag == "title":
            self._in_title = True
        for key, value in attrs:
            if key.lower() in {"href", "src"} and value:
                self.links.append(html.unescape(value.strip()))

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag == "title":
            self._in_title = False
        if tag in self._SKIP and self._skip:
            self._skip -= 1

    def handle_data(self, data: str) -> None:
        text = " ".join(data.split())
        if not text:
            return
        if self._in_title:
            self.title_parts.append(text)
        if not self._skip:
            self.text_parts.append(text)

    @property
    def title(self) -> str:
        return " ".join(self.title_parts).strip()[:512]

    @property
    def markdown(self) -> str:
        lines: list[str] = []
        previous = ""
        for text in self.text_parts:
            if text != previous:
                lines.append(text)
            previous = text
        return "\n\n".join(lines).strip()


class CrawlResult:
    def __init__(self) -> None:
        self.pages_imported = 0
        self.pages_skipped = 0
        self.pages_failed = 0
        self.attachments_imported = 0
        self.attachments_skipped = 0
        self.task_ids: list[str] = []
        self.total_bytes = 0
        # 达到页面/总字节上限时的说明，写入父任务阶段信息，避免“悄悄少抓”
        self.notes: list[str] = []

    @property
    def page_count(self) -> int:
        return self.pages_imported

    @property
    def skipped_count(self) -> int:
        return self.pages_skipped + self.attachments_skipped

    @property
    def failed_count(self) -> int:
        return self.pages_failed

    @property
    def attachment_count(self) -> int:
        return self.attachments_imported


class UrlCrawler:
    def __init__(
        self,
        db: Session,
        source: UrlSource,
        parent_task: KnowledgeImportTask,
        *,
        allow_private_hosts: bool = False,
        progress: Optional[Callable[[int, str], None]] = None,
    ) -> None:
        self.db = db
        self.source = source
        self.parent_task = parent_task
        self.config = self._config()
        self.root_url = validate_url(source.root_url, allow_private_hosts=allow_private_hosts)
        self.root_host = urlsplit(self.root_url).hostname
        self.allow_private_hosts = allow_private_hosts
        self.progress = progress
        self.result = CrawlResult()
        self.seen: set[str] = set()
        self.last_request = 0.0

    def _config(self) -> dict:
        try:
            value = json.loads(self.source.config or "{}")
        except (TypeError, ValueError):
            return {}
        try:
            return validate_url_config(value)
        except ValueError as exc:
            log.warning("URL 来源配置无效，使用空配置：source_id=%s error=%s", self.source.id, exc)
            return {}

    def _report(self, progress: int, message: str) -> None:
        if self.progress:
            self.progress(max(0, min(progress, 99)), message)

    def _wait(self) -> None:
        interval = max(0, int(self.config.get("requestInterval", 500) or 0)) / 1000
        static_wait = max(0.0, float(self.config.get("waitDuration", 0) or 0))
        minimum_delay = max(interval, static_wait)
        remaining = minimum_delay - (time.monotonic() - self.last_request)
        if remaining > 0:
            time.sleep(remaining)
        self.last_request = time.monotonic()

    def _request(self, client: httpx.Client, url: str, *, headers: Optional[dict] = None) -> tuple[str, httpx.Response, bytes]:
        current = validate_url(url, allow_private_hosts=self.allow_private_hosts)
        for _ in range(MAX_REDIRECTS + 1):
            self._wait()
            with client.stream("GET", current, headers=headers or {}, follow_redirects=False) as response:
                if response.status_code in {301, 302, 303, 307, 308}:
                    location = response.headers.get("location")
                    if not location:
                        break
                    current = validate_url(
                        urljoin(current, location),
                        allow_private_hosts=self.allow_private_hosts,
                    )
                    if urlsplit(current).hostname != self.root_host:
                        raise ValueError("重定向目标不在允许的同一主机范围内")
                    continue
                limit = (
                    settings.URL_MAX_HTML_BYTES
                    if "text/html" in response.headers.get("content-type", "").lower()
                    else settings.URL_MAX_ATTACHMENT_BYTES
                )
                chunks: list[bytes] = []
                size = 0
                for chunk in response.iter_bytes():
                    size += len(chunk)
                    if size > limit:
                        raise ValueError(f"响应超过大小限制（{limit // (1024 * 1024)} MB）")
                    chunks.append(chunk)
                return current, response, b"".join(chunks)
        raise ValueError("网页重定向次数过多或缺少 Location")

    @staticmethod
    def _url_hash(url: str) -> str:
        return hashlib.sha256(url.encode("utf-8")).hexdigest()

    def _page_record(self, url: str, depth: int) -> UrlPage:
        url_hash = self._url_hash(url)
        page = self.db.scalar(
            select(UrlPage).where(
                UrlPage.source_id == self.source.id,
                UrlPage.canonical_url_hash == url_hash,
            )
        )
        if page is not None:
            if page.canonical_url != url:
                page.canonical_url = url
            if depth < page.depth:
                page.depth = depth
            page.last_seen_batch_id = self.parent_task.batch_id
            if page.original_url is None:
                page.original_url = url
            return page
        page = UrlPage(
            source_id=self.source.id,
            canonical_url=url,
            canonical_url_hash=url_hash,
            depth=depth,
            status="pending",
            original_url=url,
            last_seen_batch_id=self.parent_task.batch_id,
        )
        self.db.add(page)
        try:
            self.db.flush()
        except IntegrityError:
            self.db.rollback()
            page = self.db.scalar(
                select(UrlPage).where(
                    UrlPage.source_id == self.source.id,
                    UrlPage.canonical_url_hash == self._url_hash(url),
                )
            )
            if page is None:
                raise
        return page

    def _save_page_task(self, url: str, depth: int, title: str, markdown: str) -> str:
        task_id = uuid.uuid4().hex
        # 页面正文（markdown）就是这条任务的「原始文件」，直接写入对象存储；
        # 解析产物之后也落在同一 prefix 下（见 import_task_service._persist_parsed_artifacts）
        prefix = parsed_store.url_task_prefix(self.source.id, task_id)
        source_key = f"{prefix}/page.txt"
        parsed_store.write_text(source_key, markdown)
        name = title or unquote(urlsplit(url).path.strip("/") or "index")
        import_task_service.create_task(
            self.db,
            kb_id=self.parent_task.kb_id,
            batch_id=self.parent_task.batch_id,
            task_id=task_id,
            filename=f"{name[:180]}.txt",
            file_size=len(markdown.encode("utf-8")),
            source_path=source_key,
            output_dir=prefix,
            config=self.source.config,
            url_source_id=self.source.id,
            source_url=url,
            canonical_url=url,
            parent_task_id=self.parent_task.task_id,
            task_type="url_page",
            tenant_id=getattr(self.parent_task, "tenant_id", None),
            owner_id=getattr(self.parent_task, "owner_id", None),
            scope_type=getattr(self.parent_task, "scope_type", None),
            scope_id=getattr(self.parent_task, "scope_id", None),
            visibility=getattr(self.parent_task, "visibility", None),
        )
        return task_id

    def _save_attachment(self, url: str, content: bytes) -> str:
        suffix = _attachment_suffix(url)
        task_id = uuid.uuid4().hex
        # 附件原始字节写入对象存储；解析产物之后落在同一 prefix 下
        prefix = parsed_store.url_task_prefix(self.source.id, task_id)
        source_key = f"{prefix}/attachment{suffix}"
        parsed_store.write_bytes(source_key, content)
        filename = Path(unquote(urlsplit(url).path)).name or f"attachment{suffix}"
        import_task_service.create_task(
            self.db,
            kb_id=self.parent_task.kb_id,
            batch_id=self.parent_task.batch_id,
            task_id=task_id,
            filename=filename[:255],
            file_size=len(content),
            source_path=source_key,
            output_dir=prefix,
            config=self.source.config,
            url_source_id=self.source.id,
            source_url=url,
            canonical_url=url,
            parent_task_id=self.parent_task.task_id,
            task_type="url_attachment",
            tenant_id=getattr(self.parent_task, "tenant_id", None),
            owner_id=getattr(self.parent_task, "owner_id", None),
            scope_type=getattr(self.parent_task, "scope_type", None),
            scope_id=getattr(self.parent_task, "scope_id", None),
            visibility=getattr(self.parent_task, "visibility", None),
        )
        return task_id

    def _sync_headers(self, page: UrlPage) -> dict[str, str]:
        if not self.config.get("etagCheck"):
            return {}
        headers: dict[str, str] = {}
        if page.etag:
            headers["If-None-Match"] = page.etag
        if page.last_modified:
            headers["If-Modified-Since"] = page.last_modified
        return headers

    def _content_is_available(self, page: UrlPage, digest: str) -> bool:
        """Return whether an identical body already has a usable import task.

        A page is written before its child Celery task runs.  Treating that
        provisional row as complete would permanently suppress retries after a
        worker or queue failure.
        """
        if page.content_hash != digest:
            return False
        if not page.task_id:
            return page.status == "unchanged"
        task = self.db.scalar(
            select(KnowledgeImportTask).where(
                KnowledgeImportTask.task_id == page.task_id
            )
        )
        return task is not None and task.status in {
            "pending",
            "processing",
            "success",
        }

    def _enqueue(self, queue: deque[tuple[str, int]], href: str, base_url: str, depth: int) -> None:
        if not href or href.strip().lower().startswith(("javascript:", "mailto:", "tel:", "data:")):
            return
        child = urljoin(base_url, href.split("#", 1)[0])
        try:
            child = normalize_url(child)
        except ValueError:
            return
        if urlsplit(child).hostname == self.root_host and _path_allowed(child, self.config):
            queue.append((child, depth))

    def crawl(self) -> CrawlResult:
        max_depth = max(0, int(self.config.get("crawlDepth", 2) or 0))
        configured_pages = max(1, int(self.config.get("maxPages", 500) or 500))
        hard_limit = int(settings.URL_MAX_PAGES_HARD_LIMIT or 0)
        max_pages = min(configured_pages, hard_limit) if hard_limit > 0 else configured_pages
        if configured_pages > max_pages:
            self.result.notes.append(
                f"单次同步最多处理 {max_pages} 个页面（服务端硬上限），已按上限执行"
            )
        total_byte_limit = max(0, int(settings.URL_MAX_TOTAL_BYTES or 0))
        include_attachments = bool(self.config.get("includeAttachments"))
        queue: deque[tuple[str, int]] = deque([(self.root_url, 0)])
        existing_pages = self.db.scalars(
            select(UrlPage).where(UrlPage.source_id == self.source.id)
        ).all()
        for existing in existing_pages:
            if existing.canonical_url != self.root_url and existing.depth <= max_depth:
                if urlsplit(existing.canonical_url).hostname == self.root_host and _path_allowed(existing.canonical_url, self.config):
                    queue.append((existing.canonical_url, existing.depth))
        timeout = max(1.0, float(self.config.get("timeout", settings.URL_CRAWL_TIMEOUT) or settings.URL_CRAWL_TIMEOUT))
        limits = httpx.Limits(max_connections=4, max_keepalive_connections=2)
        with httpx.Client(
            timeout=timeout,
            limits=limits,
            headers={"User-Agent": "enjiu-mind-url-import/1.0"},
            trust_env=False,
        ) as client:
            while queue and len(self.seen) < max_pages:
                url, depth = queue.popleft()
                try:
                    canonical = validate_url(url, allow_private_hosts=self.allow_private_hosts)
                except ValueError as exc:
                    self.result.pages_failed += 1
                    log.warning("跳过无效 URL：%s，原因：%s", url, exc)
                    continue
                if canonical in self.seen:
                    self.result.pages_skipped += 1
                    continue
                self.seen.add(canonical)
                if urlsplit(canonical).hostname != self.root_host or not _path_allowed(canonical, self.config):
                    self.result.pages_skipped += 1
                    continue
                page = self._page_record(canonical, depth)
                try:
                    final_url, response, content = self._request(client, canonical, headers=self._sync_headers(page))
                    self.result.total_bytes += len(content)
                    if total_byte_limit and self.result.total_bytes > total_byte_limit:
                        page.status = "skipped"
                        page.last_error = "本次同步总下载量超过服务端上限"
                        self.result.pages_skipped += 1
                        self.result.notes.append(
                            f"本次同步下载量已达到 {total_byte_limit // (1024 * 1024)}MB 上限，剩余页面未抓取"
                        )
                        self.db.commit()
                        break
                    final_url = normalize_url(final_url)
                    final_page = page if final_url == canonical else self._page_record(final_url, depth)
                    if final_url != canonical:
                        if final_url in self.seen:
                            page.status = "redirected"
                            self.result.pages_skipped += 1
                            self.db.commit()
                            continue
                        self.seen.add(final_url)
                    if final_url != canonical and not _path_allowed(final_url, self.config):
                        page.status = "skipped"
                        self.result.pages_skipped += 1
                        self.db.commit()
                        continue
                    if response.status_code == 304:
                        task = (
                            self.db.scalar(
                                select(KnowledgeImportTask).where(
                                    KnowledgeImportTask.task_id == final_page.task_id
                                )
                            )
                            if final_page.task_id
                            else None
                        )
                        if task is not None and task.status in {"pending", "processing", "success"}:
                            final_page.status = "unchanged"
                            self.result.pages_skipped += 1
                        else:
                            # The child may have failed after validators were stored.
                            # Clear them so the next sync performs a full retry.
                            final_page.status = "pending"
                            final_page.etag = None
                            final_page.last_modified = None
                            final_page.last_error = "上次页面导入任务未完成，等待重新抓取"
                        self.db.commit()
                        continue
                    if response.status_code >= 400:
                        raise ValueError(f"HTTP {response.status_code}")
                    content_type = response.headers.get("content-type", "").lower()
                    is_html = "text/html" in content_type or final_url.endswith(("/", ".html", ".htm", ".xhtml"))
                    if not is_html:
                        digest = hashlib.sha256(content).hexdigest()
                        if self._content_is_available(final_page, digest):
                            final_page.status = "unchanged"
                            final_page.etag = response.headers.get("etag") or final_page.etag
                            final_page.last_modified = response.headers.get("last-modified") or final_page.last_modified
                            self.result.attachments_skipped += 1
                            self.db.commit()
                            continue
                        if not include_attachments or not _attachment_allowed(final_url, self.config) or not _size_allowed(len(content), self.config):
                            page.status = "skipped"
                            self.result.attachments_skipped += 1
                            self.db.commit()
                            continue
                        task_id = self._save_attachment(final_url, content)
                        old_task_id = final_page.task_id
                        final_page.previous_task_id = old_task_id if old_task_id != task_id else None
                        final_page.task_id = task_id
                        final_page.content_hash = digest
                        final_page.etag = response.headers.get("etag")
                        final_page.last_modified = response.headers.get("last-modified")
                        final_page.status = "queued"
                        self.result.attachments_imported += 1
                        self.result.task_ids.append(task_id)
                        self.db.commit()
                        continue
                    parser = _PageParser()
                    parser.feed(content.decode(response.encoding or "utf-8", errors="replace"))
                    markdown = parser.markdown
                    digest = hashlib.sha256(content).hexdigest()
                    if self._content_is_available(final_page, digest):
                        final_page.status = "unchanged"
                        final_page.etag = response.headers.get("etag") or final_page.etag
                        final_page.last_modified = response.headers.get("last-modified") or final_page.last_modified
                        self.result.pages_skipped += 1
                        self.db.commit()
                        continue
                    if not markdown:
                        raise ValueError("网页未提取到正文")
                    if self.config.get("archivedSnapshot"):
                        parsed_store.write_bytes(
                            snapshot_key(self.source.id, digest),
                            content,
                            content_type="text/html; charset=utf-8",
                        )
                    task_id = self._save_page_task(final_url, depth, parser.title, markdown)
                    self.result.task_ids.append(task_id)
                    final_page = self._page_record(final_url, depth)
                    old_task_id = final_page.task_id
                    final_page.previous_task_id = old_task_id if old_task_id != task_id else None
                    final_page.task_id = task_id
                    final_page.title = parser.title or None
                    final_page.content_hash = digest
                    final_page.etag = response.headers.get("etag")
                    final_page.last_modified = response.headers.get("last-modified")
                    final_page.status = "queued"
                    self.result.pages_imported += 1
                    if depth < max_depth:
                        for href in parser.links:
                            self._enqueue(queue, href, final_url, depth + 1)
                    self._report(min(99, 10 + self.result.pages_imported * 80 // max_pages), f"已抓取 {self.result.pages_imported} 个页面")
                except Exception as exc:  # noqa: BLE001 - each URL is isolated
                    page.status = "failed"
                    page.last_error = str(exc)[:2000]
                    self.result.pages_failed += 1
                    log.warning("抓取 URL 失败：%s", canonical, exc_info=True)
                self.db.commit()
        return self.result


def next_sync_at(frequency: str, now: Optional[datetime] = None) -> Optional[datetime]:
    current = now or datetime.now()
    days = {"daily": 1, "weekly": 7, "monthly": 30}.get(frequency)
    return current + timedelta(days=days) if days else None


def run_source(
    db: Session,
    source: UrlSource,
    parent_task: KnowledgeImportTask,
    *,
    allow_private_hosts: bool = False,
    progress: Optional[Callable[[int, str], None]] = None,
) -> CrawlResult:
    source.last_error = None
    try:
        result = UrlCrawler(db, source, parent_task, allow_private_hosts=allow_private_hosts, progress=progress).crawl()
        source.last_sync_at = datetime.now()
        source.next_sync_at = next_sync_at(source.sync_frequency, source.last_sync_at)
        db.commit()
        return result
    except Exception as exc:  # noqa: BLE001 - source state must reflect failure
        source.last_error = str(exc)[:2000]
        db.commit()
        raise
