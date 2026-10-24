"""Agent 读取上传输入文件时的“理解”能力：文档转文本、图片转描述。

放在执行器之外是为了把两件重活与 Agent 循环解耦：
- PDF/DOCX 复用文档提取节点的 docling 解析；
- 图片走模型中心「视觉理解」里默认的视觉模型，结果作为工具文本返回。

所有失败都收敛成 `InputUnderstandingError`，由 Agent 工具转成一条错误结果
回灌给模型（而不是让整个节点失败）—— 例如没有配置视觉模型时，模型应当能
看到“为什么看不到图”，然后继续用自己的知识回答或改用脚本。
"""
from __future__ import annotations

import io
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from app.core.config import settings
from app.core.workflow_engine.errors import ClassifiedError

_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp"}
_DOC_EXTS = {".pdf", ".docx"}
_DEFAULT_IMAGE_PROMPT = (
    "请客观描述这张图片的关键信息：出现的文字（请尽量原样摘录）、图表结构与数据、"
    "界面元素、场景与人物动作。只描述看得见的内容，不要推测或评价；控制在 800 字以内。"
)


class InputUnderstandingError(RuntimeError):
    """输入文件无法被 Agent 理解（缺模型、解析失败、超时等）。"""

    def __init__(self, message: str, suggestion: str = "") -> None:
        super().__init__(message)
        self.suggestion = suggestion


@dataclass(frozen=True)
class _VlmChoice:
    name: str
    vendor: str
    model_name: str
    api_base: str
    api_key: str


def _default_vlm(tenant_id: Optional[int]) -> _VlmChoice:
    """取当前租户可见的默认视觉模型（本租户优先，其次平台级）。"""
    try:
        from sqlalchemy import or_, select

        from app.db.session import SessionLocal
        from app.models.ai_model import MODEL_TYPE_VLM, PLATFORM_TENANT_ID, AiModel
    except Exception as exc:  # noqa: BLE001
        raise InputUnderstandingError("无法读取模型中心配置") from exc

    scope = (
        AiModel.tenant_id == PLATFORM_TENANT_ID
        if tenant_id is None
        else or_(
            AiModel.tenant_id == int(tenant_id),
            AiModel.tenant_id == PLATFORM_TENANT_ID,
        )
    )
    try:
        with SessionLocal() as db:  # type: ignore[call-arg]
            record = db.scalars(
                select(AiModel)
                .where(
                    AiModel.model_type == MODEL_TYPE_VLM,
                    AiModel.enabled.is_(True),
                    scope,
                )
                .order_by(AiModel.is_default.desc(), AiModel.id.desc())
                .limit(1)
            ).first()
            if record is None:
                raise InputUnderstandingError(
                    "未配置视觉模型，无法描述上传的图片",
                    suggestion=(
                        "到「模型中心 → 视觉理解」登记一个视觉模型并设为默认；"
                        "也可以让技能脚本处理图片，或改用文字说明。"
                    ),
                )
            choice = _VlmChoice(
                name=record.name,
                vendor=str(record.vendor or "").strip(),
                model_name=str(record.model_name or "").strip(),
                api_base=str(record.api_base or "").strip(),
                api_key=str(record.api_key or "").strip(),
            )
    except InputUnderstandingError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise InputUnderstandingError(
            "读取视觉模型配置失败",
            suggestion="检查数据库连接后重试。",
        ) from exc

    if not choice.api_key or not choice.model_name:
        raise InputUnderstandingError(
            f"视觉模型「{choice.name}」配置不完整",
            suggestion=(
                "到「模型中心 → 视觉理解」补齐该模型的 API Key 与模型名；"
                "或让技能脚本处理图片。"
            ),
        )
    return choice


