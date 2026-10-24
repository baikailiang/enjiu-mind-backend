"""SkillHub（skillhub.cn）市场接入。

### 为什么单独一个模块

skills.sh 只给 `owner/repo`，安装靠 `git clone` GitHub —— 境外、要代理、要依赖 git 二进制。
SkillHub 反过来：它**直接分发标准 Agent Skills zip 包**（COS 上），境内直连、不碰 git。
两条链路的入参、失败模式完全不同，所以 provider 分开写，只在 `create_or_replace_pack`
这个「落库唯一入口」汇合。

### 实测可用的接口（2026-10，全部匿名、无需 Key）

- 搜索/列表 `GET /api/skills?page&pageSize&keyword&sortBy&order`
  → `{code, data: {skills: [...], total}}`
- 详情     `GET /api/v1/skills/{slug}?namespace={handle}`
  → 含 `pricing`（付费）、`securityReports`（腾讯科恩 / 云鼎）、`skill.labels`
- 整包     `GET /api/v1/download?namespace=&slug=` → 302 到 COS zip（**根目录平铺**）
- 兜底     `GET /api/v1/skills/{slug}/files` + `/{slug}/file?namespace=&path=`

### 两个必须处理的上游缺陷

1. **企业技能整包 302 缺 `orgs/{orgId}` 段**（实测 `multi-search-engine` → 404）。
   所以下载是「zip 优先 + 逐文件兜底」，不能只信 302。
2. **不少技能用中文 name**（如 `name: 喜鹊标书解读`），不符合 Agent Skills 的
   `name` 规则（小写字母/数字/连字符），直接导入会被体检拦下。这类包改用它的
   ASCII `slug` 作包名并改写 SKILL.md 的 `name`，中文名保留到 `display_name`。
"""
from __future__ import annotations

import re
from typing import Any, Optional

import httpx

from app.core.config import settings
from app.services.skill_pack_service import (
    SKILL_MD_NAME,
    SkillPackError,
    parse_skill_md,
    unpack_zip_bytes,
)

#: Agent Skills 规范的 name 规则：小写字母 / 数字 / 单个连字符。
_NAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
#: SKILL.md 的 frontmatter 切分（宽容 CRLF）。
_FM_RE = re.compile(r"^---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n(.*))?$", re.S)
_FM_NAME_RE = re.compile(r"^(name[ \t]*:[ \t]*).*$", re.M)

#: 视为「免费」的 pricing_type；其余非空值都按付费处理（实测取值为 paid / alipay）。
_FREE_PRICING = {"", "free", "none", "trial"}

#: 元数据键统一加 `skillhub.` 前缀，避免和 SKILL.md 里 author 自定义的 metadata 撞名。
META_AUTH_KEY = "skillhub.requires_authorization"


def _base() -> str:
    base = (settings.SKILLHUB_BASE_URL or "").strip().rstrip("/")
    if not base:
        raise SkillPackError("未配置 SkillHub 市场地址", code="SKILL_MARKET_DISABLED")
    return base


def _client(**kwargs: Any) -> httpx.Client:
    return httpx.Client(
        base_url=_base(),
        timeout=settings.SKILLHUB_TIMEOUT_SECONDS,
        follow_redirects=True,
        headers={"Accept": "application/json", "User-Agent": "enjiu-mind/skillhub"},
        **kwargs,
    )


# ── 搜索 ────────────────────────────────────────────────────────────────────


def _pricing_type(item: dict[str, Any]) -> str:
    """从列表项 / 详情里取定价类型（`labels.pricing_type` 是列表页唯一稳定来源）。"""
    labels = item.get("labels")
    if isinstance(labels, dict):
        value = labels.get("pricing_type")
        if value:
            return str(value).strip().lower()
    return ""


def is_paid(item: dict[str, Any]) -> bool:
    """是否需要授权（付费 / 按次计费 / 服务化）。

    列表项只有 `labels.pricing_type`，详情页还有 `pricing.billingType`；
    两处都看，任一命中就算付费 —— 宁可多标一次「需授权」，也不要漏标。
    """
    if _pricing_type(item) not in _FREE_PRICING:
        return True
    if bool(item.get("isServiceized")):
        return True
    pricing = item.get("pricing")
    if isinstance(pricing, dict):
        billing = str(pricing.get("billingType") or "").strip().lower()
        if billing not in _FREE_PRICING:
            return True
        if pricing.get("pricePerCall") not in (None, "", 0, "0"):
            return True
    return False


