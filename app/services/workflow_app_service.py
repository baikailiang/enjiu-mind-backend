"""工作流发布应用：固定已发布版本，并提供独立的使用入口。

应用层不复制图执行逻辑：运行时仍然调用既有 runner，只是固定
`workflow_version_id` 和 `source=published`，并把返回收敛为最终结果。
"""
from __future__ import annotations

import copy
import dataclasses
import hashlib
import json
import re
import secrets
from dataclasses import dataclass, field
from typing import Any, Optional, Protocol

from fastapi import HTTPException
from sqlalchemy import delete, func, select

from app.core.config import settings
from app.core.workflow_engine import WorkflowDSLError, parse_graph
from app.core.workflow_engine import runner as wf_runner
from app.db.session import SessionLocal
from app.models.dingtalk_channel import WfAppDingTalkChannel, WfDingTalkMessage
from app.models.feishu_channel import WfAppFeishuChannel, WfFeishuMessage
from app.models.user import User
from app.models.workflow import WfNodeExecution, WfWorkflowRun, WfWorkflowVersion
from app.models.workflow_app import WfWorkflowApp
from app.models.workflow_conversation import WfAppConversationTurn
from app.services import workflow_input_service as assets
from app.services import workflow_conversation_service as conversation_service
from app.services import workflow_memory_service as memory_service
from app.services import workflow_service as svc
from app.services.workflow_app_asset_service import release_replaced_asset

_APP_INPUT_TYPES = {"string", "number", "object", "document", "image"}
_MANAGE_ROLES = {"owner", "admin"}
_FILE_INPUT_TYPES = {"document", "image"}


@dataclass(frozen=True)
class StreamCandidate:
    """一个可输出给用户的 LLM 节点。"""

    id: str
    title: str
    stream: bool


@dataclass(frozen=True)
class InvokePlan:
    tenant_id: int
    workflow_id: int
    version_id: int
    app_id: int
    user_id: int
    graph_dsl: dict[str, Any]
    inputs: dict[str, Any]
    mode: str
    stream_node_id: Optional[str] = None
    #: 本次运行可能命中的最终节点。调用方不指定 stream_node_id 时，
    #: 流式消费者在运行时锁定实际执行的那个。
    stream_candidates: list[dict[str, str]] = field(default_factory=list)
    #: 运行触发方式：API 用 api，钉钉通道用 dingtalk，飞书通道用 feishu。
    trigger: str = "api"
    #: 会话记忆：由应用/通道层加载后传入；不写入 run.inputs。
    conversation_id: Optional[int] = None
    conversation_history: list[dict[str, Any]] = field(default_factory=list)
    conversation_user_text: str = ""
    #: 对外稳定记录 ID（MaxKB chat_record_id 等价物）；re_chat 复用。
    record_uid: Optional[str] = None
    #: 公开调用的客户端标识（IP），用于每客户端日限额与反馈归属。
    client_key: Optional[str] = None
    #: re_chat：被重跑的旧轮次不进入历史，成功后覆盖而不是新增。
    exclude_turn_id: Optional[int] = None
    replace_turn_id: Optional[int] = None
    #: 应用当日运行上限；权威判定由 runner 在启动临界区内完成，0 表示不限制。
    daily_run_limit: int = 0


class ChannelBinding(Protocol):
    """钉钉 / 飞书渠道配置里被运行链路用到的公共字段。"""

    id: int
    tenant_id: int
    app_id: int
    is_enabled: bool
    input_field: Optional[str]
    image_field: Optional[str]
    document_field: Optional[str]


def is_app_admin(role: str, is_superuser: bool) -> bool:
    return bool(is_superuser) or role in _MANAGE_ROLES


def require_app_admin(role: str, is_superuser: bool) -> None:
    if not is_app_admin(role, is_superuser):
        raise HTTPException(status_code=403, detail="需要组织管理员权限")


def _published_version(db, tenant_id: int, workflow_id: int) -> tuple[Any, WfWorkflowVersion]:
    wf = svc.get_workflow(db, tenant_id, workflow_id)
    if not wf.is_published or not wf.published_graph_dsl or int(wf.version or 0) <= 0:
        raise HTTPException(status_code=400, detail="工作流尚未发布，请先发布一个版本")
    version = db.scalar(
        select(WfWorkflowVersion).where(
            WfWorkflowVersion.tenant_id == int(tenant_id),
            WfWorkflowVersion.workflow_id == int(workflow_id),
            WfWorkflowVersion.version == int(wf.version),
        )
    )
    if version is None:
        raise HTTPException(status_code=409, detail="已发布版本快照不存在，请重新发布")
    return wf, version


def _new_slug(db) -> str:
    for _ in range(20):
        slug = f"app-{secrets.token_hex(4)}"
        exists = db.scalar(select(WfWorkflowApp.id).where(WfWorkflowApp.slug == slug))
        if exists is None:
            return slug
    raise HTTPException(status_code=500, detail="无法生成应用访问标识，请重试")


def create_app(
    db,
    *,
    tenant_id: int,
    user_id: int,
    workflow_id: int,
    name: Optional[str] = None,
    description: Optional[str] = None,
    icon: Optional[str] = None,
) -> WfWorkflowApp:
    wf, version = _published_version(db, tenant_id, workflow_id)
    existing = db.scalar(
        select(WfWorkflowApp).where(
            WfWorkflowApp.tenant_id == int(tenant_id),
            WfWorkflowApp.workflow_id == int(workflow_id),
        )
    )
    if existing is not None:
        # 发布即上线后，应用通常在发布时就自动建好了；这里做幂等：把调用方显式
        # 传入的名称/说明/图标应用上去，然后返回同一条记录（不会再建第二条）。
        changed = False
        if name:
            existing.name = str(name).strip()[:128] or existing.name
            changed = True
        if description is not None:
            existing.description = str(description)[:2000]
            changed = True
        if icon:
            existing.icon = str(icon)[:32]
            changed = True
        if changed:
            db.commit()
            db.refresh(existing)
        return existing
    app = WfWorkflowApp(
        tenant_id=int(tenant_id),
        workflow_id=int(workflow_id),
        version_id=int(version.id),
        version=int(version.version),
        name=str(name or wf.name or "工作流应用").strip()[:128],
        slug=_new_slug(db),
        description=str(description if description is not None else wf.description or "")[:2000],
        icon=str(icon or wf.icon or "🧩")[:32],
        run_as_user_id=int(user_id),
        created_by=int(user_id),
    )
    db.add(app)
    db.commit()
    db.refresh(app)
    return app


def list_apps(db, tenant_id: int, *, include_disabled: bool = False) -> list[WfWorkflowApp]:
    stmt = select(WfWorkflowApp).where(WfWorkflowApp.tenant_id == int(tenant_id))
    if not include_disabled:
        stmt = stmt.where(WfWorkflowApp.is_enabled.is_(True))
    return list(db.scalars(stmt.order_by(WfWorkflowApp.created_at.desc())).all())


def ensure_app_for_workflow(
    db, *, tenant_id: int, workflow_id: int, user_id: int
) -> WfWorkflowApp:
    """发布即上线：把工作流对应的应用推进到刚发布的那一版。

    工作流与应用是 1:1（建表时有唯一约束兜底），所以这里不再区分「创建智能体」和
    「同步最新版本」两个动作：没有记录就建一条，有就只改版本号，分享链接、访问口令、
    外观、配额这些配置一律不动。应用被停用时也不会因为发布而被重新启用 —— 停用是
    管理员的显式决定。
    """
    wf = svc.get_workflow(db, tenant_id, workflow_id)
    version = db.scalar(
        select(WfWorkflowVersion).where(
            WfWorkflowVersion.tenant_id == int(tenant_id),
            WfWorkflowVersion.workflow_id == int(workflow_id),
            WfWorkflowVersion.version == int(wf.version),
        )
    )
    if version is None:
        raise HTTPException(status_code=409, detail="已发布版本快照不存在，请重新发布")

    app = db.scalar(
        select(WfWorkflowApp).where(
            WfWorkflowApp.tenant_id == int(tenant_id),
            WfWorkflowApp.workflow_id == int(workflow_id),
        )
    )
    if app is None:
        app = WfWorkflowApp(
            tenant_id=int(tenant_id),
            workflow_id=int(workflow_id),
            version_id=int(version.id),
            version=int(version.version),
            name=str(wf.name or "工作流应用").strip()[:128],
            slug=_new_slug(db),
            description=str(wf.description or "")[:2000],
            icon=str(wf.icon or "🧩")[:32],
            run_as_user_id=int(user_id),
            created_by=int(user_id),
        )
        db.add(app)
    else:
        app.version_id = int(version.id)
        app.version = int(version.version)
    db.commit()
    db.refresh(app)
    return app