def extract_document_text(data: bytes, ext: str) -> str:
    """PDF/DOCX -> Markdown 文本（复用文档提取节点的 docling 链路）。"""
    suffix = str(ext or "").lower()
    if suffix not in _DOC_EXTS:
        raise InputUnderstandingError(
            f"不支持的文档类型：{suffix or '无扩展名'}",
            suggestion="当前支持 PDF / DOCX；TXT / MD / CSV / JSON 直接按文本读取。",
        )
    # 惰性导入：docling 与模型环境只在真正需要解析文档时才加载
    from app.core.workflow_engine.executors.document import _do_extract

    try:
        return _do_extract(data, suffix)
    except ClassifiedError as exc:
        raise InputUnderstandingError(exc.message, suggestion=exc.suggestion) from exc
    except Exception as exc:  # noqa: BLE001
        raise InputUnderstandingError(
            f"文档解析失败：{str(exc)[:300]}",
            suggestion="确认文档没有损坏；必要时改用 TXT/MD，或让技能脚本处理。",
        ) from exc


def describe_image(data: bytes, content_type: str, *, tenant_id: Optional[int]) -> tuple[str, str]:
    """上传图片 -> 视觉模型描述。返回 `(描述文本, 模型显示名)`。"""
    if not data:
        raise InputUnderstandingError("图片内容为空", suggestion="重新上传图片后再试。")
    choice = _default_vlm(tenant_id)

    suffix = _suffix_for_image(content_type, data)
    path = ""
    try:
        if suffix == ".webp":
            # vlm_client 的 data URL 只按 png / 其它=jpeg 区分；WebP 直接给它会被
            # 标成 image/jpeg。先转成 PNG，保证上游拿到真实格式。
            from PIL import Image

            with Image.open(io.BytesIO(data)) as image:
                image.load()
                if image.mode not in ("RGB", "RGBA"):
                    image = image.convert("RGBA")
                buffer = io.BytesIO()
                image.save(buffer, "PNG")
                data = buffer.getvalue()
            suffix = ".png"

        from app.services import vlm_client

        with tempfile.NamedTemporaryFile(
            prefix="wf-agent-image-", suffix=suffix, delete=False
        ) as tmp:
            tmp.write(data)
            path = tmp.name
        text = vlm_client.describe_frames(
            [Path(path)],
            vendor=choice.vendor,
            model=choice.model_name,
            record=SimpleVlmRecord(
                name=choice.name,
                vendor=choice.vendor,
                model_name=choice.model_name,
                api_base=choice.api_base,
                api_key=choice.api_key,
            ),
            prompt=_DEFAULT_IMAGE_PROMPT,
        )
    except InputUnderstandingError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise InputUnderstandingError(
            f"视觉模型调用失败：{str(exc)[:400]}",
            suggestion=(
                "检查「模型中心 → 视觉理解」里的地址、密钥与模型名；"
                "也可以让技能脚本处理图片。"
            ),
        ) from exc
    finally:
        if path:
            try:
                os.unlink(path)
            except OSError:
                pass

    text = str(text or "").strip()
    if not text:
        raise InputUnderstandingError(
            "视觉模型返回了空描述",
            suggestion="换一张更清晰的图片，或稍后重试。",
        )
    return text, choice.name


class SimpleVlmRecord:
    """`vlm_client.resolve_vendor` 只需要这几个字段；避免把 ORM 对象带出会话。"""

    def __init__(self, *, name: str, vendor: str, model_name: str, api_base: str, api_key: str) -> None:
        self.name = name
        self.vendor = vendor
        self.model_name = model_name
        self.api_base = api_base
        self.api_key = api_key


def _tenant_id_holder() -> None:
    raise RuntimeError("tenant_id must be passed")


def _suffix_for_image(content_type: str, data: bytes) -> str:
    ctype = str(content_type or "").split(";")[0].strip().lower()
    if ctype == "image/png":
        return ".png"
    if ctype == "image/webp":
        return ".webp"
    if ctype == "image/jpeg":
        return ".jpg"
    # 向上兼容：content-type 缺失时按魔数判断
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    return ".png"
