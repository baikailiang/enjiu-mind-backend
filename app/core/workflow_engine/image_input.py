"""LLM 节点的图片输入：把「图片地址」变成可直接塞进 messages 的 data URL。

为什么单独一个模块：图片取值这条链路有四件互相独立的事——解析变量、下载、
校验、编码——散在 LLM 执行器里会让那个文件继续膨胀，也不便于单测逐条打桩。
执行器只负责「读配置 + 拼 content + 记账」。

设计取向（与全项目的多模态链路保持一致，见 `vlm_client._data_url`）：

- **一律由后端取字节、内联成 data URL**，不把公网 URL 直接交给厂商。
  原因是厂商侧拉取不可控：境外图床在境内厂商那边经常拉不动、防盗链会 403、
  内网上传的图厂商根本访问不到（预签名 URL 对外不可达，公开桶又违反租户隔离）。
  内联之后失败点收敛到本模块一处，报错能归类。
- **类型以魔数为准**，不信任扩展名，也不完全信任 Content-Type（图床返回
  `application/octet-stream` 很常见，而防盗链会返回 `text/html` 登录页）。
- **SSRF 走既有的守卫**（`executors/http.py::_guard_private_host` /
  `_guard_redirect_hop`），重定向的每一跳都重新校验，与 HTTP / 文档节点同一口径。

上限按「一次请求能被上游接受」来定：单张 10MB、单次 20MB、最多 4 张
（对齐 `VLM_MAX_FRAMES_PER_CALL=4` 的工程习惯）。压缩留到 P1，本版只做校验。
"""
from __future__ import annotations

import base64
import logging
import re
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Optional

import httpx

from app.core.workflow_engine.errors import ClassifiedError, ErrorCode

log = logging.getLogger(__name__)

#: 单次请求最多几张图。超过直接截断（并留一条日志），不报错 —— 用户多半是把
#: 一个数组整个拖进来了，截断比失败更好用
MAX_IMAGES = 4
#: 单张图片上限
MAX_IMAGE_BYTES = 10 * 1024 * 1024
#: 单次请求图片总量上限
MAX_TOTAL_BYTES = 20 * 1024 * 1024
#: 单张图片下载超时（秒）
DOWNLOAD_TIMEOUT = 15.0
#: 只接受这三类（厂商侧与 OpenAI 兼容端点的交集）
ALLOWED_MIME = ("image/png", "image/jpeg", "image/webp")

_DATA_URL_RE = re.compile(r"^data:([^;,]*)(;base64)?,(.*)$", re.DOTALL)


@dataclass(frozen=True)
class ImagePart:
    """一张已就绪的图片。

    `data_url` 是最终塞进 `image_url.url` 的内容；其余字段只用于 metadata
    （**绝不落 base64**，见 LlmExecutor 里对 node_executions.metadata 的说明）。
    """

    data_url: str
    mime: str
    size: int
    source: str
    #: 原始地址（data URL 只截前 80 字，避免日志被 base64 淹没）
    origin: str


def normalize_refs(value: Any, limit: int = MAX_IMAGES) -> list[str]:
    """把配置里的 `images` 归一化成地址列表。

    容忍这几种写法（都会拍平）：字符串、字符串数组、上游变量解析后得到的数组、
    `{"url": "..."}` / OpenAI 风格的 `{"image_url": {"url": "..."}}`，以及上传资产
    描述 `{"asset_id": 1, ...}`（转成 `asset://1`）。空串与重复项丢掉，顺序保持，
    最多 `limit` 条。

    **结构化的对象如果没有可识别字段，直接报错**：以前只读 `url`，于是开始节点的
    图片变量（描述对象）会被静默丢掉，节点「成功」但没吃到图 —— 这类静默错误
    比报错难查得多。
    """
    out: list[str] = []
    seen: set[str] = set()

    def add(text: str) -> None:
        text = text.strip()
        if text and text not in seen:
            seen.add(text)
            out.append(text)

    def from_dict(item: dict) -> Optional[str]:
        for key in ("url", "data_url", "src"):
            value = item.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
            # {"url": {"asset_id": 1}}：变量整体落进 url 字段时也要认得
            if isinstance(value, dict):
                nested = from_dict(value)
                if nested is not None:
                    return nested
        for key in ("asset_id", "ref"):
            if key not in item:
                continue
            value = item.get(key)
            if isinstance(value, bool):
                continue
            if isinstance(value, int) and value > 0:
                return f"asset://{value}"
            if isinstance(value, str):
                text = value.strip()
                if text.startswith("asset://") or text.isdigit():
                    return text if text.startswith("asset://") else f"asset://{text}"
        nested = item.get("image_url")
        if isinstance(nested, str) and nested.strip():
            return nested.strip()
        if isinstance(nested, dict):
            return from_dict(nested)
        return None

    def walk(item: Any) -> None:
        if len(out) >= limit:
            return
        if isinstance(item, str):
            add(item)
        elif isinstance(item, dict):
            text = from_dict(item)
            if text is None:
                raise ClassifiedError(
                    ErrorCode.LLM_CONFIG_ERROR,
                    "images 里有无法识别的图片项（缺少 url / asset_id）",
                    suggestion=(
                        "图片项可以是地址字符串、{\"url\": \"https://...\"}，"
                        "或开始节点的图片变量；不要传只有 kind/name 的对象。"
                    ),
                    detail={"keys": sorted(str(k) for k in item.keys())[:10]},
                )
            add(text)
        elif isinstance(item, (list, tuple)):
            for sub in item:
                walk(sub)

    walk(value)
    return out