def app_briefs(db, tenant_id: int, workflow_ids: list[int]) -> dict[int, dict[str, Any]]:
    """列表用：一次查完这批工作流的应用摘要，避免每条工作流单独查一次。"""
    ids = {int(item) for item in workflow_ids}
    if not ids:
        return {}
    rows = db.scalars(
        select(WfWorkflowApp).where(
            WfWorkflowApp.tenant_id == int(tenant_id),
            WfWorkflowApp.workflow_id.in_(ids),
        )
    ).all()
    return {
        int(app.workflow_id): {
            "id": int(app.id),
            "slug": app.slug,
            "version": int(app.version),
            "is_enabled": bool(app.is_enabled),
            "has_token": bool(app.access_token_hash),
        }
        for app in rows
    }


def get_app(db, tenant_id: int, app_id: int) -> WfWorkflowApp:
    app = db.get(WfWorkflowApp, int(app_id))
    if app is None or app.tenant_id != int(tenant_id):
        raise HTTPException(status_code=404, detail="应用不存在")
    return app


def get_app_by_slug(db, tenant_id: int, slug: str) -> WfWorkflowApp:
    app = db.scalar(
        select(WfWorkflowApp).where(
            WfWorkflowApp.tenant_id == int(tenant_id),
            WfWorkflowApp.slug == str(slug),
        )
    )
    if app is None:
        raise HTTPException(status_code=404, detail="应用不存在")
    return app


def update_app(
    db,
    *,
    tenant_id: int,
    app_id: int,
    name: Optional[str] = None,
    description: Optional[str] = None,
    icon: Optional[str] = None,
    is_enabled: Optional[bool] = None,
    run_as_user_id: Optional[int] = None,
    daily_run_limit: Optional[int] = None,
    refresh_version: bool = False,
    prologue: Optional[str] = None,
    theme_color: Optional[str] = None,
    logo_url: Optional[str] = None,
    background_url: Optional[str] = None,
    user_avatar_url: Optional[str] = None,
    assistant_avatar_url: Optional[str] = None,
    disclaimer_text: Optional[str] = None,
    show_source: Optional[bool] = None,
    show_history: Optional[bool] = None,
    show_reasoning: Optional[bool] = None,
    header_text_color: Optional[str] = None,
    locale: Optional[str] = None,
    show_user_avatar: Optional[bool] = None,
    show_assistant_avatar: Optional[bool] = None,
    float_icon_url: Optional[str] = None,
    float_position: Optional[dict[str, Any]] = None,
    float_draggable: Optional[bool] = None,
    show_execution_detail: Optional[bool] = None,
    guide_image_url: Optional[str] = None,
    show_guide_image: Optional[bool] = None,
    allow_share_conversation: Optional[bool] = None,
    access_code: Optional[str] = None,
    whitelist_enabled: Optional[bool] = None,
    whitelist: Optional[list[str]] = None,
    client_daily_limit: Optional[int] = None,
) -> WfWorkflowApp:
    app = get_app(db, tenant_id, app_id)
    if refresh_version:
        _, version = _published_version(db, tenant_id, app.workflow_id)
        app.version_id = int(version.id)
        app.version = int(version.version)
    if name is not None:
        app.name = str(name).strip()[:128] or app.name
    if description is not None:
        app.description = str(description)[:2000]
    if icon is not None:
        app.icon = str(icon)[:32]
    if is_enabled is not None:
        app.is_enabled = bool(is_enabled)
    if run_as_user_id is not None:
        user = db.get(User, int(run_as_user_id))
        if user is None or not user.is_active or int(user.tenant_id or 0) != int(tenant_id):
            raise HTTPException(status_code=400, detail="应用执行身份必须是本组织的有效用户")
        app.run_as_user_id = int(user.id)
    if daily_run_limit is not None:
        app.daily_run_limit = int(daily_run_limit or 0)
    if prologue is not None:
        app.prologue = str(prologue)[:2000]
    if theme_color is not None:
        app.theme_color = str(theme_color)[:32]
    if logo_url is not None:
        old = str(app.logo_url or "")
        app.logo_url = str(logo_url)[:512]
        release_replaced_asset(old, app.logo_url)
    if background_url is not None:
        old = str(app.background_url or "")
        app.background_url = str(background_url)[:512]
        release_replaced_asset(old, app.background_url)
    if user_avatar_url is not None:
        old = str(app.user_avatar_url or "")
        app.user_avatar_url = str(user_avatar_url)[:512]
        release_replaced_asset(old, app.user_avatar_url)
    if assistant_avatar_url is not None:
        old = str(app.assistant_avatar_url or "")
        app.assistant_avatar_url = str(assistant_avatar_url)[:512]
        release_replaced_asset(old, app.assistant_avatar_url)
    if disclaimer_text is not None:
        app.disclaimer_text = str(disclaimer_text)[:1000]
    if show_source is not None:
        app.show_source = bool(show_source)
    if show_history is not None:
        app.show_history = bool(show_history)
    if show_reasoning is not None:
        app.show_reasoning = bool(show_reasoning)
    if header_text_color is not None:
        app.header_text_color = normalize_color(header_text_color, "头部标题字体颜色")
    if locale is not None:
        app.locale = str(locale)
    if show_user_avatar is not None:
        app.show_user_avatar = bool(show_user_avatar)
    if show_assistant_avatar is not None:
        app.show_assistant_avatar = bool(show_assistant_avatar)
    for field_name, value in (
        ("float_icon_url", float_icon_url),
        ("guide_image_url", guide_image_url),
    ):
        if value is not None:
            old = str(getattr(app, field_name) or "")
            new = str(value)[:512]
            setattr(app, field_name, new)
            release_replaced_asset(old, new)
    if float_position is not None:
        app.float_position_json = json.dumps(
            normalize_float_position(float_position), ensure_ascii=False
        )
    if float_draggable is not None:
        app.float_draggable = bool(float_draggable)
    if show_execution_detail is not None:
        app.show_execution_detail = bool(show_execution_detail)
    if show_guide_image is not None:
        app.show_guide_image = bool(show_guide_image)
    if allow_share_conversation is not None:
        app.allow_share_conversation = bool(allow_share_conversation)
    if access_code is not None:
        code = str(access_code).strip()
        app.access_code_plain = code[:64] or None
        app.access_code_hash = (
            hashlib.sha256(code.encode("utf-8")).hexdigest() if code else None
        )
    if whitelist_enabled is not None:
        app.whitelist_enabled = bool(whitelist_enabled)
    if whitelist is not None:
        app.whitelist_json = json.dumps(normalize_whitelist(whitelist), ensure_ascii=False)
    if client_daily_limit is not None:
        app.client_daily_limit = int(client_daily_limit or 0)
    db.commit()
    db.refresh(app)
    return app