def _to_item(row: dict[str, Any]) -> dict[str, Any]:
    namespace = row.get("namespace")
    handle = ""
    if isinstance(namespace, dict):
        handle = str(namespace.get("handle") or "").strip()
    elif isinstance(namespace, str):
        handle = namespace.strip()
    slug = str(row.get("slug") or "").strip()
    return {
        "name": str(row.get("name") or slug),
        "slug": slug,
        "namespace": handle,
        # 上游同时给 description 与 description_zh，中文站优先用中文
        "description": str(row.get("description_zh") or row.get("description") or "").strip(),
        "version": str(row.get("version") or ""),
        "downloads": int(row.get("downloads") or 0),
        "category": str(row.get("category") or ""),
        "verified": bool(row.get("verified")),
        "requires_authorization": is_paid(row),
        "pricing_type": _pricing_type(row),
        "install_url": f"https://skillhub.cn/skills/{handle}/{slug}" if handle and slug else "",
    }


def search(query: str, *, page: int = 1, page_size: int = 20) -> tuple[list[dict[str, Any]], int]:
    """搜技能。`query` 为空时按下载量取热门（前端「探索」用）。"""
    params: dict[str, Any] = {
        "page": max(1, page),
        "pageSize": max(1, min(page_size, 50)),
        "sortBy": "score" if query else "downloads",
        "order": "desc",
    }
    if query:
        params["keyword"] = query
    try:
        with _client() as client:
            resp = client.get("/api/skills", params=params)
            resp.raise_for_status()
            payload = resp.json()
    except Exception as exc:  # noqa: BLE001 - 第三方不可达不该把 500 抛给用户
        raise SkillPackError(f"SkillHub 暂时不可用：{exc}", code="SKILL_MARKET_UNAVAILABLE") from exc

    data = payload.get("data") if isinstance(payload, dict) else None
    rows = (data or {}).get("skills") or []
    total = int((data or {}).get("total") or 0)
    items = [_to_item(row) for row in rows if isinstance(row, dict)]
    return items, max(total, len(items))


def fetch_detail(namespace: str, slug: str) -> dict[str, Any]:
    """取详情（付费信息 / 安全报告 / 版本）。**尽力而为**：失败返回 {}，不阻断安装。"""
    try:
        with _client() as client:
            resp = client.get(f"/api/v1/skills/{slug}", params={"namespace": namespace})
            if resp.status_code != 200:
                return {}
            payload = resp.json()
    except Exception:  # noqa: BLE001
        return {}
    return payload if isinstance(payload, dict) else {}


# ── 下载 ────────────────────────────────────────────────────────────────────


def _download_zip(namespace: str, slug: str) -> bytes:
    """整包 zip（走 302 到 COS）。流式读，边读边卡上限。"""
    limit = settings.SKILL_PACK_MAX_BYTES
    chunks: list[bytes] = []
    size = 0
    with _client() as client:
        with client.stream("GET", "/api/v1/download", params={"namespace": namespace, "slug": slug}) as resp:
            resp.raise_for_status()
            for chunk in resp.iter_bytes():
                size += len(chunk)
                if size > limit:
                    raise SkillPackError(
                        f"技能包超过上限 {limit // 1048576}MB", code="SKILL_PACK_TOO_LARGE"
                    )
                chunks.append(chunk)
    data = b"".join(chunks)
    if not data:
        raise SkillPackError("SkillHub 返回了空包", code="SKILL_PACK_EMPTY")
    if not data.startswith(b"PK"):
        raise SkillPackError("SkillHub 返回的不是 zip 包", code="SKILL_PACK_BAD_ZIP")
    return data


def _download_by_files(namespace: str, slug: str) -> dict[str, bytes]:
    """兜底通道：先列文件清单，再逐个下。企业技能的 302 少了 orgs 段时用这条路。"""
    with _client() as client:
        resp = client.get(f"/api/v1/skills/{slug}/files", params={"namespace": namespace})
        resp.raise_for_status()
        payload = resp.json()
        rows = payload.get("files") if isinstance(payload, dict) else None
        if not rows:
            raise SkillPackError("SkillHub 文件清单为空", code="SKILL_PACK_EMPTY")

        files: dict[str, bytes] = {}
        total = 0
        limit = settings.SKILL_PACK_MAX_BYTES
        for row in rows:
            path = str((row or {}).get("path") or "").strip().lstrip("/")
            if not path or ".." in path.split("/"):
                continue  # 防越界
            one = client.get(
                f"/api/v1/skills/{slug}/file", params={"namespace": namespace, "path": path}
            )
            one.raise_for_status()
            total += len(one.content)
            if total > limit:
                raise SkillPackError(f"技能包超过上限 {limit // 1048576}MB", code="SKILL_PACK_TOO_LARGE")
            files[path] = one.content
    if not files:
        raise SkillPackError("SkillHub 逐个下载后仍为空", code="SKILL_PACK_EMPTY")
    return files


def _brief_error(exc: Exception) -> str:
    """把 httpx 的长报错压成一句人话（原始文本里会带 MDN 链接，不该甩给用户）。"""
    if isinstance(exc, SkillPackError):
        return str(exc)
    if isinstance(exc, httpx.HTTPStatusError):
        return f"HTTP {exc.response.status_code}"
    if isinstance(exc, httpx.TimeoutException):
        return "请求超时"
    return str(exc)[:120]


