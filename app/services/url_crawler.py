
    def _save_attachment(self, url: str, content: bytes, depth: int) -> Optional[str]:
        suffix = _attachment_suffix(url) or ".bin"
        task_id = uuid.uuid4().hex
        output_dir = Path(settings.PARSED_DIR) / f"url_{self.source.id}" / task_id
        output_dir.mkdir(parents=True, exist_ok=True)
        source_path = output_dir / f"attachment{suffix}"
        source_path.write_bytes(content)
        task = import_task_service.create_task(
            self.db,
            kb_id=self.parent_task.kb_id,
            batch_id=self.parent_task.batch_id,
            task_id=task_id,
            filename=Path(urlsplit(url).path).name or f"attachment{suffix}",
            file_size=len(content),
            source_path=source_path,
            output_dir=output_dir,
            config=self.source.config,
            url_source_id=self.source.id,
        )
        self.result.attachment_count += 1
        self.db.flush()
        return task.task_id

    def _sync_headers(self, page: UrlPage) -> dict[str, str]:
        if not self.config.get("etagCheck"):
            return {}
        headers: dict[str, str] = {}
        if page.etag:
            headers["If-None-Match"] = page.etag
        if page.last_modified:
            headers["If-Modified-Since"] = page.last_modified
        return headers

    def crawl(self) -> CrawlResult:
        max_depth = max(0, int(self.config.get("crawlDepth", 2) or 0))
        max_pages = max(1, int(self.config.get("maxPages", 500) or 500))
        include_attachments = bool(self.config.get("includeAttachments"))
        queue: deque[tuple[str, int]] = deque([(self.root_url, 0)])
        timeout = float(self.config.get("timeout", DEFAULT_TIMEOUT) or DEFAULT_TIMEOUT)
        limits = httpx.Limits(max_connections=4, max_keepalive_connections=2)
        with httpx.Client(timeout=timeout, limits=limits, headers={"User-Agent": "enjiu-mind-url-import/1.0"}) as client:
            while queue and self.result.page_count < max_pages:
                url, depth = queue.popleft()
                try:
                    canonical = validate_url(url, allow_private_hosts=self.allow_private_hosts)
                except ValueError as exc:
                    self.result.failed_count += 1
                    log.warning("跳过无效 URL：%s，原因：%s", url, exc)
                    continue
                if canonical in self.seen:
                    self.result.skipped_count += 1
                    continue
                self.seen.add(canonical)
                if urlsplit(canonical).hostname != self.root_host or not _path_allowed(canonical, self.config):
                    self.result.skipped_count += 1
                    continue
                page = self._page_record(canonical, depth)
                try:
                    final_url, response, content = self._request(client, canonical, headers=self._sync_headers(page))
                    final_url = normalize_url(final_url)
                    if response.status_code == 304:
                        page.status = "unchanged"
                        self.result.skipped_count += 1
                        continue
                    if response.status_code >= 400:
                        raise ValueError(f"HTTP {response.status_code}")
                    content_type = response.headers.get("content-type", "").lower()
                    if "text/html" not in content_type and not canonical.endswith(("/", ".html", ".htm")):
                        if include_attachments and _attachment_allowed(canonical, self.config):
                            self._save_attachment(canonical, content, depth)
                        else:
                            self.result.skipped_count += 1
                        continue
                    parser = _PageParser()
                    parser.feed(content.decode(response.encoding or "utf-8", errors="replace"))
                    markdown = parser.markdown
                    digest = hashlib.sha256(content).hexdigest()
                    if self.config.get("etagCheck") and page.content_hash == digest:
                        page.status = "unchanged"
                        page.etag = response.headers.get("etag") or page.etag
                        page.last_modified = response.headers.get("last-modified") or page.last_modified
                        self.result.skipped_count += 1
                        continue
                    if not markdown:
                        raise ValueError("网页未提取到正文")
                    if self.config.get("archivedSnapshot"):
                        snapshot_dir = Path(settings.PARSED_DIR) / f"url_{self.source.id}" / "snapshots"
                        snapshot_dir.mkdir(parents=True, exist_ok=True)
                        (snapshot_dir / f"{digest}.html").write_bytes(content)
                    task_id = self._save_page_task(final_url, depth, parser.title, markdown)
                    self.result.task_ids.append(task_id)
                    page = self._page_record(final_url, depth)
                    page.content_hash = digest
                    page.etag = response.headers.get("etag")
                    page.last_modified = response.headers.get("last-modified")
                    page.status = "queued"
                    self.result.page_count += 1
                    if depth < max_depth:
                        for href in parser.links:
                            child = urljoin(final_url, href)
                            try:
                                child = normalize_url(child)
                            except ValueError:
                                continue
                            if urlsplit(child).hostname == self.root_host and _path_allowed(child, self.config):
                                queue.append((child, depth + 1))
                    self._report(min(99, 10 + self.result.page_count * 80 // max_pages), f"已抓取 {self.result.page_count} 个页面")
                except Exception as exc:  # noqa: BLE001 - each page failure is isolated
                    page.status = "failed"
                    page.last_error = str(exc)[:2000]
                    self.result.failed_count += 1
                    log.warning("抓取 URL 失败：%s", canonical, exc_info=True)
                self.db.commit()
        return self.result


def next_sync_at(frequency: str, now: Optional[datetime] = None) -> Optional[datetime]:
    if frequency == "manual":
        return None
    current = now or datetime.now()
    days = {"daily": 1, "weekly": 7, "monthly": 30}.get(frequency)
    return current + timedelta(days=days) if days else None


def run_source(db: Session, source: UrlSource, parent_task: KnowledgeImportTask, *, allow_private_hosts: bool = False, progress: Optional[Callable[[int, str], None]] = None) -> CrawlResult:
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