_HEX_COLOR = re.compile(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$")


def normalize_color(value: str, label: str) -> str:
    """主题色/标题色只接受 #RGB 或 #RRGGBB，空串表示跟随默认。"""
    text = str(value or "").strip()
    if not text:
        return ""
    if not _HEX_COLOR.match(text):
        raise HTTPException(status_code=400, detail=f"{label}必须是 #RRGGBB 格式")
    return text.lower()


def normalize_float_position(value: dict[str, Any]) -> dict[str, Any]:
    """浮窗位置：左右/上下 + 0-500px 偏移；非法方向直接 400。"""
    raw = value if isinstance(value, dict) else {}
    side = str(raw.get("side") or "right").strip().lower()
    vside = str(raw.get("vside") or "bottom").strip().lower()
    if side not in ("left", "right"):
        raise HTTPException(status_code=400, detail="浮窗水平位置只能是 left 或 right")
    if vside not in ("top", "bottom"):
        raise HTTPException(status_code=400, detail="浮窗垂直位置只能是 top 或 bottom")

    def _offset(raw_value: Any, default: int) -> int:
        try:
            number = int(raw_value)
        except (TypeError, ValueError):
            return default
        return max(0, min(500, number))

    return {
        "side": side,
        "offsetX": _offset(raw.get("offsetX"), 24),
        "vside": vside,
        "offsetY": _offset(raw.get("offsetY"), 24),
    }


def app_float_position(app) -> dict[str, Any]:
    """读取应用的浮窗位置（脏数据回落到默认），供公开输出使用。"""
    try:
        value = json.loads(app.float_position_json or "{}")
    except (TypeError, ValueError):
        value = {}
    if not isinstance(value, dict):
        value = {}
    try:
        return normalize_float_position(value)
    except HTTPException:
        return normalize_float_position({})


def normalize_whitelist(items: list[str]) -> list[str]:
    """校验并归一 IP/CIDR 白名单；非法条目直接 400。"""
    import ipaddress

    result: list[str] = []
    for raw in items or []:
        value = str(raw or "").strip()
        if not value:
            continue
        try:
            result.append(str(ipaddress.ip_network(value, strict=False)))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=f"白名单条目不是合法 IP/CIDR：{value}") from exc
    return list(dict.fromkeys(result))


def app_whitelist(app) -> list[str]:
    try:
        value = json.loads(app.whitelist_json or "[]")
    except (TypeError, ValueError):
        return []
    return [str(item) for item in value] if isinstance(value, list) else []


def delete_app(db, *, tenant_id: int, app_id: int) -> None:
    app = get_app(db, tenant_id, app_id)
    channel_ids = list(
        db.scalars(
            select(WfAppDingTalkChannel.id).where(
                WfAppDingTalkChannel.tenant_id == int(tenant_id),
                WfAppDingTalkChannel.app_id == int(app_id),
            )
        ).all()
    )
    if channel_ids:
        db.execute(
            delete(WfDingTalkMessage).where(WfDingTalkMessage.channel_id.in_(channel_ids))
        )
        db.execute(
            delete(WfAppDingTalkChannel).where(WfAppDingTalkChannel.id.in_(channel_ids))
        )
    feishu_channel_ids = list(
        db.scalars(
            select(WfAppFeishuChannel.id).where(
                WfAppFeishuChannel.tenant_id == int(tenant_id),
                WfAppFeishuChannel.app_id == int(app_id),
            )
        ).all()
    )
    if feishu_channel_ids:
        db.execute(
            delete(WfFeishuMessage).where(
                WfFeishuMessage.channel_id.in_(feishu_channel_ids)
            )
        )
        db.execute(
            delete(WfAppFeishuChannel).where(
                WfAppFeishuChannel.id.in_(feishu_channel_ids)
            )
        )
    conversation_service.cleanup_app_conversations(
        db, tenant_id=tenant_id, app_id=app_id
    )
    db.delete(app)
    db.commit()


def _app_version_graph(db, app: WfWorkflowApp) -> dict[str, Any]:
    version = db.get(WfWorkflowVersion, int(app.version_id))
    if (
        version is None
        or int(version.tenant_id) != int(app.tenant_id)
        or int(version.workflow_id) != int(app.workflow_id)
        or not version.graph_dsl
    ):
        raise HTTPException(status_code=409, detail="应用固定的发布版本不存在，请同步最新版本")
    return copy.deepcopy(version.graph_dsl)


def _daily_quota_message(limit: int) -> str:
    return f"应用今日运行次数已达上限（{limit}），请明日再试或联系管理员调整"


def _preflight_daily_quota(db, app: WfWorkflowApp) -> None:
    """日限额的快速预检：能在存文件、装历史之前挡掉就先挡掉，省掉无用功。

    这里**不是**权威判定 —— 它只查不写，并发请求仍可能同时穿过检查。真正的
    收口在 `runner._db_create_run` 里：计数与建 run 行同会话、同在 `_START_LOCK`
    临界区内。保留预检只是为了让明显超额的请求不必先付出上传成本。
    """
    limit = int(app.daily_run_limit or 0)
    if limit <= 0:
        return
    if wf_runner.count_today_app_runs(db, int(app.tenant_id), int(app.id)) >= limit:
        raise HTTPException(status_code=429, detail=_daily_quota_message(limit))


def input_fields(db, app: WfWorkflowApp) -> list[dict[str, Any]]:
    graph_dsl = _app_version_graph(db, app)
    try:
        graph = parse_graph(graph_dsl, require_node_config=False)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=409, detail=f"应用工作流图不可用：{exc}") from exc
    start = next((node for node in graph.nodes.values() if node.type == "start"), None)
    if start is None:
        return []
    variables = start.data.get("variables")
    if not isinstance(variables, list):
        return []
    fields: list[dict[str, Any]] = []
    for item in variables:
        if not isinstance(item, dict) or not item.get("name"):
            continue
        field_type = str(item.get("type") or "string")
        if field_type not in _APP_INPUT_TYPES:
            field_type = "string"
        field = {
            "name": str(item["name"])[:64],
            "type": field_type,
            "required": bool(item.get("required")),
        }
        if "default" in item:
            field["default"] = item["default"]
        if item.get("description"):
            field["description"] = str(item["description"])[:500]
        fields.append(field)
    return fields


def _channel_missing_input_message(
    fields: list[dict[str, Any]],
    inputs: dict[str, Any],
    mapped_fields: set[str],
    *,
    channel_label: str = "钉钉",
) -> Optional[str]:
    missing = []
    for field in fields:
        if not field.get("required"):
            continue
        value = inputs.get(field["name"])
        if value is None or (isinstance(value, str) and not value.strip()):
            missing.append(field)
    if not missing:
        return None

    actionable = [field for field in missing if field["name"] in mapped_fields]
    blocked = [field for field in missing if field["name"] not in mapped_fields]
    messages: list[str] = []

    if actionable:
        documents = [field["name"] for field in actionable if field.get("type") == "document"]
        images = [field["name"] for field in actionable if field.get("type") == "image"]
        texts = [field["name"] for field in actionable if field.get("type") == "string"]
        others = [field["name"] for field in actionable if field.get("type") not in ("document", "image", "string")]
        def names_suffix(names: list[str]) -> str:
            return f"（{'、'.join(names)}）" if len(names) > 1 else ""

        parts: list[str] = []
        if documents:
            parts.append("上传文档" + names_suffix(documents))
        if images:
            parts.append("上传图片" + names_suffix(images))
        if texts:
            parts.append("发送文字" + names_suffix(texts))
        if others:
            parts.append("填写" + names_suffix(others))
        detail = "还需要" + "；".join(parts) + "。"
        media_kinds: list[str] = []
        if documents:
            media_kinds.append("文件")
        if images:
            media_kinds.append("图片")
        if media_kinds:
            detail += f"请在{channel_label}里发送对应的{'/'.join(media_kinds)}消息"
            if texts:
                detail += "，并补充文字。"
            else:
                detail += "；只发文字无法运行。"
        elif texts:
            detail += "请补充文字后再试。"
        else:
            detail += f"请联系管理员调整{channel_label}接入。"
        messages.append(detail)

    if blocked:
        names = "、".join(field["name"] for field in blocked)
        messages.append(
            f"当前{channel_label}接入无法提供这些必填参数：{names}，请联系管理员重新配置。"
        )
    return " ".join(messages)


