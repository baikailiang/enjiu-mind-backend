"""技能市场服务：SKILL.md 技能包的目录、发布、下载与安装遥测。

与既有业务技能包（app/services/skill_pack_service.py）完全隔离：独立表、
独立存储前缀（skill-market/）、独立 API。包本体为 ZIP，根目录必须含
SKILL.md，可选 resources/ 等子目录；服务端只做结构与路径校验，不执行包内
任何脚本。

存储 key 约定：
    skill-market/tenants/{tenant_id 或 public}/{slug}/{semver}.zip
"""

from __future__ import annotations

import hashlib
import io
import json
import posixpath
import re
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, BinaryIO, Optional

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.services.school_market_access import pool_dedupe, require_direct_publish, require_if_managed, visible
from app.models.skill_market import (
    INSTALL_STATUS_INSTALLED,
    INSTALL_STATUS_UNINSTALLED,
    ITEM_STATUS_PUBLISHED,
    VERSION_STATUS_PUBLISHED,
    VISIBILITY_PUBLIC,
    VISIBILITY_TENANT,
    VISIBILITY_VALUES,
    SkillMarketInstall,
    SkillMarketItem,
    SkillMarketVersion,
)
from app.services.permission_service import PermissionContext
from app.services.skill_action_package import ACTION_FILE, validate_skill_actions
from app.services.storage import get_storage

#: 技能包上传上限（压缩后）
MAX_PACKAGE = 24 * 1024 * 1024
#: 解压后单文件上限
MAX_FILE = 10 * 1024 * 1024
#: 技能包文件数上限
MAX_FILES = 200
#: SKILL.md 自身大小上限（与桌面端保持一致）
MAX_SKILL_MD = 1024 * 1024
#: 单个工具名 / 标签长度上限
MAX_TOOL_CHARS = 64
MAX_TOOLS = 50
MAX_TAGS = 10

SLUG_RE = re.compile(r"^[a-z][a-z0-9-]{2,48}$")
SEMVER_RE = re.compile(r"^\d{1,4}\.\d{1,4}\.\d{1,4}$")
_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_FRONTMATTER_RE = re.compile(r"^---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n(.*))?$", re.S)


