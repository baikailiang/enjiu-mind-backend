"""通用连接器市场服务：MCP 连接器包的目录、发布、下载与安装遥测。

连接器市场使用独立的表、
独立存储前缀（`connector-market/`）、独立 API。连接器包本体是 ZIP，根目录
必须含 `plugin.json` + `mcp.json`；服务端**只做结构与路径校验、原样存储**，
不执行包内任何脚本。

存储 key 约定：
    connector-market/{tenant_id 或 public}/{slug}/{semver}.zip

OAuth broker 部分见 `app/services/connector_oauth_service.py`，两者共用本模块
的条目查询与 auth 摘要。
"""

from __future__ import annotations

import hashlib
import io
import ipaddress
import json
import posixpath
import re
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, BinaryIO, Optional
from urllib.parse import urlsplit

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.services.school_market_access import pool_dedupe, require_direct_publish, require_if_managed, visible
from app.models.connector_market import (
    INSTALL_STATUS_INSTALLED,
    INSTALL_STATUS_UNINSTALLED,
    ITEM_STATUS_PUBLISHED,
    VERSION_STATUS_PUBLISHED,
    VISIBILITY_PUBLIC,
    VISIBILITY_TENANT,
    VISIBILITY_VALUES,
    ConnectorMarketInstall,
    ConnectorMarketItem,
    ConnectorMarketVersion,
)
from app.services.permission_service import PermissionContext
from app.services.storage import get_storage

#: 连接器包上传上限（压缩后）
MAX_PACKAGE = 24 * 1024 * 1024
#: 解压后单文件上限
MAX_FILE = 10 * 1024 * 1024
#: 解压后总量上限
MAX_TOTAL = 24 * 1024 * 1024
#: 连接器包文件数上限
MAX_FILES = 200
#: 清单文件自身大小上限
MAX_MANIFEST = 1024 * 1024
#: MCP / OAuth URL 长度上限
MAX_URL = 2048
#: 标签数量 / 单个标签长度
MAX_TAGS = 10
MAX_TAG_CHARS = 24
#: OAuth scope 数量 / 单条长度
MAX_SCOPES = 30
MAX_SCOPE_CHARS = 120

SLUG_RE = re.compile(r"^[a-z][a-z0-9-]{2,48}$")
SEMVER_RE = re.compile(r"^\d{1,4}\.\d{1,4}\.\d{1,4}$")
_HEADER_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_DRIVE_RE = re.compile(r"^[A-Za-z]:")

AUTH_TYPE_OAUTH = "oauth"
AUTH_TYPE_API_KEY = "api-key"
AUTH_TYPE_NONE = "none"
AUTH_TYPES = (AUTH_TYPE_OAUTH, AUTH_TYPE_API_KEY, AUTH_TYPE_NONE)

_LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}