def validate_inputs(fields: list[dict[str, Any]], inputs: dict[str, Any]) -> None:
    for field in fields:
        if not field.get("required"):
            continue
        name = field["name"]
        value = inputs.get(name)
        if value is None or (isinstance(value, str) and not value.strip()):
            raise HTTPException(status_code=400, detail=f"缺少必填输入：{name}")


#: 这些节点的出口不确定（条件/多路分类/循环），其下游未必执行。
_BRANCH_NODE_TYPES = {"if_else", "classifier", "iteration"}
_REF_PATTERN = re.compile(r"\{\{#([^#{}]+)#\}\}")


def referenced_start_inputs(graph_dsl: dict[str, Any]) -> set[str]:
    """收集「必然执行」的节点对开始节点参数的引用。

    只统计从开始节点出发、不跨过分支节点就能走到的节点：仅在某个分支里用到的
    参数不参与必填校验，避免把「某条分支才需要」的可选参数误判成必填。
    """
    nodes = [n for n in (graph_dsl.get("nodes") or []) if isinstance(n, dict)]
    start = next((n for n in nodes if n.get("type") == "start"), None)
    if start is None:
        return set()
    start_id = str(start.get("id") or "")
    if not start_id:
        return set()

    by_id = {str(n.get("id")): n for n in nodes}
    adjacency: dict[str, list[str]] = {}
    for edge in graph_dsl.get("edges") or []:
        if not isinstance(edge, dict):
            continue
        source = str(edge.get("source") or "")
        target = str(edge.get("target") or "")
        if source and target:
            adjacency.setdefault(source, []).append(target)

    visited: set[str] = {start_id}
    stack = [start_id]
    names: set[str] = set()
    while stack:
        node_id = stack.pop()
        if node_id != start_id:
            node = by_id.get(node_id) or {}
            text = json.dumps(node.get("data") or {}, ensure_ascii=False)
            for ref in _REF_PATTERN.findall(text):
                owner, _, path = ref.partition(".")
                if owner == start_id and path:
                    names.add(path.split(".")[0])
            if str(node.get("type") or "") in _BRANCH_NODE_TYPES:
                continue
        for target in adjacency.get(node_id, []):
            if target not in visited:
                visited.add(target)
                stack.append(target)
    return names


def validate_referenced_inputs(
    fields: list[dict[str, Any]],
    inputs: dict[str, Any],
    referenced: set[str],
) -> None:
    """被必然执行路径引用的参数必须传值，否则运行时一定会报变量不存在。"""
    for field in fields:
        name = str(field.get("name") or "")
        if not name or name not in referenced:
            continue
        if field.get("required") or field.get("default") is not None:
            continue
        value = inputs.get(name)
        if value is None or value == [] or (
            isinstance(value, str) and not value.strip()
        ):
            raise HTTPException(status_code=400, detail=f"缺少必填输入：{name}")


def _stream_candidates_from_graph(
    graph_dsl: dict[str, Any],
) -> list[StreamCandidate]:
    """解析可能输出给用户的最终节点。

    ``is_result`` 是唯一判定依据；条件分支各自标记一个，运行时按实际执行分支
    自动选择，因此允许图里同时存在多个候选。
    """
    try:
        graph = parse_graph(graph_dsl, require_node_config=False)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=409, detail=f"应用工作流图不可用：{exc}") from exc

    return [
        StreamCandidate(
            id=node.id,
            title=str(getattr(node, "title", "") or node.id)[:128],
            stream=(node.data or {}).get("stream", True) is not False,
        )
        for node in graph.nodes.values()
        if node.type == "llm" and (node.data or {}).get("is_result") is True
    ]


def stream_nodes(db, app: WfWorkflowApp) -> list[dict[str, str]]:
    candidates = _stream_candidates_from_graph(_app_version_graph(db, app))
    return [
        {"id": item.id, "title": item.title}
        for item in candidates
        if item.stream
    ]


def _resolve_invoke_mode(
    graph_dsl: dict[str, Any],
    mode: str,
    stream_node_id: Optional[str],
) -> tuple[str, Optional[str], list[dict[str, str]]]:
    """返回 (运行模式, 固定节点, 全部候选节点)。"""
    if mode not in ("auto", "json", "stream"):
        raise HTTPException(status_code=400, detail="mode 只能是 auto、json 或 stream")

    candidates = _stream_candidates_from_graph(graph_dsl)
    streamable = [item for item in candidates if item.stream]
    streamable_ids = {item.id for item in streamable}
    candidates_payload = [
        {"id": item.id, "title": item.title} for item in candidates
    ]

    if stream_node_id:
        if stream_node_id not in streamable_ids:
            raise HTTPException(
                status_code=400,
                detail="stream_node_id 必须是开启「最终结果」和「流式输出」的 LLM 节点",
            )
        return "stream", stream_node_id, candidates_payload

    if mode == "json":
        return "json", None, candidates_payload

    if mode == "stream":
        if not streamable:
            raise HTTPException(
                status_code=400,
                detail=(
                    "工作流没有开启流式输出的最终结果节点"
                    "（需要 LLM 节点开启「最终结果」和「流式输出」）"
                ),
            )
        return "stream", None, candidates_payload

    # auto：有开启流式输出的最终节点就走 SSE，否则 JSON。
    if not streamable:
        return "json", None, candidates_payload
    return "stream", None, candidates_payload


def _invoke_total_bytes_limit() -> int:
    try:
        configured = int(getattr(settings, "WORKFLOW_INPUT_MAX_REQUEST_BYTES", 0) or 0)
    except (TypeError, ValueError):
        configured = 0
    return configured or assets.max_bytes_for_kind("document")


async def _store_invoke_files(
    db,
    *,
    app: WfWorkflowApp,
    fields: list[dict[str, Any]],
    file_parts: dict[str, list[Any]],
    execution_user_id: int,
) -> dict[str, Any]:
    file_fields = {
        field["name"]: field["type"]
        for field in fields
        if field.get("type") in _FILE_INPUT_TYPES
    }
    unknown = set(file_parts) - set(file_fields)
    if unknown:
        raise HTTPException(
            status_code=400,
            detail=f"未知的文件参数：{'、'.join(sorted(unknown))}",
        )

    merged: dict[str, Any] = {}
    total_bytes = 0
    total_limit = _invoke_total_bytes_limit()
    for name, parts in file_parts.items():
        if not parts:
            continue
        kind = file_fields[name]
        max_count = 10 if kind == "document" else 4
        if len(parts) > max_count:
            raise HTTPException(
                status_code=400,
                detail=f"文件参数 {name} 最多上传 {max_count} 个文件",
            )
        refs: list[str] = []
        for part in parts:
            max_bytes = assets.max_bytes_for_kind(kind)
            try:
                data = await part.read(max_bytes + 1)
            except Exception as exc:  # noqa: BLE001
                raise HTTPException(status_code=400, detail=f"读取文件 {name} 失败") from exc
            if len(data) > max_bytes:
                raise HTTPException(
                    status_code=413,
                    detail=f"文件超过上限 {max_bytes // 1024 // 1024}MB",
                )
            total_bytes += len(data)
            if total_bytes > total_limit:
                raise HTTPException(
                    status_code=413,
                    detail=f"本次上传文件总大小超过上限 {total_limit // 1024 // 1024}MB",
                )
            try:
                asset = assets.store_upload(
                    db,
                    tenant_id=int(app.tenant_id),
                    workflow_id=int(app.workflow_id),
                    uploader_id=int(execution_user_id),
                    kind=kind,
                    filename=part.filename or "file",
                    data=data,
                )
            except assets.InputAssetError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            except assets.InputAssetStorageError as exc:
                raise HTTPException(status_code=503, detail=str(exc)) from exc
            refs.append(assets.asset_ref(asset.id))
        merged[name] = refs[0] if len(refs) == 1 else refs
    return merged