def count_refs(value: Any) -> int:
    """原始配置里有多少个非空地址（用于「超过 4 张被截断」的提示）。"""
    return len(normalize_refs(value, limit=10_000))


def message_has_images(messages: list[dict]) -> bool:
    """这批 messages 里有没有图片分段（决定要不要切多模态协议）。"""
    for message in messages or []:
        content = message.get("content") if isinstance(message, dict) else None
        if isinstance(content, list) and any(
            isinstance(part, dict) and part.get("type") == "image_url" for part in content
        ):
            return True
    return False


def build_user_content(
    prompt: str, images: list[ImagePart], detail: str = "auto"
) -> list[dict]:
    """拼 user 消息的 content：一段文字 + 若干张图（OpenAI 兼容结构）。"""
    content: list[dict] = []
    if prompt:
        content.append({"type": "text", "text": prompt})
    for image in images:
        payload: dict[str, Any] = {"url": image.data_url}
        # detail 只认 low / high；auto 是各家的默认值，不显式传（部分网关不认这个键）
        if detail in ("low", "high"):
            payload["detail"] = detail
        content.append({"type": "image_url", "image_url": payload})
    return content


def _sniff_mime(data: bytes) -> Optional[str]:
    """按文件头判断真实类型。返回 None 表示不是我们支持的三种图片。"""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    # RIFF....WEBP
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def _origin_of(ref: str) -> str:
    """给日志 / metadata 用的原始地址（data URL 只留前缀）。"""
    return ref[:80] + "…" if ref.startswith("data:") and len(ref) > 80 else ref[:200]


def _decode_data_url(ref: str) -> ImagePart:
    match = _DATA_URL_RE.match(ref)
    if not match:
        raise ClassifiedError(
            ErrorCode.IMAGE_UNSUPPORTED_TYPE,
            "图片地址不是合法的 data URL",
            suggestion="data URL 形如 `data:image/png;base64,iVBORw0…`；也可以换成 http(s) 图片直链。",
            detail={"origin": _origin_of(ref)},
        )
    declared = (match.group(1) or "").strip().lower()
    is_base64 = bool(match.group(2))
    body = match.group(3)
    if not is_base64:
        raise ClassifiedError(
            ErrorCode.IMAGE_UNSUPPORTED_TYPE,
            f"不支持非 base64 的 data URL（声明类型 {declared or '未声明'}）",
            suggestion="把图片转成 base64 data URL，或改用 http(s) 直链。",
            detail={"origin": _origin_of(ref)},
        )
    if declared and declared not in ALLOWED_MIME:
        raise ClassifiedError(
            ErrorCode.IMAGE_UNSUPPORTED_TYPE,
            f"不支持的图片类型：{declared}（只支持 png / jpeg / webp）",
            suggestion="另存为 PNG / JPEG / WEBP 后再用；GIF、SVG、BMP 都不在上游支持范围内。",
            detail={"origin": _origin_of(ref), "declared": declared},
        )
    try:
        raw = base64.b64decode(body, validate=False)
    except (ValueError, TypeError) as exc:
        raise ClassifiedError(
            ErrorCode.IMAGE_UNSUPPORTED_TYPE,
            "data URL 的 base64 内容解不开",
            suggestion="确认 data URL 完整（没有被换行/截断破坏）。",
            detail={"origin": _origin_of(ref)},
        ) from exc
    return _to_part(raw, declared, ref)