class ConnectorMarketError(ValueError):
    """连接器市场统一异常；`status` 由端点映射成 HTTP 状态码。"""

    def __init__(self, code: str, message: str, status: int = 400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _fail(code: str, message: str, status: int = 400) -> None:
    raise ConnectorMarketError(code, message, status)


def is_loopback(host: Optional[str]) -> bool:
    """本机回环判定：仅用于测试/本地调试放行 http。"""
    name = str(host or "").strip().lower()
    if not name:
        return False
    if name in _LOOPBACK_HOSTS:
        return True
    try:
        return ipaddress.ip_address(name).is_loopback
    except ValueError:
        return False


# ── 输出组装 ────────────────────────────────────────────────────────────────


def _tags(item: ConnectorMarketItem) -> list[str]:
    try:
        value = json.loads(item.tags_json or "[]")
        return [str(tag) for tag in value] if isinstance(value, list) else []
    except Exception:  # noqa: BLE001
        return []


def _auth_summary(version: ConnectorMarketVersion) -> dict[str, Any]:
    """把 auth_json 归一成固定字段；坏数据按 none 处理，绝不外抛。"""
    try:
        value = json.loads(version.auth_json or "{}")
    except Exception:  # noqa: BLE001
        value = {}
    if not isinstance(value, dict) or value.get("type") not in AUTH_TYPES:
        value = {"type": AUTH_TYPE_NONE}
    scopes = value.get("scopes")
    return {
        "type": value.get("type", AUTH_TYPE_NONE),
        "authorize_url": str(value.get("authorize_url") or ""),
        "token_url": str(value.get("token_url") or ""),
        "revoke_url": str(value.get("revoke_url") or ""),
        "client_id": str(value.get("client_id") or ""),
        "scopes": [str(scope) for scope in scopes] if isinstance(scopes, list) else [],
        "header": str(value.get("header") or ""),
        "value_template": str(value.get("value_template") or ""),
    }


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


def _item_out(item: ConnectorMarketItem) -> dict[str, Any]:
    return {
        "id": item.id,
        "slug": item.slug,
        "name": item.name,
        "display_name": item.display_name,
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


def _version_out(version: ConnectorMarketVersion) -> dict[str, Any]:
    return {
        "id": version.id,
        "semver": version.semver,
        "status": version.status,
        "sha256": version.sha256,
        "fingerprint": version.fingerprint,
        "size": version.size,
        "file_count": version.file_count,
        "mcp_url": version.mcp_url,
        "auth": _auth_summary(version),
        "changelog": version.changelog,
        "published_at": version.published_at,
    }


# ── 可见性 / 查询 ───────────────────────────────────────────────────────────


def _visible_items(ctx: PermissionContext):
    """本租户 + 平台公共（NULL）；跨租户查询属于运维能力，不开放。"""
    return or_(
        ConnectorMarketItem.tenant_id == ctx.tenant_id,
        ConnectorMarketItem.tenant_id.is_(None),
    )


def _get_item(
    db: Session,
    ctx: PermissionContext,
    slug: str,
    *,
    include_disabled: bool = False,
) -> ConnectorMarketItem:
    require_if_managed(db, ctx, "connector", slug)
    stmt = select(ConnectorMarketItem).where(
        ConnectorMarketItem.slug == slug,
        _visible_items(ctx),
    )
    if not include_disabled:
        stmt = stmt.where(ConnectorMarketItem.status == ITEM_STATUS_PUBLISHED)
    rows = list(db.scalars(stmt))
    if not rows:
        _fail("CONNECTOR_MARKET_NOT_FOUND", "连接器不存在或已下架", 404)
    # 同 slug 同时存在租户版与公共版时，优先租户版
    rows.sort(
        key=lambda row: (row.tenant_id is not None, row.updated_at or datetime.min),
        reverse=True,
    )
    return rows[0]


def _latest_version(db: Session, item: ConnectorMarketItem) -> Optional[ConnectorMarketVersion]:
    if item.latest_version:
        version = db.scalars(
            select(ConnectorMarketVersion).where(
                ConnectorMarketVersion.item_id == item.id,
                ConnectorMarketVersion.semver == item.latest_version,
                ConnectorMarketVersion.status == VERSION_STATUS_PUBLISHED,
            )
        ).first()
        if version is not None:
            return version
    return db.scalars(
        select(ConnectorMarketVersion)
        .where(
            ConnectorMarketVersion.item_id == item.id,
            ConnectorMarketVersion.status == VERSION_STATUS_PUBLISHED,
        )
        .order_by(ConnectorMarketVersion.id.desc())
        .limit(1)
    ).first()


def get_latest_auth(
    db: Session, ctx: PermissionContext, slug: str
) -> tuple[ConnectorMarketItem, ConnectorMarketVersion, dict[str, Any]]:
    """最新发布版本的 auth 配置（OAuth broker 的唯一读取入口）。"""
    item = _get_item(db, ctx, slug)
    version = _latest_version(db, item)
    if version is None:
        _fail("CONNECTOR_MARKET_VERSION_NOT_FOUND", "连接器还没有可用版本", 404)
    return item, version, _auth_summary(version)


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
    stmt = select(ConnectorMarketItem).where(
        ConnectorMarketItem.status == ITEM_STATUS_PUBLISHED,
        _visible_items(ctx),
        pool_dedupe(ConnectorMarketItem),
        visible(ctx, "connector", ConnectorMarketItem.slug),
    )
    keyword = q.strip()
    if keyword:
        like = f"%{keyword}%"
        stmt = stmt.where(
            or_(
                ConnectorMarketItem.name.like(like),
                ConnectorMarketItem.display_name.like(like),
                ConnectorMarketItem.description.like(like),
                ConnectorMarketItem.category.like(like),
                ConnectorMarketItem.slug.like(like),
            )
        )
    if category.strip():
        stmt = stmt.where(ConnectorMarketItem.category == category.strip())
    if sort == "installs":
        stmt = stmt.order_by(ConnectorMarketItem.install_count.desc(), ConnectorMarketItem.id.desc())
    elif sort == "name":
        stmt = stmt.order_by(ConnectorMarketItem.name.asc(), ConnectorMarketItem.id.asc())
    else:
        stmt = stmt.order_by(ConnectorMarketItem.updated_at.desc(), ConnectorMarketItem.id.desc())
    total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    items = list(db.scalars(stmt.offset((page - 1) * page_size).limit(page_size)))
    return {
        "items": [_item_out(item) for item in items],
        "total": int(total),
        "page": page,
        "page_size": page_size,
    }


def get_item_detail(db: Session, ctx: PermissionContext, slug: str) -> dict[str, Any]:
    item = _get_item(db, ctx, slug)
    versions = list(
        db.scalars(
            select(ConnectorMarketVersion).where(
                ConnectorMarketVersion.item_id == item.id,
                ConnectorMarketVersion.status == VERSION_STATUS_PUBLISHED,
            )
        )
    )
    versions.sort(key=lambda version: (_version_key(version.semver), version.id), reverse=True)
    payload = _item_out(item)
    if not payload["latest_version"] and versions:
        payload["latest_version"] = versions[0].semver
    payload["versions"] = [_version_out(version) for version in versions]
    return payload


# ── 包校验 ──────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class ConnectorPackage:
    slug: str
    semver: str
    name: str
    display_name: str
    description: str
    category: str
    tags: list[str] = field(default_factory=list)
    auth: dict[str, Any] = field(default_factory=dict)
    mcp_url: str = ""
    files: dict[str, bytes] = field(default_factory=dict)
    sha256: str = ""
    fingerprint: str = ""
    size: int = 0
    file_count: int = 0


def _read_zip(data: bytes) -> dict[str, bytes]:
    """安全解压：路径、符号链接、加密、大小、数量全部在这里收口。"""
    if not data:
        _fail("CONNECTOR_PACKAGE_EMPTY", "连接器包为空")
    if len(data) > MAX_PACKAGE:
        _fail(
            "CONNECTOR_PACKAGE_TOO_LARGE",
            f"连接器包不能超过 {MAX_PACKAGE // 1024 // 1024} MiB",
            413,
        )

    files: dict[str, bytes] = {}
    total = 0
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            entries = [info for info in archive.infolist() if not info.is_dir()]
            if len(entries) > MAX_FILES:
                _fail("CONNECTOR_PACKAGE_TOO_MANY_FILES", f"连接器包文件数不能超过 {MAX_FILES}")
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
                    _fail(
                        "CONNECTOR_PACKAGE_BAD_PATH",
                        f"连接器包含非法路径：{info.filename[:120]}",
                    )
                # 符号链接（Unix mode 0o120xxx）一律拒绝
                if (int(info.external_attr or 0) >> 16) & 0o170000 == 0o120000:
                    _fail("CONNECTOR_PACKAGE_BAD_PATH", f"连接器包不允许符号链接：{name}")
                if info.flag_bits & 0x1:
                    _fail("CONNECTOR_PACKAGE_BAD_ARCHIVE", f"连接器包不允许加密文件：{name}")
                if name in files:
                    _fail("CONNECTOR_PACKAGE_BAD_PATH", f"连接器包包含重复文件：{name}")
                declared = int(info.file_size or 0)
                if declared > MAX_FILE:
                    _fail(
                        "CONNECTOR_PACKAGE_FILE_TOO_LARGE",
                        f"单个文件不能超过 {MAX_FILE // 1024 // 1024} MiB：{name}",
                    )
                with archive.open(info) as handle:
                    content = handle.read(MAX_FILE + 1)
                if len(content) > MAX_FILE:
                    _fail(
                        "CONNECTOR_PACKAGE_FILE_TOO_LARGE",
                        f"单个文件不能超过 {MAX_FILE // 1024 // 1024} MiB：{name}",
                    )
                if len(content) != declared:
                    _fail("CONNECTOR_PACKAGE_BAD_PATH", f"文件大小不一致：{name}")
                total += len(content)
                if total > MAX_TOTAL:
                    _fail("CONNECTOR_PACKAGE_TOO_LARGE", "连接器包解压后超过 24 MiB")
                files[name] = content
    except ConnectorMarketError:
        raise
    except (
        zipfile.BadZipFile,
        zipfile.LargeZipFile,
        NotImplementedError,
        OSError,
        EOFError,
        RuntimeError,
        ValueError,
    ) as exc:
        _fail("CONNECTOR_PACKAGE_BAD_ARCHIVE", f"连接器包不是有效的 ZIP：{str(exc)[:120]}")

    return files


def _json_object(files: dict[str, bytes], name: str, title: str) -> dict[str, Any]:
    raw = files.get(name)
    if raw is None:
        _fail("CONNECTOR_PACKAGE_MISSING_MANIFEST", f"连接器包根目录必须包含 {name}")
    if len(raw) > MAX_MANIFEST:
        _fail("CONNECTOR_PACKAGE_BAD_MANIFEST", f"{name} 不能超过 1 MiB")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        _fail("CONNECTOR_PACKAGE_BAD_FILE", f"{name} 必须是 UTF-8 文本")
    try:
        value = json.loads(text)
    except json.JSONDecodeError as exc:
        _fail("CONNECTOR_PACKAGE_BAD_MANIFEST", f"{name} 不是有效的 JSON：{exc.msg}")
    if not isinstance(value, dict):
        _fail("CONNECTOR_PACKAGE_BAD_MANIFEST", f"{title} 必须是 JSON 对象")
    return value


def _https_url(value: Any, title: str) -> str:
    """MCP server URL：必须是 HTTPS，且不能带凭据 / 查询串 / 片段。"""
    url = str(value or "").strip()
    if not url:
        _fail("CONNECTOR_PACKAGE_BAD_MCP", f"{title} 不能为空")
    if len(url) > MAX_URL:
        _fail("CONNECTOR_PACKAGE_BAD_MCP", f"{title} 不能超过 {MAX_URL} 个字符")
    try:
        parts = urlsplit(url)
    except ValueError:
        _fail("CONNECTOR_PACKAGE_BAD_MCP", f"{title} 不是合法的 URL")
    if parts.scheme != "https":
        _fail("CONNECTOR_PACKAGE_BAD_MCP", f"{title} 必须是 HTTPS 地址")
    if not parts.hostname:
        _fail("CONNECTOR_PACKAGE_BAD_MCP", f"{title} 缺少主机名")
    if parts.username or parts.password:
        _fail("CONNECTOR_PACKAGE_BAD_MCP", f"{title} 不能包含用户名或密码")
    if parts.query:
        _fail("CONNECTOR_PACKAGE_BAD_MCP", f"{title} 不能包含查询串")
    if parts.fragment:
        _fail("CONNECTOR_PACKAGE_BAD_MCP", f"{title} 不能包含片段")
    return url


def _oauth_endpoint(value: Any, title: str) -> str:
    """OAuth 端点：HTTPS；仅本机回环允许 HTTP（本地联调 / 测试）。"""
    url = str(value or "").strip()
    if not url:
        _fail("CONNECTOR_PACKAGE_BAD_AUTH", f"OAuth 配置缺少 {title}")
    if len(url) > MAX_URL:
        _fail("CONNECTOR_PACKAGE_BAD_AUTH", f"{title} 不能超过 {MAX_URL} 个字符")
    try:
        parts = urlsplit(url)
    except ValueError:
        _fail("CONNECTOR_PACKAGE_BAD_AUTH", f"{title} 不是合法的 URL")
    if parts.username or parts.password:
        _fail("CONNECTOR_PACKAGE_BAD_AUTH", f"{title} 不能包含用户名或密码")
    if not parts.hostname:
        _fail("CONNECTOR_PACKAGE_BAD_AUTH", f"{title} 缺少主机名")
    if parts.scheme == "https":
        return url
    if parts.scheme == "http" and is_loopback(parts.hostname):
        return url
    _fail("CONNECTOR_PACKAGE_BAD_AUTH", f"{title} 必须是 HTTPS 地址（本机回环可用 HTTP）")
    return url  # pragma: no cover - 上一步必抛


def _mcp_url(manifest: dict[str, Any]) -> str:
    servers = manifest.get("mcpServers")
    if not isinstance(servers, dict) or not servers:
        _fail("CONNECTOR_PACKAGE_BAD_MCP", "mcp.json 必须包含非空的 mcpServers")
    # 只取第一个 MCP server
    name, server = next(iter(servers.items()))
    if not isinstance(server, dict):
        _fail("CONNECTOR_PACKAGE_BAD_MCP", f"MCP server {name} 必须是对象")
    return _https_url(server.get("url"), f"MCP server {name} 的 url")


def _scopes(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        raw = [part for part in re.split(r"[\s,]+", value) if part]
    elif isinstance(value, list):
        raw = value
    else:
        _fail("CONNECTOR_PACKAGE_BAD_AUTH", "scopes 必须是字符串数组")
    out: list[str] = []
    for part in raw:
        if not isinstance(part, str):
            _fail("CONNECTOR_PACKAGE_BAD_AUTH", "scopes 必须是字符串数组")
        token = part.strip()
        if not token or token in out:
            continue
        out.append(token[:MAX_SCOPE_CHARS])
        if len(out) >= MAX_SCOPES:
            break
    return out


def _header(value: Any, default: str) -> str:
    header = str(value or default).strip()
    if not _HEADER_RE.fullmatch(header):
        _fail("CONNECTOR_PACKAGE_BAD_AUTH", "header 只能包含字母、数字、连字符和下划线")
    return header


def _auth_config(ai: dict[str, Any]) -> dict[str, Any]:
    """归一 auth 配置。

    只保留白名单字段 —— 包里即便夹带 clientSecret 之类的字段也进不了库；
    出现 secret 字样直接拒绝，避免发布者误以为后端会使用它。
    """
    raw = ai.get("auth")
    if raw is None:
        return {"type": AUTH_TYPE_NONE}
    if not isinstance(raw, dict):
        _fail("CONNECTOR_PACKAGE_BAD_AUTH", "extensions.ai.enjiu.auth 必须是对象")
    for key in raw:
        if "secret" in str(key).lower() or "password" in str(key).lower():
            _fail(
                "CONNECTOR_PACKAGE_BAD_AUTH",
                "连接器包不能包含 client secret / password，请由服务端环境变量配置",
            )
    kind = str(raw.get("type") or AUTH_TYPE_NONE).strip().lower()
    if kind not in AUTH_TYPES:
        _fail("CONNECTOR_PACKAGE_BAD_AUTH", "auth.type 只能是 oauth / api-key / none")
    if kind == AUTH_TYPE_NONE:
        return {"type": AUTH_TYPE_NONE}
    if kind == AUTH_TYPE_API_KEY:
        template = str(raw.get("valueTemplate") or "${api_key}").strip()[:200]
        return {
            "type": AUTH_TYPE_API_KEY,
            "header": _header(raw.get("header"), "X-API-Key"),
            "value_template": template,
        }

    template = str(raw.get("valueTemplate") or "Bearer ${access_token}").strip()[:200]
    if "${access_token}" not in template:
        _fail(
            "CONNECTOR_PACKAGE_BAD_AUTH",
            "OAuth 的 valueTemplate 必须包含 ${access_token}",
        )
    config = {
        "type": AUTH_TYPE_OAUTH,
        "authorize_url": _oauth_endpoint(raw.get("authorizeUrl"), "authorizeUrl"),
        "token_url": _oauth_endpoint(raw.get("tokenUrl"), "tokenUrl"),
        "client_id": str(raw.get("clientId") or "").strip()[:200],
        "scopes": _scopes(raw.get("scopes")),
        "header": _header(raw.get("header"), "Authorization"),
        "value_template": template,
    }
    if not config["client_id"]:
        _fail("CONNECTOR_PACKAGE_BAD_AUTH", "OAuth 配置缺少 clientId")
    if raw.get("revokeUrl"):
        config["revoke_url"] = _oauth_endpoint(raw.get("revokeUrl"), "revokeUrl")
    return config


def _manifest_text(manifest: dict[str, Any], key: str, limit: int) -> str:
    value = manifest.get(key)
    return (value if isinstance(value, str) else "").strip()[:limit]


def _manifest_tags(ai: dict[str, Any], manifest: dict[str, Any]) -> list[str]:
    raw = ai.get("tags")
    if raw is None:
        raw = manifest.get("keywords")
    if raw is None:
        return []
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    for part in raw:
        token = str(part).strip()[:MAX_TAG_CHARS]
        if token and token not in out:
            out.append(token)
        if len(out) >= MAX_TAGS:
            break
    return out


def _parse_package(
    data: bytes,
    *,
    slug_override: str = "",
    version_override: str = "",
) -> ConnectorPackage:
    files = _read_zip(data)
    plugin = _json_object(files, "plugin.json", "plugin.json")
    mcp = _json_object(files, "mcp.json", "mcp.json")

    mcp_url = _mcp_url(mcp)

    extensions = plugin.get("extensions")
    if not isinstance(extensions, dict):
        _fail("CONNECTOR_PACKAGE_BAD_MANIFEST", "plugin.json 缺少 extensions.ai.enjiu")
    ai = extensions.get("ai.enjiu")
    if not isinstance(ai, dict):
        _fail("CONNECTOR_PACKAGE_BAD_MANIFEST", "plugin.json 缺少 extensions.ai.enjiu")

    allowed_tools = ai.get("allowedTools")
    if "allowedTools" in ai and (
        not isinstance(allowed_tools, list)
        or not 1 <= len(allowed_tools) <= 50
        or any(not isinstance(tool, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", tool)
               for tool in allowed_tools)
    ):
        _fail("CONNECTOR_PACKAGE_BAD_MANIFEST", "连接器工具白名单无效")
    if ai.get("scheduledReadOnly") is True and not allowed_tools:
        _fail("CONNECTOR_PACKAGE_BAD_MANIFEST", "定时连接器必须声明只读工具白名单")

    name = _manifest_text(plugin, "name", 120)
    slug = (slug_override or name).strip()
    if not slug:
        _fail(
            "CONNECTOR_PACKAGE_BAD_MANIFEST",
            "缺少连接器标识 slug（可在 plugin.json 写 name，或在发布时填写）",
        )
    if not SLUG_RE.fullmatch(slug) or slug.endswith("-"):
        _fail(
            "CONNECTOR_PACKAGE_BAD_MANIFEST",
            "连接器标识 slug 只能是小写字母/数字/连字符，3–49 位且不能以连字符结尾",
        )

    semver = (version_override or _manifest_text(plugin, "version", 32)).strip()
    if not SEMVER_RE.fullmatch(semver):
        _fail("CONNECTOR_PACKAGE_BAD_MANIFEST", "版本必须是 x.y.z 形式的语义版本")

    display_name = (
        _manifest_text(ai, "displayName", 120) or name or slug
    )
    description = _manifest_text(plugin, "description", 5000)
    category = (_manifest_text(ai, "category", 40) or _manifest_text(plugin, "category", 40))

    digest = hashlib.sha256()
    for filename in sorted(files):
        digest.update(filename.encode("utf-8"))
        digest.update(b"\0")
        digest.update(hashlib.sha256(files[filename]).digest())

    return ConnectorPackage(
        slug=slug,
        semver=semver,
        name=name or slug,
        display_name=display_name,
        description=description,
        category=category,
        tags=_manifest_tags(ai, plugin),
        auth=_auth_config(ai),
        mcp_url=mcp_url,
        files=files,
        sha256=hashlib.sha256(data).hexdigest(),
        fingerprint=digest.hexdigest(),
        size=len(data),
        file_count=len(files),
    )


# ── 发布 / 下载 ─────────────────────────────────────────────────────────────


def _storage_key(tenant_id: Optional[int], slug: str, semver: str) -> str:
    scope = "public" if tenant_id is None else str(tenant_id)
    return f"connector-market/{scope}/{slug}/{semver}.zip"


def publish(
    db: Session,
    ctx: PermissionContext,
    data: bytes,
    *,
    changelog: str = "",
    visibility: str = VISIBILITY_TENANT,
    category: str = "",
    display_name: str = "",
    publisher_name: str = "",
    slug: str = "",
    version: str = "",
    managed: bool = False,
) -> dict[str, Any]:
    package = _parse_package(data, slug_override=slug, version_override=version)

    require_direct_publish(package.slug, managed)

    if visibility not in VISIBILITY_VALUES:
        _fail("CONNECTOR_MARKET_BAD_VISIBILITY", "visibility 只能是 tenant / public")
    if visibility == VISIBILITY_PUBLIC:
        _fail("CONNECTOR_MARKET_FORBIDDEN", "公共连接器市场已下线，只支持本组织可见", 403)

    tenant_id = None if visibility == VISIBILITY_PUBLIC else ctx.tenant_id
    stmt = select(ConnectorMarketItem).where(ConnectorMarketItem.slug == package.slug)
    stmt = stmt.where(
        ConnectorMarketItem.tenant_id.is_(None)
        if tenant_id is None
        else ConnectorMarketItem.tenant_id == tenant_id
    )
    item = db.scalars(stmt).first()
    created = item is None
    if item is None:
        item = ConnectorMarketItem(
            tenant_id=tenant_id,
            slug=package.slug,
            name=package.name,
            display_name=(display_name or package.display_name)[:120],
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
        select(ConnectorMarketVersion).where(
            ConnectorMarketVersion.item_id == item.id,
            ConnectorMarketVersion.semver == package.semver,
        )
    ).first()
    if existing is not None:
        if existing.fingerprint == package.fingerprint:
            return _publish_result(item, existing, created=created, repeated=True)
        _fail("CONNECTOR_MARKET_VERSION_EXISTS", "同版本号已存在且内容不同，请提升版本号", 409)

    key = _storage_key(item.tenant_id, item.slug, package.semver)
    try:
        get_storage().save_bytes(key, data, content_type="application/zip")
    except Exception:  # noqa: BLE001
        _fail("CONNECTOR_MARKET_STORAGE_UNAVAILABLE", "连接器包写入存储失败，请稍后重试", 503)

    version_row = ConnectorMarketVersion(
        item_id=item.id,
        semver=package.semver,
        sha256=package.sha256,
        fingerprint=package.fingerprint,
        size=package.size,
        file_count=package.file_count,
        mcp_url=package.mcp_url,
        auth_json=json.dumps(package.auth, ensure_ascii=False),
        changelog=changelog.strip()[:2000],
        status=VERSION_STATUS_PUBLISHED,
        published_at=_now(),
    )
    db.add(version_row)
    db.flush()

    item.name = package.name
    item.description = package.description
    if display_name.strip() or package.display_name:
        item.display_name = (display_name or package.display_name).strip()[:120]
    if category.strip() or package.category:
        item.category = (category or package.category).strip()[:40]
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
    db.refresh(version_row)
    return _publish_result(item, version_row, created=created, repeated=False)


def _publish_result(
    item: ConnectorMarketItem,
    version: ConnectorMarketVersion,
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
) -> tuple[ConnectorMarketVersion, BinaryIO]:
    item = _get_item(db, ctx, slug)
    stmt = select(ConnectorMarketVersion).where(
        ConnectorMarketVersion.item_id == item.id,
        ConnectorMarketVersion.status == VERSION_STATUS_PUBLISHED,
    )
    if version:
        stmt = stmt.where(ConnectorMarketVersion.semver == version)
    else:
        latest = _latest_version(db, item)
        if latest is None:
            _fail("CONNECTOR_MARKET_VERSION_NOT_FOUND", "连接器还没有可用版本", 404)
        stmt = stmt.where(ConnectorMarketVersion.id == latest.id)
    target = db.scalars(stmt).first()
    if target is None:
        _fail("CONNECTOR_MARKET_VERSION_NOT_FOUND", "连接器版本不存在", 404)
    key = _storage_key(item.tenant_id, item.slug, target.semver)
    try:
        handle = get_storage().open(key)
    except Exception:  # noqa: BLE001
        _fail("CONNECTOR_MARKET_STORAGE_UNAVAILABLE", "连接器包暂时无法下载，请稍后重试", 503)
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
        select(ConnectorMarketInstall).where(
            ConnectorMarketInstall.tenant_id == ctx.tenant_id,
            ConnectorMarketInstall.user_id == ctx.user_id,
            ConnectorMarketInstall.device_id == device,
            ConnectorMarketInstall.item_id == item.id,
        )
    ).first()
    now = _now()
    if row is None:
        row = ConnectorMarketInstall(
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
    """客户端运行参数；与技能市场保持同一静态口径。"""
    return {
        "catalog": {"max_description": 200, "max_total": 12000},
        "disabled": [],
        "approval_rules": {},
    }