async def prepare_public_invoke(
    db,
    *,
    token: str,
    inputs: dict[str, Any],
    file_parts: dict[str, list[Any]],
    mode: str = "auto",
    stream_node_id: Optional[str] = None,
    conversation_key: Optional[str] = None,
    exclude_turn_id: Optional[int] = None,
    record_uid: Optional[str] = None,
    replace_turn_id: Optional[int] = None,
    client_key: Optional[str] = None,
) -> InvokePlan:
    """校验应用、配额、输入与文件，并解析本次调用应是 JSON 还是 SSE。"""
    app = get_app_by_token(db, token)
    if not app.is_enabled:
        raise HTTPException(status_code=409, detail="应用已停用")
    _preflight_daily_quota(db, app)
    graph_dsl = _app_version_graph(db, app)
    fields = input_fields(db, app)
    execution_user_id = _execution_user_id(db, app)
    resolved_mode, target, stream_candidates = _resolve_invoke_mode(
        graph_dsl, mode, stream_node_id
    )

    clean_inputs = dict(inputs)
    file_fields = {
        field["name"]
        for field in fields
        if field.get("type") in _FILE_INPUT_TYPES
    }
    for name in file_fields:
        value = clean_inputs.get(name)
        if value not in (None, "", []):
            raise HTTPException(
                status_code=400,
                detail=f"文件参数 {name} 必须通过 multipart/form-data 上传，不能放在 inputs JSON 里",
            )
        clean_inputs.pop(name, None)

    if file_parts:
        clean_inputs.update(
            await _store_invoke_files(
                db,
                app=app,
                fields=fields,
                file_parts=file_parts,
                execution_user_id=execution_user_id,
            )
        )
    validate_inputs(fields, clean_inputs)
    validate_referenced_inputs(
        fields, clean_inputs, referenced_start_inputs(graph_dsl)
    )
    conversation_id = None
    history: list[dict[str, Any]] = []
    user_text = conversation_service.conversation_user_text(clean_inputs, fields)
    use_history = conversation_service.workflow_uses_history(graph_dsl)
    if conversation_key:
        # 会话在“有稳定 conversation 标识”时始终创建：即使没有 LLM 节点不读历史，
        # 轮次与对外记录（MaxKB 兼容层的 chat_record_id）也要落库。
        conversation = conversation_service.get_or_create_conversation(
            db,
            tenant_id=int(app.tenant_id),
            app_id=int(app.id),
            workflow_id=int(app.workflow_id),
            channel=conversation_service.CHANNEL_PUBLIC,
            external_key=conversation_service.make_external_key(
                conversation_service.CHANNEL_PUBLIC, app.id, conversation_key
            ),
        )
        conversation_id = int(conversation.id)
        if use_history:
            history = conversation_service.load_history(
                db, conversation_id, max_turns=conversation_service.history_turn_limit(),
                exclude_turn_id=exclude_turn_id,
            )
    return InvokePlan(
        tenant_id=int(app.tenant_id),
        workflow_id=int(app.workflow_id),
        version_id=int(app.version_id),
        app_id=int(app.id),
        user_id=execution_user_id,
        graph_dsl=graph_dsl,
        inputs=clean_inputs,
        mode=resolved_mode,
        stream_node_id=target,
        stream_candidates=stream_candidates,
        conversation_id=conversation_id,
        conversation_history=history,
        conversation_user_text=user_text,
        record_uid=record_uid,
        replace_turn_id=replace_turn_id,
        client_key=client_key,
        daily_run_limit=int(app.daily_run_limit or 0),
    )


def prepare_channel_invoke(
    db,
    *,
    channel: ChannelBinding,
    text: str,
    extra_inputs: Optional[dict[str, Any]] = None,
    stream_updates: bool = False,
    channel_label: str = "钉钉",
    trigger: str = "dingtalk",
    conversation_key: Optional[str] = None,
    conversation_channel: str = "app",
    conversation_user_text: Optional[str] = None,
    exclude_turn_id: Optional[int] = None,
) -> InvokePlan:
    """把渠道文本/图片/文件映射到应用固定版本的输入。"""
    if not channel.is_enabled:
        raise HTTPException(status_code=409, detail=f"{channel_label}接入已停用")
    app = get_app(db, channel.tenant_id, channel.app_id)
    if not app.is_enabled:
        raise HTTPException(status_code=409, detail="应用已停用")
    _preflight_daily_quota(db, app)
    graph_dsl = _app_version_graph(db, app)
    fields = input_fields(db, app)
    inputs = dict(extra_inputs or {})

    input_field = str(channel.input_field or "").strip()
    text_value = str(text or "").strip()
    if input_field:
        text_fields = {
            field["name"] for field in fields if field.get("type") == "string"
        }
        if input_field not in text_fields:
            raise HTTPException(
                status_code=409,
                detail=f"{channel_label}接入的文本输入参数 {input_field} 已不存在，请重新配置",
            )
        if text_value:
            inputs[input_field] = text_value

    image_field = str(channel.image_field or "").strip()
    if image_field:
        image_fields = {
            field["name"] for field in fields if field.get("type") == "image"
        }
        if image_field not in image_fields:
            raise HTTPException(
                status_code=409,
                detail=f"{channel_label}接入的图片输入参数 {image_field} 已不存在，请重新配置",
            )
    document_field = str(channel.document_field or "").strip()
    if document_field:
        document_fields = {
            field["name"] for field in fields if field.get("type") == "document"
        }
        if document_field not in document_fields:
            raise HTTPException(
                status_code=409,
                detail=f"{channel_label}接入的文件输入参数 {document_field} 已不存在，请重新配置",
            )
    if not input_field and not image_field and not document_field:
        raise HTTPException(
            status_code=409, detail=f"{channel_label}接入没有可用的输入映射，请重新配置"
        )

    mapped_fields = {
        name for name in (input_field, image_field, document_field) if name
    }
    missing_message = _channel_missing_input_message(
        fields, inputs, mapped_fields, channel_label=channel_label
    )
    if missing_message:
        raise HTTPException(status_code=400, detail=missing_message)

    candidates = _stream_candidates_from_graph(graph_dsl)
    streamable = [item for item in candidates if item.stream]
    stream_candidates = [
        {"id": item.id, "title": item.title} for item in candidates
    ]
    if stream_updates and streamable:
        resolved_mode = "stream"
        # 渠道 worker 在运行时按实际执行分支绑定，不固定节点。
        target = None
    else:
        resolved_mode = "json"
        target = None
    conversation_id = None
    history: list[dict[str, Any]] = []
    user_text = str(conversation_user_text or text_value or "").strip()
    use_history = conversation_service.workflow_uses_history(graph_dsl)
    if conversation_key and use_history:
        conversation = conversation_service.get_or_create_conversation(
            db,
            tenant_id=int(app.tenant_id),
            app_id=int(app.id),
            workflow_id=int(app.workflow_id),
            channel=conversation_channel,
            external_key=conversation_service.make_external_key(
                conversation_channel, channel.id, conversation_key
            ),
        )
        conversation_id = int(conversation.id)
        history = conversation_service.load_history(
            db, conversation_id, max_turns=conversation_service.history_turn_limit(),
            exclude_turn_id=exclude_turn_id,
        )
    return InvokePlan(
        tenant_id=int(app.tenant_id),
        workflow_id=int(app.workflow_id),
        version_id=int(app.version_id),
        app_id=int(app.id),
        user_id=_execution_user_id(db, app),
        graph_dsl=graph_dsl,
        inputs=inputs,
        mode=resolved_mode,
        stream_node_id=target,
        stream_candidates=stream_candidates,
        trigger=trigger,
        conversation_id=conversation_id,
        conversation_history=history,
        conversation_user_text=user_text,
        daily_run_limit=int(app.daily_run_limit or 0),
    )