def download_pack(namespace: str, slug: str) -> dict[str, bytes]:
    """下载整包为 `{相对路径: 内容}`。zip 优先，失败自动退到逐文件。"""
    problems: list[str] = []
    try:
        return unpack_zip_bytes(_download_zip(namespace, slug))
    except Exception as exc:  # noqa: BLE001
        problems.append(f"整包 {_brief_error(exc)}")

    try:
        return _download_by_files(namespace, slug)
    except Exception as exc:  # noqa: BLE001
        problems.append(f"逐文件 {_brief_error(exc)}")

    raise SkillPackError(
        "从 SkillHub 下载技能包失败（" + "，".join(problems) + "）；"
        "该技能可能已下架，或仅对企业成员开放",
        code="SKILL_MARKET_UNAVAILABLE",
    )


# ── 导入前归一化 ────────────────────────────────────────────────────────────


def _rewrite_frontmatter_name(text: str, target: str) -> str:
    """只改 frontmatter 里第一行 `name:`，其余（description / license / 正文）原样保留。"""
    normalized = text.lstrip("\ufeff").replace("\r\n", "\n")
    match = _FM_RE.match(normalized)
    if not match:
        return text
    head, body = match.group(1), match.group(2) or ""
    if _FM_NAME_RE.search(head):
        head = _FM_NAME_RE.sub(lambda m: m.group(1) + target, head, count=1)
    else:
        head = f"name: {target}\n{head}"
    return f"---\n{head}\n---\n{body}"


def normalize_import_name(files: dict[str, bytes], *, fallback: str) -> tuple[dict[str, bytes], Optional[str]]:
    """把不合规的 `name` 换成 ASCII slug，返回 `(files, 被替换掉的原始 name)`。

    只在 `name` 不合规时才动文件；合规包原样返回，不做任何改写。
    """
    raw = files.get(SKILL_MD_NAME)
    if raw is None:
        return files, None
    text = raw.decode("utf-8", errors="replace")
    try:
        manifest = parse_skill_md(text)
    except SkillPackError:
        return files, None  # 交给后面的统一体检报错，这里不抢答

    name = (manifest.name or "").strip()
    if _NAME_RE.match(name) and len(name) <= 64:
        return files, None

    target = (fallback or "").strip().lower()
    if not _NAME_RE.match(target) or len(target) > 64:
        return files, None  # slug 也不合规，没法救

    patched = dict(files)
    patched[SKILL_MD_NAME] = _rewrite_frontmatter_name(text, target).encode("utf-8")
    return patched, name or None


def build_metadata(
    detail: dict[str, Any],
    *,
    namespace: str,
    slug: str,
    renamed_from: Optional[str] = None,
) -> dict[str, str]:
    """拼出要写进 `skill_packs.metadata_json` 的平台来源信息。

    不新增数据库字段：`metadata_json` 本来就是「frontmatter metadata 原样 JSON」，
    这里把 SkillHub 的来源与授权信息以 `skillhub.` 前缀并入，读侧按前缀解释。
    """
    skill = detail.get("skill") if isinstance(detail.get("skill"), dict) else {}
    stats = skill.get("stats") if isinstance(skill.get("stats"), dict) else {}
    paid = is_paid(detail) or is_paid(skill)

    meta: dict[str, str] = {
        "skillhub.namespace": namespace,
        "skillhub.slug": slug,
        "skillhub.url": f"https://skillhub.cn/skills/{namespace}/{slug}",
        META_AUTH_KEY: "true" if paid else "false",
    }
    version = (detail.get("latestVersion") or {}).get("version") if isinstance(detail.get("latestVersion"), dict) else ""
    if version:
        meta["skillhub.version"] = str(version)
    downloads = stats.get("downloads") or skill.get("downloads")
    if downloads is not None:
        meta["skillhub.downloads"] = str(downloads)
    pricing = detail.get("pricing") if isinstance(detail.get("pricing"), dict) else {}
    pricing_type = _pricing_type(skill) or str(pricing.get("billingType") or "").strip().lower()
    if pricing_type:
        meta["skillhub.pricing_type"] = pricing_type
    if paid:
        price = pricing.get("pricePerCall")
        currency = pricing.get("currency") or ""
        if price not in (None, ""):
            meta["skillhub.pricing_note"] = f"按次计费 {price} {currency}".strip()
        else:
            meta["skillhub.pricing_note"] = "付费技能，需在 SkillHub 购买或授权后使用"
    if skill.get("verified"):
        meta["skillhub.verified"] = "true"
    if renamed_from:
        meta["skillhub.original_name"] = renamed_from
    return {k: str(v) for k, v in meta.items()}


def display_name_from(detail: dict[str, Any]) -> Optional[str]:
    skill = detail.get("skill") if isinstance(detail.get("skill"), dict) else {}
    name = str(skill.get("displayName") or "").strip()
    return name[:100] or None
