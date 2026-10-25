"""工作流发布应用：固定已发布版本，并提供独立的使用入口。

应用层不复制图执行逻辑：运行时仍然调用既有 runner，只是固定
`workflow_version_id` 和 `source=published`，并把返回收敛为最终结果。
"""
from __future__ import annotations

import copy
import hashlib
import secrets
from dataclasses import dataclass, field
from typing import Any, Optional, Protocol

from fastapi import HTTPException
from sqlalchemy import delete, select

from app.core.config import settings
from app.core.workflow_engine import WorkflowDSLError, parse_graph
from app.core.workflow_engine import runner as wf_runner
from app.db.session import SessionLocal
from app.models.dingtalk_channel import WfAppDingTalkChannel, WfDingTalkMessage
from app.models.feishu_channel import WfAppFeishuChannel, WfFeishuMessage
from app.models.user import User
from app.models.workflow import WfWorkflowRun, WfWorkflowVersion
from app.models.workflow_app import WfWorkflowApp
from app.services import workflow_input_service as assets
from app.services import workflow_conversation_service as conversation_service
from app.services import workflow_service as svc

_APP_INPUT_TYPES = {"string", "number", "object", "document", "image"}
_MANAGE_ROLES = {"owner", "admin"}
_FILE_INPUT_TYPES = {"document", "image"}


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
    #: 运行触发方式：API 用 api，钉钉通道用 dingtalk，飞书通道用 feishu。
    trigger: str = "api"
    #: 会话记忆：由应用/通道层加载后传入；不写入 run.inputs。
    conversation_id: Optional[int] = None
    conversation_history: list[dict[str, Any]] = field(default_factory=list)
    conversation_user_text: str = ""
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
    db.commit()
    db.refresh(app)
    return app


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


def _stream_nodes_from_graph(graph_dsl: dict[str, Any]) -> list[dict[str, str]]:
    """可做真流式输出的 LLM 节点：同时开启回复用户和流式生成。"""
    try:
        graph = parse_graph(graph_dsl, require_node_config=False)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=409, detail=f"应用工作流图不可用：{exc}") from exc
    nodes: list[dict[str, str]] = []
    for node in graph.nodes.values():
        if node.type != "llm":
            continue
        data = node.data or {}
        if data.get("reply_to_user") is True and data.get("stream", True) is not False:
            nodes.append(
                {
                    "id": node.id,
                    "title": str(getattr(node, "title", "") or node.id)[:128],
                }
            )
    return nodes


def stream_nodes(db, app: WfWorkflowApp) -> list[dict[str, str]]:
    return _stream_nodes_from_graph(_app_version_graph(db, app))


def _stream_node_ids(graph_dsl: dict[str, Any]) -> list[str]:
    return [item["id"] for item in _stream_nodes_from_graph(graph_dsl)]


def _resolve_invoke_mode(
    graph_dsl: dict[str, Any],
    mode: str,
    stream_node_id: Optional[str],
) -> tuple[str, Optional[str]]:
    if mode not in ("auto", "json", "stream"):
        raise HTTPException(status_code=400, detail="mode 只能是 auto、json 或 stream")
    eligible = _stream_node_ids(graph_dsl)
    if stream_node_id:
        if stream_node_id not in eligible:
            raise HTTPException(
                status_code=400,
                detail="stream_node_id 必须是同时开启「输出给最终用户」和「流式输出」的 LLM 节点",
            )
        return "stream", stream_node_id
    if mode == "json":
        return "json", None
    if mode == "stream":
        if not eligible:
            raise HTTPException(
                status_code=400,
                detail="工作流没有可流式输出的 LLM 节点（需要同时开启「输出给最终用户」和「流式输出」）",
            )
        if len(eligible) > 1:
            raise HTTPException(
                status_code=400,
                detail="工作流有多个可流式输出节点，请通过 stream_node_id 指定一个",
            )
        return "stream", eligible[0]
    # auto：只有一个明确目标才流式；多个目标时降级为 JSON，避免内容交错
    if len(eligible) == 1:
        return "stream", eligible[0]
    return "json", None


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
        max_count = 1 if kind == "document" else 4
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
) -> InvokePlan:
    """校验应用、配额、输入与文件，并解析本次调用应是 JSON 还是 SSE。"""
    app = get_app_by_token(db, token)
    if not app.is_enabled:
        raise HTTPException(status_code=409, detail="应用已停用")
    _preflight_daily_quota(db, app)
    graph_dsl = _app_version_graph(db, app)
    fields = input_fields(db, app)
    execution_user_id = _execution_user_id(db, app)
    resolved_mode, target = _resolve_invoke_mode(graph_dsl, mode, stream_node_id)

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
    conversation_id = None
    history: list[dict[str, Any]] = []
    user_text = conversation_service.conversation_user_text(clean_inputs, fields)
    turn_limit = conversation_service.conversation_turn_limit(graph_dsl)
    if conversation_key and turn_limit is not None:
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
        history = conversation_service.load_history(
            db, conversation_id, max_turns=turn_limit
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
        conversation_id=conversation_id,
        conversation_history=history,
        conversation_user_text=user_text,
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

    eligible = _stream_node_ids(graph_dsl)
    target = eligible[0] if (stream_updates and eligible) else None
    conversation_id = None
    history: list[dict[str, Any]] = []
    user_text = str(conversation_user_text or text_value or "").strip()
    turn_limit = conversation_service.conversation_turn_limit(graph_dsl)
    if conversation_key and turn_limit is not None:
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
            db, conversation_id, max_turns=turn_limit
        )
    return InvokePlan(
        tenant_id=int(app.tenant_id),
        workflow_id=int(app.workflow_id),
        version_id=int(app.version_id),
        app_id=int(app.id),
        user_id=_execution_user_id(db, app),
        graph_dsl=graph_dsl,
        inputs=inputs,
        mode="stream" if target else "json",
        stream_node_id=target,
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
            daily_run_limit=plan.daily_run_limit,
        )
    except WorkflowDSLError as exc:
        raise HTTPException(status_code=400, detail=f"图 DSL 校验失败：{exc}") from exc
    except wf_runner.WorkflowRunLimitError as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    except wf_runner.AppDailyRunLimitError as exc:
        raise HTTPException(status_code=429, detail=_daily_quota_message(exc.limit)) from exc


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
    return app_run_payload(run)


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
        turn_limit = conversation_service.conversation_turn_limit(graph_dsl)
        if turn_limit is not None:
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
                db, conversation_row_id, max_turns=turn_limit
            )

    try:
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
        if conversation_row_id:
            conversation_service.record_turn_for_run(
                db,
                conversation_id=conversation_row_id,
                run_id=handle.run_id,
                user_content=user_text,
                assistant_content=conversation_service.answer_text_from_outputs(
                    run.outputs or {}
                ),
                status=run.status,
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