def store_channel_media(
    db,
    *,
    channel: WfAppDingTalkChannel,
    kind: str,
    filename: str,
    data: bytes,
) -> str:
    """把钉钉媒体落到应用当前执行身份的输入资产，返回 asset://id。"""
    if kind not in assets.ASSET_KINDS:
        raise HTTPException(status_code=400, detail="媒体类型只能是 document 或 image")
    if not channel.is_enabled:
        raise HTTPException(status_code=409, detail="钉钉接入已停用")
    app = get_app(db, channel.tenant_id, channel.app_id)
    if not app.is_enabled:
        raise HTTPException(status_code=409, detail="应用已停用")
    user_id = _execution_user_id(db, app)
    try:
        asset = assets.store_upload(
            db,
            tenant_id=int(app.tenant_id),
            workflow_id=int(app.workflow_id),
            uploader_id=user_id,
            kind=kind,
            filename=filename,
            data=data,
        )
    except assets.InputAssetError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except assets.InputAssetStorageError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return assets.asset_ref(asset.id)


async def start_invoke_run(plan: InvokePlan) -> wf_runner.ActiveRun:
    # 长期记忆无开关：配置了 agent-engine 就召回，未配置/失败时返回空列表。
    long_memory = await memory_service.recall(
        plan.tenant_id,
        plan.user_id,
        memory_service.query_from_inputs(plan.inputs),
        task_id=f"workflow:{plan.workflow_id}",
    )
    try:
        return await wf_runner.start_run(
            graph_dsl=plan.graph_dsl,
            inputs=plan.inputs,
            tenant_id=plan.tenant_id,
            user_id=plan.user_id,
            workflow_id=plan.workflow_id,
            source="published",
            trigger=plan.trigger,
            workflow_version_id=plan.version_id,
            app_id=plan.app_id,
            stream=plan.mode == "stream",
            conversation_id=plan.conversation_id,
            conversation_history=plan.conversation_history,
            long_memory=long_memory,
            daily_run_limit=plan.daily_run_limit,
            client_key=plan.client_key,
        )
    except WorkflowDSLError as exc:
        raise HTTPException(status_code=400, detail=f"图 DSL 校验失败：{exc}") from exc
    except wf_runner.WorkflowRunLimitError as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    except wf_runner.AppDailyRunLimitError as exc:
        raise HTTPException(status_code=429, detail=_daily_quota_message(exc.limit)) from exc


async def start_invoke_run_queued(plan: InvokePlan):
    """把公开调用挂到待办表，返回一个「读 Redis 事件」的句柄。

    与 `start_invoke_run` 的区别：这里只建一条 queued 记录并入队，**不执行**。
    长期记忆召回、引擎启动、结果落库都搬到 runtime-worker 里，API 进程只负责
    接收请求和转发事件，所以不会被长任务占住。
    """
    from app.runtime import queue as run_queue
    from app.runtime.handle import RemoteRunHandle

    try:
        run_id = await wf_runner.create_queued_run(
            graph_dsl=plan.graph_dsl,
            inputs=plan.inputs,
            tenant_id=plan.tenant_id,
            user_id=plan.user_id,
            workflow_id=plan.workflow_id,
            source="published",
            trigger=plan.trigger,
            workflow_version_id=plan.version_id,
            app_id=plan.app_id,
            conversation_id=plan.conversation_id,
            daily_run_limit=plan.daily_run_limit,
            client_key=plan.client_key,
        )
    except WorkflowDSLError as exc:
        raise HTTPException(status_code=400, detail=f"图 DSL 校验失败：{exc}") from exc
    except wf_runner.WorkflowRunLimitError as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    except wf_runner.AppDailyRunLimitError as exc:
        raise HTTPException(status_code=429, detail=_daily_quota_message(exc.limit)) from exc
    try:
        await run_queue.enqueue(
            run_id=run_id,
            plan=dataclasses.asdict(plan),
            tenant_id=plan.tenant_id,
            app_id=plan.app_id,
        )
    except run_queue.QueueUnavailable:
        wf_runner.mark_run_failed(
            run_id, "RUNTIME_QUEUE_UNAVAILABLE", "运行队列不可用，请稍后重试"
        )
        raise
    return RemoteRunHandle(run_id)



def load_run_payload(
    db,
    *,
    tenant_id: int,
    workflow_id: int,
    app_id: int,
    run_id: int,
) -> dict[str, Any]:
    run = db.get(WfWorkflowRun, int(run_id))
    if (
        run is None
        or int(run.tenant_id) != int(tenant_id)
        or int(run.workflow_id) != int(workflow_id)
        or int(run.app_id or 0) != int(app_id)
    ):
        raise HTTPException(status_code=404, detail="运行记录不存在")
    payload = app_run_payload(run)
    # 公开结果里附带知识来源与思考过程：分享页/嵌入页可直接展示，第三方 API 也可用。
    # 附加信息读取失败不能影响运行结果本身。
    try:
        payload["knowledge_sources"] = load_run_knowledge_sources(
            db, tenant_id=int(tenant_id), app_id=int(app_id), run_id=int(run_id)
        )
    except Exception:  # noqa: BLE001
        payload["knowledge_sources"] = []
    try:
        payload["reasoning_content"] = load_run_reasoning(
            db, tenant_id=int(tenant_id), run_id=int(run_id)
        )
    except Exception:  # noqa: BLE001
        payload["reasoning_content"] = ""
    try:
        turn = db.scalar(
            select(WfAppConversationTurn).where(
                WfAppConversationTurn.tenant_id == int(tenant_id),
                WfAppConversationTurn.app_id == int(app_id),
                WfAppConversationTurn.run_id == int(run_id),
            )
        )
        if turn is not None:
            payload["record_id"] = str(turn.record_uid or turn.id)
    except Exception:  # noqa: BLE001
        pass
    try:
        app_row = db.get(WfWorkflowApp, int(app_id))
        payload["execution_steps"] = (
            load_run_execution_steps(db, tenant_id=int(tenant_id), run_id=int(run_id))
            if app_row is not None and bool(app_row.show_execution_detail)
            else []
        )
    except Exception:  # noqa: BLE001
        payload["execution_steps"] = []
    return payload


def load_run_execution_steps(
    db, *, tenant_id: int, run_id: int, limit: int = 50
) -> list[dict[str, Any]]:
    """执行的节点概览：只给标题/类型/状态/耗时，不含节点 ID、配置和输出。

    分享页的「执行详情」用这个渲染；内部排错仍走管理端的运行详情。
    """
    rows = db.execute(
        select(
            WfNodeExecution.title,
            WfNodeExecution.node_type,
            WfNodeExecution.status,
            WfNodeExecution.elapsed_time,
        )
        .where(
            WfNodeExecution.tenant_id == int(tenant_id),
            WfNodeExecution.run_id == int(run_id),
        )
        .order_by(WfNodeExecution.sequence, WfNodeExecution.id)
        .limit(max(1, int(limit)))
    ).all()
    steps: list[dict[str, Any]] = []
    for title, node_type, status, elapsed in rows:
        steps.append(
            {
                "title": str(title or node_type or ""),
                "node_type": str(node_type or ""),
                "status": str(status or ""),
                "elapsed_ms": int(round(float(elapsed or 0) * 1000)),
            }
        )
    return steps


def load_run_usage(
    db, *, tenant_id: int, run_id: int
) -> dict[str, int]:
    """汇总一次运行的 token（供 MaxKB 兼容层的 usage 字段）。"""
    row = db.execute(
        select(
            func.coalesce(func.sum(WfNodeExecution.prompt_tokens), 0),
            func.coalesce(func.sum(WfNodeExecution.completion_tokens), 0),
        ).where(
            WfNodeExecution.tenant_id == int(tenant_id),
            WfNodeExecution.run_id == int(run_id),
        )
    ).one()
    prompt = int(row[0] or 0)
    completion = int(row[1] or 0)
    return {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": prompt + completion,
    }