class SkillMarketError(ValueError):
    """技能市场统一异常；`status` 由端点映射成 HTTP 状态码。"""

    def __init__(self, code: str, message: str, status: int = 400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _fail(code: str, message: str, status: int = 400) -> None:
    raise SkillMarketError(code, message, status)


# ── 输出组装 ────────────────────────────────────────────────────────────────


def _tags(item: SkillMarketItem) -> list[str]:
    try:
        value = json.loads(item.tags_json or "[]")
        return [str(tag) for tag in value] if isinstance(value, list) else []
    except Exception:  # noqa: BLE001
        return []


def _allowed_tools(version: SkillMarketVersion) -> list[str]:
    try:
        value = json.loads(version.allowed_tools_json or "[]")
        return [str(tool) for tool in value] if isinstance(value, list) else []
    except Exception:  # noqa: BLE001
        return []


def _version_key(value: str) -> tuple[int, int, int]:
    numbers: list[int] = []
    for part in (value or "").split(".")[:3]:
        try:
            numbers.append(int(part))
        except ValueError:
            numbers.append(0)
    while len(numbers) < 3:
        numbers.append(0)
    return numbers[0], numbers[1], numbers[2]


def _item_out(item: SkillMarketItem) -> dict[str, Any]:
    return {
        "id": item.id,
        "slug": item.slug,
        "name": item.name,
        "description": item.description,
        "category": item.category,
        "tags": _tags(item),
        "visibility": item.visibility,
        "status": item.status,
        "latest_version": item.latest_version,
        "install_count": item.install_count,
        "publisher_name": item.publisher_name,
        "source": "pool" if getattr(item, "origin_kind", "local") == "pool" else "local",
        "source_school_code": getattr(item, "source_school_code", ""),
        "source_school_name": getattr(item, "source_school_name", ""),
        "created_at": item.created_at,
        "updated_at": item.updated_at,
    }


def _version_out(version: SkillMarketVersion) -> dict[str, Any]:
    return {
        "id": version.id,
        "semver": version.semver,
        "status": version.status,
        "sha256": version.sha256,
        "fingerprint": version.fingerprint,
        "size": version.size,
        "file_count": version.file_count,
        "prompt_chars": version.prompt_chars,
        "allowed_tools": _allowed_tools(version),
        "changelog": version.changelog,
        "published_at": version.published_at,
    }


# ── 可见性 / 查询 ───────────────────────────────────────────────────────────


def _visible_items(ctx: PermissionContext):
    """与 expert_market 一致：本租户 + 平台公共（NULL）。

    平台超管同样只在本租户 + 公共范围内读，跨租户查询属于运维能力，不开放。
    """
    return or_(
        SkillMarketItem.tenant_id == ctx.tenant_id,
        SkillMarketItem.tenant_id.is_(None),
    )


def _get_item(
    db: Session,
    ctx: PermissionContext,
    slug: str,
    *,
    include_disabled: bool = False,
) -> SkillMarketItem:
    require_if_managed(db, ctx, "skill", slug)
    stmt = select(SkillMarketItem).where(
        SkillMarketItem.slug == slug,
        _visible_items(ctx),
    )
    if not include_disabled:
        stmt = stmt.where(SkillMarketItem.status == ITEM_STATUS_PUBLISHED)
    rows = list(db.scalars(stmt))
    if not rows:
        _fail("SKILL_MARKET_NOT_FOUND", "技能不存在或已下架", 404)
    # 同 slug 同时存在租户版与公共版时，优先租户版
    rows.sort(
        key=lambda row: (row.tenant_id is not None, row.updated_at or datetime.min),
        reverse=True,
    )
    return rows[0]


def _latest_version(db: Session, item: SkillMarketItem) -> Optional[SkillMarketVersion]:
    if item.latest_version:
        version = db.scalars(
            select(SkillMarketVersion).where(
                SkillMarketVersion.item_id == item.id,
                SkillMarketVersion.semver == item.latest_version,
                SkillMarketVersion.status == VERSION_STATUS_PUBLISHED,
            )
        ).first()
        if version is not None:
            return version
    return db.scalars(
        select(SkillMarketVersion)
        .where(
            SkillMarketVersion.item_id == item.id,
            SkillMarketVersion.status == VERSION_STATUS_PUBLISHED,
        )
        .order_by(SkillMarketVersion.id.desc())
        .limit(1)
    ).first()


def list_items(
    db: Session,
    ctx: PermissionContext,
    *,
    q: str = "",
    category: str = "",
    sort: str = "updated",
    page: int = 1,
    page_size: int = 20,
) -> dict[str, Any]:
    base = select(SkillMarketItem).where(
        SkillMarketItem.status == ITEM_STATUS_PUBLISHED,
        _visible_items(ctx),
        pool_dedupe(SkillMarketItem),
        visible(ctx, "skill", SkillMarketItem.slug),
    )
    category_rows = db.scalars(
        select(SkillMarketItem.category).where(
            SkillMarketItem.status == ITEM_STATUS_PUBLISHED,
            _visible_items(ctx),
            pool_dedupe(SkillMarketItem),
            visible(ctx, "skill", SkillMarketItem.slug),
        )
    ).all()
    categories = sorted({
        str(value).strip() for value in category_rows
        if value and str(value).strip()
    })
    stmt = base
    keyword = q.strip()
    if keyword:
        like = f"%{keyword}%"
        stmt = stmt.where(
            or_(
                SkillMarketItem.name.like(like),
                SkillMarketItem.description.like(like),
                SkillMarketItem.category.like(like),
                SkillMarketItem.slug.like(like),
            )
        )
    if category.strip():
        stmt = stmt.where(SkillMarketItem.category == category.strip())
    if sort == "installs":
        stmt = stmt.order_by(SkillMarketItem.install_count.desc(), SkillMarketItem.id.desc())
    elif sort == "name":
        stmt = stmt.order_by(SkillMarketItem.name.asc(), SkillMarketItem.id.asc())
    else:
        stmt = stmt.order_by(SkillMarketItem.updated_at.desc(), SkillMarketItem.id.desc())
    total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    items = list(db.scalars(stmt.offset((page - 1) * page_size).limit(page_size)))
    return {
        "items": [_item_out(item) for item in items],
        "total": int(total),
        "page": page,
        "page_size": page_size,
        "categories": categories,
    }


def get_item_detail(db: Session, ctx: PermissionContext, slug: str) -> dict[str, Any]:
    item = _get_item(db, ctx, slug)
    versions = list(
        db.scalars(
            select(SkillMarketVersion).where(
                SkillMarketVersion.item_id == item.id,
                SkillMarketVersion.status == VERSION_STATUS_PUBLISHED,
            )
        )
    )
    versions.sort(key=lambda version: (_version_key(version.semver), version.id), reverse=True)
    payload = _item_out(item)
    if not payload["latest_version"] and versions:
        payload["latest_version"] = versions[0].semver
    payload["versions"] = [_version_out(version) for version in versions]
    return payload


# ── ZIP 解析与校验 ──────────────────────────────────────────────────────────


@dataclass(frozen=True)
class SkillPackage:
    slug: str
    semver: str
    name: str
    description: str
    category: str
    tags: list[str] = field(default_factory=list)
    allowed_tools: list[str] = field(default_factory=list)
    skill_md: str = ""
    prompt_chars: int = 0
    files: dict[str, bytes] = field(default_factory=dict)
    sha256: str = ""
    fingerprint: str = ""
    size: int = 0
    file_count: int = 0


def _frontmatter(text: str) -> tuple[dict[str, str], str]:
    """解析 SKILL.md 的 YAML frontmatter（宽容实现，与桌面端解析口径一致）。

    只取 `key: value` 扁平字段；同时容忍 `allowed-tools:` 这类块列表写法
    （后续以 "- " 开头的行并入上一个 key）。
    """
    content = (text or "").lstrip("\ufeff").replace("\r\n", "\n")
    match = _FRONTMATTER_RE.match(content)
    if not match:
        return {}, content.strip()
    fields: dict[str, str] = {}
    current = ""
    for raw in match.group(1).split("\n"):
        line = raw.rstrip()
        item = re.match(r"^([A-Za-z0-9_-]+):[ \t]*(.*)$", line)
        if item:
            current = item.group(1).lower()
            value = item.group(2).strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
                value = value[1:-1]
            fields[current] = value
            continue
        stripped = line.strip()
        if current and stripped.startswith("- "):
            fields[current] = (fields.get(current, "") + " " + stripped[2:].strip()).strip()
    return fields, (match.group(2) or "").strip()


def _split_list(value: str, *, limit: int, item_limit: int) -> list[str]:
    text = (value or "").strip()
    if text.startswith("[") and text.endswith("]"):
        text = text[1:-1]
    out: list[str] = []
    for part in re.split(r"[\s,]+", text):
        token = part.strip()
        if not token or token in out:
            continue
        out.append(token[:item_limit])
        if len(out) >= limit:
            break
    return out


def _parse_package(
    data: bytes,
    *,
    slug_override: str = "",
    version_override: str = "",
    allow_wrapped: bool = False,
) -> SkillPackage:
    if not data:
        _fail("SKILL_PACKAGE_EMPTY", "技能包为空")
    if len(data) > MAX_PACKAGE:
        _fail(
            "SKILL_PACKAGE_TOO_LARGE",
            f"技能包不能超过 {MAX_PACKAGE // 1024 // 1024} MiB",
            413,
        )

    files: dict[str, bytes] = {}
    total = 0
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            entries = [info for info in archive.infolist() if not info.is_dir()]
            if len(entries) > MAX_FILES:
                _fail("SKILL_PACKAGE_TOO_MANY_FILES", f"技能包文件数不能超过 {MAX_FILES}")
            for info in entries:
                name = info.filename.replace("\\", "/")
                while name.startswith("./"):
                    name = name[2:]
                parts = name.split("/")
                if (
                    not name
                    or name.endswith("/")
                    or posixpath.isabs(name)
                    or name.startswith("/")
                    or _DRIVE_RE.match(name)
                    or "\x00" in name
                    or any(part in ("", ".", "..") for part in parts)
                ):
                    _fail("SKILL_PACKAGE_BAD_PATH", f"技能包含非法路径：{info.filename[:120]}")
                # 符号链接（Unix mode 0o120xxx）一律拒绝
                if (int(info.external_attr or 0) >> 16) & 0o170000 == 0o120000:
                    _fail("SKILL_PACKAGE_BAD_PATH", f"技能包不允许符号链接：{name}")
                if info.flag_bits & 0x1:
                    _fail("SKILL_PACKAGE_BAD_ARCHIVE", f"技能包不允许加密文件：{name}")
                if name in files:
                    _fail("SKILL_PACKAGE_BAD_PATH", f"技能包包含重复文件：{name}")
                declared = int(info.file_size or 0)
                if declared > MAX_FILE:
                    _fail(
                        "SKILL_PACKAGE_FILE_TOO_LARGE",
                        f"单个文件不能超过 {MAX_FILE // 1024 // 1024} MiB：{name}",
                    )
                with archive.open(info) as handle:
                    content = handle.read(MAX_FILE + 1)
                if len(content) > MAX_FILE:
                    _fail(
                        "SKILL_PACKAGE_FILE_TOO_LARGE",
                        f"单个文件不能超过 {MAX_FILE // 1024 // 1024} MiB：{name}",
                    )
                if len(content) != declared:
                    _fail("SKILL_PACKAGE_BAD_PATH", f"文件大小不一致：{name}")
                total += len(content)
                if total > MAX_PACKAGE:
                    _fail("SKILL_PACKAGE_TOO_LARGE", "技能包解压后超过 24 MiB")
                files[name] = content
    except SkillMarketError:
        raise
    except (zipfile.BadZipFile, zipfile.LargeZipFile, NotImplementedError,
            OSError, EOFError, RuntimeError, ValueError) as exc:
        _fail("SKILL_PACKAGE_BAD_ARCHIVE", f"技能包不是有效的 ZIP：{str(exc)[:120]}")

    if allow_wrapped and "SKILL.md" not in files:
        candidates = [name for name in files if posixpath.basename(name).lower() == "skill.md"]
        if len(candidates) == 1:
            skill_path = candidates[0]
            prefix = skill_path.rpartition("/")[0]
            prefix = prefix + "/" if prefix else ""
            files = {name[len(prefix):]: content for name, content in files.items() if name.startswith(prefix)}
            files["SKILL.md"] = files.pop(skill_path[len(prefix):])
    if ACTION_FILE in files:
        try:
            validate_skill_actions(files[ACTION_FILE])
        except (ValueError, RecursionError) as exc:
            _fail("SKILL_PACKAGE_BAD_ACTIONS", f"技能动作清单无效：{str(exc)[:120]}")

    raw_skill = files.get("SKILL.md")
    if raw_skill is None:
        _fail("SKILL_PACKAGE_MISSING_SKILL", "技能包根目录必须包含 SKILL.md")
    if len(raw_skill) > MAX_SKILL_MD:
        _fail("SKILL_PACKAGE_SKILL_TOO_LARGE", "SKILL.md 不能超过 1 MiB")
    try:
        skill_md = raw_skill.decode("utf-8-sig")
    except UnicodeDecodeError:
        _fail("SKILL_PACKAGE_BAD_FILE", "SKILL.md 必须是 UTF-8 文本")

    fields, body = _frontmatter(skill_md)
    slug = (slug_override or fields.get("slug") or fields.get("name") or "").strip()
    if not slug:
        _fail("SKILL_PACKAGE_BAD_MANIFEST", "缺少技能标识 slug（可在 SKILL.md 写 slug，或在发布时填写）")
    if not SLUG_RE.fullmatch(slug) or slug.endswith("-"):
        _fail(
            "SKILL_PACKAGE_BAD_MANIFEST",
            "技能标识 slug 只能是小写字母/数字/连字符，3–49 位且不能以连字符结尾",
        )

    semver = (version_override or fields.get("version") or "1.0.0").strip()
    if not SEMVER_RE.fullmatch(semver):
        _fail("SKILL_PACKAGE_BAD_MANIFEST", "版本必须是 x.y.z 形式的语义版本")

    display_name = (
        fields.get("display_name") or fields.get("title") or fields.get("name") or slug
    ).strip()[:120]
    description = (fields.get("description") or display_name).strip()[:5000]
    category = (fields.get("category") or "").strip()[:40]
    tags = _split_list(fields.get("tags", ""), limit=MAX_TAGS, item_limit=24)
    tools = _split_list(
        fields.get("allowed-tools") or fields.get("allowedtools") or "",
        limit=MAX_TOOLS,
        item_limit=MAX_TOOL_CHARS,
    )

    digest = hashlib.sha256()
    for name in sorted(files):
        digest.update(name.encode("utf-8"))
        digest.update(b"\0")
        digest.update(hashlib.sha256(files[name]).digest())

    return SkillPackage(
        slug=slug,
        semver=semver,
        name=display_name or slug,
        description=description,
        category=category,
        tags=tags,
        allowed_tools=tools,
        skill_md=skill_md,
        prompt_chars=len(body),
        files=files,
        sha256=hashlib.sha256(data).hexdigest(),
        fingerprint=digest.hexdigest(),
        size=len(data),
        file_count=len(files),
    )


# ── 发布 / 下载 ─────────────────────────────────────────────────────────────


def _storage_key(tenant_id: Optional[int], slug: str, semver: str) -> str:
    scope = "public" if tenant_id is None else str(tenant_id)
    return f"skill-market/tenants/{scope}/{slug}/{semver}.zip"


def publish(
    db: Session,
    ctx: PermissionContext,
    data: bytes,
    *,
    changelog: str = "",
    visibility: str = VISIBILITY_TENANT,
    category: str = "",
    publisher_name: str = "",
    slug: str = "",
    version: str = "",
    managed: bool = False,
) -> dict[str, Any]:
    package = _parse_package(data, slug_override=slug, version_override=version)

    require_direct_publish(package.slug, managed)

    if visibility not in VISIBILITY_VALUES:
        _fail("SKILL_MARKET_BAD_VISIBILITY", "visibility 只能是 tenant / public")
    if visibility == VISIBILITY_PUBLIC:
        _fail("SKILL_MARKET_FORBIDDEN", "公共技能市场已下线，只支持本组织可见", 403)

    tenant_id = None if visibility == VISIBILITY_PUBLIC else ctx.tenant_id
    stmt = select(SkillMarketItem).where(SkillMarketItem.slug == package.slug)
    stmt = stmt.where(
        SkillMarketItem.tenant_id.is_(None)
        if tenant_id is None
        else SkillMarketItem.tenant_id == tenant_id
    )
    item = db.scalars(stmt).first()
    created = item is None
    if item is None:
        item = SkillMarketItem(
            tenant_id=tenant_id,
            slug=package.slug,
            name=package.name,
            description=package.description,
            category=(category or package.category).strip()[:40],
            tags_json=json.dumps(package.tags, ensure_ascii=False),
            visibility=visibility,
            status=ITEM_STATUS_PUBLISHED,
            latest_version="",
            install_count=0,
            publisher_name=publisher_name.strip()[:80],
            created_by=ctx.user_id,
        )
        db.add(item)
        db.flush()

    existing = db.scalars(
        select(SkillMarketVersion).where(
            SkillMarketVersion.item_id == item.id,
            SkillMarketVersion.semver == package.semver,
        )
    ).first()
    if existing is not None:
        if existing.fingerprint == package.fingerprint:
            return _publish_result(item, existing, created=created, repeated=True)
        _fail("SKILL_MARKET_VERSION_EXISTS", "同版本号已存在且内容不同，请提升版本号", 409)

    key = _storage_key(item.tenant_id, item.slug, package.semver)
    try:
        get_storage().save_bytes(key, data, content_type="application/zip")
    except Exception:  # noqa: BLE001
        _fail("SKILL_MARKET_STORAGE_UNAVAILABLE", "技能包写入存储失败，请稍后重试", 503)

    version = SkillMarketVersion(
        item_id=item.id,
        semver=package.semver,
        sha256=package.sha256,
        fingerprint=package.fingerprint,
        size=package.size,
        file_count=package.file_count,
        prompt_chars=package.prompt_chars,
        allowed_tools_json=json.dumps(package.allowed_tools, ensure_ascii=False),
        changelog=changelog.strip()[:2000],
        status=VERSION_STATUS_PUBLISHED,
        published_at=_now(),
    )
    db.add(version)
    db.flush()

    item.name = package.name
    item.description = package.description
    item.category = (category.strip() or package.category).strip()[:40]
    if package.tags:
        item.tags_json = json.dumps(package.tags, ensure_ascii=False)
    if publisher_name.strip():
        item.publisher_name = publisher_name.strip()[:80]
    item.status = ITEM_STATUS_PUBLISHED
    if not item.latest_version or _version_key(package.semver) >= _version_key(item.latest_version):
        item.latest_version = package.semver
    item.updated_at = _now()
    db.flush() if managed else db.commit()
    db.refresh(item)
    db.refresh(version)
    return _publish_result(item, version, created=created, repeated=False)


def _publish_result(
    item: SkillMarketItem,
    version: SkillMarketVersion,
    *,
    created: bool,
    repeated: bool,
) -> dict[str, Any]:
    return {
        "item": _item_out(item),
        "version": _version_out(version),
        "created": created,
        "repeated": repeated,
    }


def download(
    db: Session,
    ctx: PermissionContext,
    slug: str,
    version: str = "",
) -> tuple[SkillMarketVersion, BinaryIO]:
    item = _get_item(db, ctx, slug)
    stmt = select(SkillMarketVersion).where(
        SkillMarketVersion.item_id == item.id,
        SkillMarketVersion.status == VERSION_STATUS_PUBLISHED,
    )
    if version:
        stmt = stmt.where(SkillMarketVersion.semver == version)
    else:
        latest = _latest_version(db, item)
        if latest is None:
            _fail("SKILL_MARKET_VERSION_NOT_FOUND", "技能还没有可用版本", 404)
        stmt = stmt.where(SkillMarketVersion.id == latest.id)
    target = db.scalars(stmt).first()
    if target is None:
        _fail("SKILL_MARKET_VERSION_NOT_FOUND", "技能版本不存在", 404)
    key = _storage_key(item.tenant_id, item.slug, target.semver)
    try:
        handle = get_storage().open(key)
    except Exception:  # noqa: BLE001
        _fail("SKILL_MARKET_STORAGE_UNAVAILABLE", "技能包暂时无法下载，请稍后重试", 503)
    return target, handle


# ── 安装遥测 ────────────────────────────────────────────────────────────────


def record_install(
    db: Session,
    ctx: PermissionContext,
    slug: str,
    version: str,
    device_id: str,
    *,
    uninstall: bool = False,
) -> dict[str, Any]:
    item = _get_item(db, ctx, slug, include_disabled=True)
    device = (device_id or "").strip()[:64] or "unknown"
    row = db.scalars(
        select(SkillMarketInstall).where(
            SkillMarketInstall.tenant_id == ctx.tenant_id,
            SkillMarketInstall.user_id == ctx.user_id,
            SkillMarketInstall.device_id == device,
            SkillMarketInstall.item_id == item.id,
        )
    ).first()
    now = _now()
    if row is None:
        row = SkillMarketInstall(
            tenant_id=ctx.tenant_id,
            user_id=ctx.user_id,
            device_id=device,
            item_id=item.id,
            version=version[:32],
            status=INSTALL_STATUS_UNINSTALLED if uninstall else INSTALL_STATUS_INSTALLED,
            installed_at=now,
            last_seen_at=now,
        )
        db.add(row)
        if not uninstall:
            item.install_count += 1
    else:
        was_installed = row.status == INSTALL_STATUS_INSTALLED
        row.version = version[:32]
        row.status = INSTALL_STATUS_UNINSTALLED if uninstall else INSTALL_STATUS_INSTALLED
        row.last_seen_at = now
        if uninstall and was_installed:
            item.install_count = max(0, item.install_count - 1)
        elif not uninstall and not was_installed:
            item.install_count += 1
    db.commit()
    return {"slug": item.slug, "status": row.status, "version": row.version}


# ── 配置 ────────────────────────────────────────────────────────────────────


def get_config(db: Session, ctx: PermissionContext) -> dict[str, Any]:
    """客户端运行参数；P0 先静态返回，后续可接租户级策略。"""
    return {
        "catalog": {"max_description": 200, "max_total": 12000},
        "disabled": [],
        "approval_rules": {},
    }