def _to_part(raw: bytes, declared: str, ref: str, *, source: str = "") -> ImagePart:
    """校验体积与真实类型，产出 ImagePart。"""
    size = len(raw)
    if size == 0:
        raise ClassifiedError(
            ErrorCode.IMAGE_UNSUPPORTED_TYPE,
            "图片内容为空",
            suggestion="确认地址指向的是一张真实的图片。",
            detail={"origin": _origin_of(ref)},
        )
    if size > MAX_IMAGE_BYTES:
        raise ClassifiedError(
            ErrorCode.IMAGE_TOO_LARGE,
            f"图片 {size / 1024 / 1024:.1f}MB，超过单张上限 {MAX_IMAGE_BYTES // 1024 // 1024}MB",
            suggestion="压缩或缩小图片后再用；手机原图常见 4~8MB，截图通常不到 1MB。",
            detail={"origin": _origin_of(ref), "bytes": size},
        )
    mime = _sniff_mime(raw)
    if mime is None:
        raise ClassifiedError(
            ErrorCode.IMAGE_UNSUPPORTED_TYPE,
            f"取到的内容不是 png / jpeg / webp（声明类型 {declared or '未声明'}）",
            suggestion=(
                "常见成因：地址是网页而不是图片、图床开了防盗链、需要登录才能访问。"
                "换成可直连的图片地址，或把图片上传后引用。"
            ),
            detail={"origin": _origin_of(ref), "declared": declared, "bytes": size},
        )
    encoded = base64.b64encode(raw).decode("ascii")
    return ImagePart(
        data_url=f"data:{mime};base64,{encoded}",
        mime=mime,
        size=size,
        source=source or ("data-url" if ref.startswith("data:") else "url"),
        origin=_origin_of(ref),
    )


async def _fetch(ref: str) -> bytes:
    """下载一张公网图片（含 SSRF 防护与体积上限）。"""
    # 惰性导入：executors/http.py 会反向依赖引擎里的错误体系，
    # 顶层导入容易在某些入口（如单独跑本模块的测试）成环
    from app.core.workflow_engine.executors.http import (
        _guard_private_host,
        _guard_redirect_hop,
    )

    try:
        await _guard_private_host(ref)
    except ValueError as exc:
        raise ClassifiedError(
            ErrorCode.IMAGE_FETCH_FAILED,
            f"图片地址被拦下：{exc}",
            suggestion="换成公网可直连的图片地址；内网地址需要先上传到对象存储。",
            detail={"origin": _origin_of(ref)},
        ) from exc

    chunks: list[bytes] = []
    total = 0
    client = httpx.AsyncClient(
        timeout=DOWNLOAD_TIMEOUT,
        follow_redirects=True,
        event_hooks={"request": [_guard_redirect_hop]},
    )
    try:
        async with client:
            async with client.stream("GET", ref) as resp:
                if resp.status_code >= 400:
                    raise ClassifiedError(
                        ErrorCode.IMAGE_FETCH_FAILED,
                        f"图片下载返回 {resp.status_code}",
                        suggestion=(
                            "403 多为防盗链；404 检查地址是否失效；"
                            "把图片上传后引用，或换可直连的地址。"
                        ),
                        detail={"origin": _origin_of(ref), "status": resp.status_code},
                    )
                content_type = (resp.headers.get("content-type") or "").split(";")[0].strip().lower()
                if content_type.startswith("text/") or content_type in (
                    "application/json",
                    "application/xml",
                ):
                    raise ClassifiedError(
                        ErrorCode.IMAGE_UNSUPPORTED_TYPE,
                        f"地址返回的是 {content_type}，不是图片",
                        suggestion="这个地址多半是网页 / 登录页 / 接口返回体，换成图片直链。",
                        detail={"origin": _origin_of(ref), "content_type": content_type},
                    )
                declared_length = resp.headers.get("content-length")
                if declared_length and declared_length.isdigit() and int(declared_length) > MAX_IMAGE_BYTES:
                    raise ClassifiedError(
                        ErrorCode.IMAGE_TOO_LARGE,
                        f"图片声明体积 {int(declared_length) / 1024 / 1024:.1f}MB，"
                        f"超过单张上限 {MAX_IMAGE_BYTES // 1024 // 1024}MB",
                        suggestion="压缩或缩小图片后再用。",
                        detail={"origin": _origin_of(ref), "bytes": int(declared_length)},
                    )
                async for chunk in resp.aiter_bytes():
                    total += len(chunk)
                    if total > MAX_IMAGE_BYTES:
                        # 边下边判：不先把 100MB 全读进内存再报错
                        raise ClassifiedError(
                            ErrorCode.IMAGE_TOO_LARGE,
                            f"图片超过单张上限 {MAX_IMAGE_BYTES // 1024 // 1024}MB",
                            suggestion="压缩或缩小图片后再用。",
                            detail={"origin": _origin_of(ref), "bytes": total},
                        )
                    chunks.append(chunk)
    except ClassifiedError:
        raise
    except httpx.TimeoutException as exc:
        raise ClassifiedError(
            ErrorCode.IMAGE_FETCH_FAILED,
            f"图片下载超时（{DOWNLOAD_TIMEOUT:g}s）",
            suggestion="换更快的图床，或把图片上传后引用；执行器不会为图片单独重试。",
            detail={"origin": _origin_of(ref)},
        ) from exc
    except httpx.HTTPError as exc:
        raise ClassifiedError(
            ErrorCode.IMAGE_FETCH_FAILED,
            f"图片下载失败：{exc}",
            suggestion="确认地址可公网访问；内网地址需要先上传。",
            detail={"origin": _origin_of(ref)},
        ) from exc
    except ValueError as exc:
        # 重定向跳到私网时 `_guard_redirect_hop` 抛的是 ValueError，且发生在
        # httpx 内部；不接住的话会被上层归成 INTERNAL_ERROR，看不出是 SSRF 拦截
        raise ClassifiedError(
            ErrorCode.IMAGE_FETCH_FAILED,
            f"图片地址被拦下：{exc}",
            suggestion="换公网可直连的图片地址；内网地址需要先上传到对象存储。",
            detail={"origin": _origin_of(ref)},
        ) from exc
    return b"".join(chunks)