#: enjiu 节点类型 -> MaxKB 节点类型（响应/详情里的命名对齐）。
MAXKB_NODE_TYPES = {
    "start": "start-node",
    "end": "end-node",
    "llm": "ai-chat-node",
    "knowledge_retrieval": "search-knowledge-node",
    "code": "tool-lib-node",
    "answer": "reply-node",
    "if_else": "condition-node",
    "document_extractor": "document-extract-node",
    "iteration": "loop-node",
    "parameter_extractor": "parameter-extraction-node",
    "http_request": "http-node",
}

_EXEC_STATUS = {"succeeded": 200, "failed": 500, "stopped": 500, "skipped": 201, "running": 201}


def load_run_reasoning(db, *, tenant_id: int, run_id: int) -> str:
    """取本次运行的思考过程（MaxKB 的 reasoning_content 等价物）。"""
    rows = db.scalars(
        select(WfNodeExecution)
        .where(
            WfNodeExecution.tenant_id == int(tenant_id),
            WfNodeExecution.run_id == int(run_id),
            WfNodeExecution.status == "succeeded",
            WfNodeExecution.node_type.in_(("llm", "answer", "code", "end")),
        )
        .order_by(WfNodeExecution.sequence.desc())
        .limit(5)
    ).all()
    for row in rows:
        outputs = row.outputs if isinstance(row.outputs, dict) else {}
        reasoning = outputs.get("reasoning_content")
        if isinstance(reasoning, str) and reasoning.strip():
            return reasoning
    return ""


def load_run_record(
    db,
    *,
    tenant_id: int,
    app_id: int,
    turn,
    chat_id: str,
) -> dict[str, Any]:
    """把一轮问答组装成 MaxKB 历史记录结构（含知识来源与执行详情）。"""
    run = db.get(WfWorkflowRun, int(turn.run_id))
    if run is None or int(run.tenant_id) != int(tenant_id) or int(run.app_id or 0) != int(app_id):
        raise HTTPException(status_code=404, detail="运行记录不存在")
    record_uid = str(turn.record_uid or turn.id)
    execs = list(
        db.scalars(
            select(WfNodeExecution)
            .where(
                WfNodeExecution.tenant_id == int(tenant_id),
                WfNodeExecution.run_id == int(run.id),
            )
            .order_by(WfNodeExecution.sequence, WfNodeExecution.id)
        ).all()
    )
    usage = load_run_usage(db, tenant_id=tenant_id, run_id=run.id)

    paragraph_list: list[dict[str, Any]] = []
    kb_ids: set[Any] = set()
    for row in execs:
        if row.node_type != "knowledge_retrieval" or str(row.status or "") != "succeeded":
            continue
        outputs = row.outputs if isinstance(row.outputs, dict) else {}
        hits = outputs.get("results") if isinstance(outputs.get("results"), list) else []
        for index, hit in enumerate(hits):
            if not isinstance(hit, dict) or not str(hit.get("text") or "").strip():
                continue
            kb_id = hit.get("kb_id")
            if kb_id is not None:
                kb_ids.add(kb_id)
            paragraph_list.append({
                "id": f"{record_uid}:{row.node_id}:{index}",
                "title": str(hit.get("filename") or hit.get("title") or ""),
                "content": str(hit.get("text") or ""),
                "score": hit.get("score"),
                "knowledge_id": kb_id,
                "document_id": hit.get("document_id"),
                "document_name": str(hit.get("filename") or ""),
                "hit_handling_method": "directly_return",
                "directly_return": "",
                "is_hit_handling_method": False,
            })

    kb_names: dict[Any, str] = {}
    if kb_ids:
        from app.models.knowledge import KnowledgeBase

        kb_names = {
            kb.id: str(kb.name or "")
            for kb in db.scalars(select(KnowledgeBase).where(KnowledgeBase.id.in_(list(kb_ids)))).all()
        }
        for item in paragraph_list:
            if item.get("knowledge_id") in kb_names:
                item["knowledge_name"] = kb_names[item["knowledge_id"]]
    knowledge_list = [
        {"id": kb_id, "knowledge_name": kb_names.get(kb_id, ""), "knowledge_type": "base"}
        for kb_id in kb_ids
    ]

    execution_details = []
    for row in execs:
        details = {
            "name": row.title or row.node_id,
            "type": MAXKB_NODE_TYPES.get(row.node_type, row.node_type),
            "status": _EXEC_STATUS.get(str(row.status or ""), 201),
            "run_time": float(row.elapsed_time or 0),
            "index": int(row.sequence or 0),
            "message_tokens": int(row.prompt_tokens or 0),
            "answer_tokens": int(row.completion_tokens or 0),
            "enableException": False,
        }
        if str(row.status or "") == "failed":
            details["err_message"] = str(row.error_message or "")[:500]
        execution_details.append(details)

    index = int(
        db.scalar(
            select(func.count())
            .select_from(WfAppConversationTurn)
            .where(
                WfAppConversationTurn.conversation_id == int(turn.conversation_id),
                WfAppConversationTurn.id <= int(turn.id),
            )
        )
        or 1
    )
    answer_node = next(
        (row for row in reversed(execs) if str(row.status or "") == "succeeded" and row.node_type in ("llm", "answer", "code", "end")),
        None,
    )
    real_node_id = str(answer_node.node_id) if answer_node is not None else ""
    answer_text = str(turn.assistant_content or "")
    answer_outputs = answer_node.outputs if (answer_node is not None and isinstance(answer_node.outputs, dict)) else {}
    answer_reasoning = str(answer_outputs.get("reasoning_content") or "")
    if not answer_reasoning:
        # 结束节点本身不产出思考：回溯实际产出思考的 LLM 节点。
        for row in reversed(execs):
            outputs = row.outputs if isinstance(row.outputs, dict) else {}
            reasoning = outputs.get("reasoning_content")
            if isinstance(reasoning, str) and reasoning.strip():
                answer_reasoning = reasoning
                break
    return {
        "id": record_uid,
        "chat_id": str(chat_id),
        "vote_status": None,
        "vote_reason": None,
        "vote_other_content": None,
        "problem_text": str(turn.user_content or ""),
        "answer_text": answer_text,
        "message_tokens": usage["prompt_tokens"],
        "answer_tokens": usage["completion_tokens"],
        "const": None,
        "improve_paragraph_id_list": [],
        "run_time": float(run.elapsed_time or 0),
        "index": index,
        "answer_text_list": [{
            "view_type": MAXKB_NODE_TYPES.get((answer_node.node_type if answer_node else ""), "ai-chat-node"),
            "content": answer_text,
            "runtime_node_id": f"{record_uid}:{real_node_id}",
            "chat_record_id": record_uid,
            "child_node": {},
            "real_node_id": real_node_id,
            "reasoning_content": answer_reasoning,
        }],
        "create_time": turn.created_at.isoformat() if turn.created_at else "",
        "update_time": turn.created_at.isoformat() if turn.created_at else "",
        "padding_problem_text": None,
        "knowledge_list": knowledge_list,
        "paragraph_list": paragraph_list,
        "execution_details": execution_details,
    }


def load_run_knowledge_sources(
    db,
    *,
    tenant_id: int,
    app_id: int,
    run_id: int,
    limit: int = 20,
) -> list[dict[str, Any]]:
    """本次运行实际命中的知识片段，供公开 API/适配层返回“知识来源”。

    运行记录本身只存 outputs；知识命中在节点执行表里，按 run_id 取即可，
    不需要改引擎。
    """
    run = db.get(WfWorkflowRun, int(run_id))
    if run is None or int(run.tenant_id) != int(tenant_id) or int(run.app_id or 0) != int(app_id):
        raise HTTPException(status_code=404, detail="运行记录不存在")
    rows = db.scalars(
        select(WfNodeExecution)
        .where(
            WfNodeExecution.tenant_id == int(tenant_id),
            WfNodeExecution.run_id == int(run_id),
            WfNodeExecution.node_type == "knowledge_retrieval",
        )
        .order_by(WfNodeExecution.sequence, WfNodeExecution.id)
    ).all()
    sources: list[dict[str, Any]] = []
    for row in rows:
        if str(row.status or "") != "succeeded":
            continue
        outputs = row.outputs if isinstance(row.outputs, dict) else {}
        hits = outputs.get("results") if isinstance(outputs.get("results"), list) else []
        for hit in hits:
            if not isinstance(hit, dict):
                continue
            text = str(hit.get("text") or "").strip()
            if not text:
                continue
            sources.append({
                "node_id": row.node_id,
                "title": row.title or "",
                "kb_id": hit.get("kb_id"),
                "filename": str(hit.get("filename") or "")[:200],
                "score": hit.get("score"),
                "content": text[:1000],
            })
            if len(sources) >= max(1, int(limit)):
                return sources
    return sources


async def run_app(
    *,
    tenant_id: int,
    user_id: int,
    slug: str,
    inputs: dict[str, Any],
    conversation_id: Optional[str] = None,
) -> dict[str, Any]:
    with SessionLocal() as db:  # type: ignore[call-arg]
        app = get_app_by_slug(db, tenant_id, slug)
        if not app.is_enabled:
            raise HTTPException(status_code=409, detail="应用已停用")
        _preflight_daily_quota(db, app)
        graph_dsl = _app_version_graph(db, app)
        fields = input_fields(db, app)
        validate_inputs(fields, inputs)
        workflow_id = int(app.workflow_id)
        version_id = int(app.version_id)
        app_id = int(app.id)
        daily_run_limit = int(app.daily_run_limit or 0)
        user_text = conversation_service.conversation_user_text(inputs, fields)
        conversation_row_id = None
        history: list[dict[str, Any]] = []
        use_history = conversation_service.workflow_uses_history(graph_dsl)
        if use_history:
            external_key = conversation_service.make_external_key(
                conversation_service.CHANNEL_APP,
                app_id,
                user_id,
                conversation_id or "default",
            )
            conversation = conversation_service.get_or_create_conversation(
                db,
                tenant_id=int(tenant_id),
                app_id=app_id,
                workflow_id=workflow_id,
                channel=conversation_service.CHANNEL_APP,
                external_key=external_key,
                user_id=int(user_id),
            )
            conversation_row_id = int(conversation.id)
            history = conversation_service.load_history(
                db, conversation_row_id, max_turns=conversation_service.history_turn_limit()
            )

    try:
        long_memory = await memory_service.recall(
            tenant_id,
            user_id,
            memory_service.query_from_inputs(inputs),
            task_id=f"workflow:{workflow_id}",
        )
        handle = await wf_runner.start_run(
            graph_dsl=graph_dsl,
            inputs=inputs,
            tenant_id=int(tenant_id),
            user_id=int(user_id),
            workflow_id=workflow_id,
            source="published",
            trigger="app",
            workflow_version_id=version_id,
            app_id=app_id,
            stream=False,
            conversation_id=conversation_row_id,
            conversation_history=history,
            long_memory=long_memory,
            daily_run_limit=daily_run_limit,
        )
        await handle.finished.wait()
    except WorkflowDSLError as exc:
        raise HTTPException(status_code=400, detail=f"图 DSL 校验失败：{exc}") from exc
    except wf_runner.WorkflowRunLimitError as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    except wf_runner.AppDailyRunLimitError as exc:
        raise HTTPException(status_code=429, detail=_daily_quota_message(exc.limit)) from exc

    with SessionLocal() as db:  # type: ignore[call-arg]
        run = svc.get_run(db, tenant_id, workflow_id, handle.run_id)
        # 有会话写短期轮次；长期记忆无论有没有会话都沉淀（服务层未配置时自动跳过）。
        conversation_service.record_turn_for_run(
            db,
            conversation_id=conversation_row_id,
            run_id=handle.run_id,
            user_content=user_text,
            assistant_content=conversation_service.answer_text_from_outputs(
                run.outputs or {}
            ),
            status=run.status,
            memory_user_id=int(user_id),
            tenant_id=int(tenant_id),
            app_id=int(app_id),
            workflow_id=int(workflow_id),
            channel=conversation_service.CHANNEL_APP,
        )
        return {
            "run_id": int(run.id),
            "status": run.status,
            "outputs": run.outputs or {},
            "elapsed_time": float(run.elapsed_time or 0),
            "total_tokens": int(run.total_tokens or 0),
            "error_code": run.error_code,
            "error_message": run.error_message,
            "error_node_id": run.error_node_id,
            "created_at": run.created_at,
        }


def _token_hash(token: str) -> str:
    return hashlib.sha256(str(token).encode("utf-8")).hexdigest()


def issue_access_token(db, *, tenant_id: int, app_id: int) -> tuple[WfWorkflowApp, str]:
    """生成公开访问令牌；旧令牌立即失效。

    明文会随应用一起保存，管理员随时可以在「分享与接入」里再次查看
    （只走管理员接口；成员看不到）。

    应用停用时拒绝签发：`is_enabled` 是全局开关，不能靠生成令牌绕过。
    """
    app = get_app(db, tenant_id, app_id)
    if not app.is_enabled:
        raise HTTPException(status_code=409, detail="应用已停用，请先启用应用再生成访问令牌")
    token = secrets.token_urlsafe(32)
    app.access_token_hash = _token_hash(token)
    app.access_token_prefix = token[:10]
    app.access_token_plain = token
    app.access_mode = "token"
    db.commit()
    db.refresh(app)
    return app, token


def revoke_access_token(db, *, tenant_id: int, app_id: int) -> WfWorkflowApp:
    app = get_app(db, tenant_id, app_id)
    app.access_token_hash = None
    app.access_token_prefix = None
    app.access_token_plain = None
    app.access_mode = "tenant"
    db.commit()
    db.refresh(app)
    return app


def get_app_by_token(db, token: str) -> WfWorkflowApp:
    raw = str(token or "").strip()
    if not raw:
        raise HTTPException(status_code=404, detail="应用不存在")
    app = db.scalar(
        select(WfWorkflowApp).where(
            WfWorkflowApp.access_token_hash == _token_hash(raw),
            WfWorkflowApp.access_mode == "token",
        )
    )
    if app is None:
        raise HTTPException(status_code=404, detail="应用不存在")
    return app


def _execution_user_id(db, app: WfWorkflowApp) -> int:
    user_id = int(app.run_as_user_id or app.created_by)
    user = db.get(User, user_id)
    if (
        user is None
        or not user.is_active
        or int(user.tenant_id or 0) != int(app.tenant_id)
    ):
        raise HTTPException(status_code=409, detail="应用执行身份不可用，请联系管理员")
    return user_id


def app_run_payload(run: WfWorkflowRun) -> dict[str, Any]:
    return {
        "run_id": int(run.id),
        "status": run.status,
        "outputs": run.outputs or {},
        "elapsed_time": float(run.elapsed_time or 0),
        "total_tokens": int(run.total_tokens or 0),
        "error_code": run.error_code,
        "error_message": run.error_message,
        "error_node_id": run.error_node_id,
        "created_at": run.created_at,
    }


def store_app_input(
    db,
    *,
    tenant_id: int,
    user_id: int,
    slug: str,
    kind: str,
    filename: str,
    data: bytes,
):
    app = get_app_by_slug(db, tenant_id, slug)
    if not app.is_enabled:
        raise HTTPException(status_code=409, detail="应用已停用")
    try:
        return assets.store_upload(
            db,
            tenant_id=int(tenant_id),
            workflow_id=int(app.workflow_id),
            uploader_id=int(user_id),
            kind=kind,
            filename=filename,
            data=data,
        )
    except assets.InputAssetError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except assets.InputAssetStorageError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