async def load_image_parts(
    refs: list[str],
    *,
    total_limit: int = MAX_TOTAL_BYTES,
    asset_loader: Optional[Callable[[int], Awaitable[bytes]]] = None,
) -> list[ImagePart]:
    """把地址列表取成 ImagePart 列表。

    data URL 直接解码（限长），http(s) 下载，`asset://id` 交给 `asset_loader`
    （由执行器按 tenant + workflow 读取上传资产）。**任何一张失败都整体失败**：
    少喂一张图的回答看着正常，但结论可能是错的 —— 这类静默错误比报错更难查。
    """
    parts: list[ImagePart] = []
    total = 0
    for ref in refs:
        if ref.startswith("data:"):
            part = _decode_data_url(ref)
        elif ref.startswith(("http://", "https://")):
            raw = await _fetch(ref)
            part = _to_part(raw, "", ref)
        elif ref.startswith("asset://"):
            raw_id = ref[len("asset://"):]
            if asset_loader is None or not raw_id.isdigit():
                raise ClassifiedError(
                    ErrorCode.INPUT_ASSET_INVALID,
                    f"图片资产引用无法解析：{_origin_of(ref)}",
                    suggestion="重新上传图片，并使用上传接口返回的 ref（形如 asset://123）。",
                    detail={"origin": _origin_of(ref)},
                )
            raw = await asset_loader(int(raw_id))
            part = _to_part(raw, "", ref, source="asset")
        else:
            raise ClassifiedError(
                ErrorCode.IMAGE_UNSUPPORTED_TYPE,
                f"不支持的图片地址：{_origin_of(ref)}",
                suggestion=(
                    "图片地址需以 http(s):// 开头、使用 data:image/...，"
                    "或使用上传接口返回的 asset:// 引用。"
                ),
                detail={"origin": _origin_of(ref)},
            )
        total += part.size
        if total > total_limit:
            raise ClassifiedError(
                ErrorCode.IMAGE_TOO_LARGE,
                f"图片总量 {total / 1024 / 1024:.1f}MB，超过单次上限 {total_limit // 1024 // 1024}MB",
                suggestion="减少张数（上限 4 张）或压缩后再用。",
                detail={"bytes": total},
            )
        parts.append(part)
    return parts
