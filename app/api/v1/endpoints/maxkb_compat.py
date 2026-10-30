"""MaxKB 对话 API 兼容适配层（v2 协议）。

只做协议翻译：MaxKB 的 open/profile/chat_message/historical_conversation ->
enjiu-mind 的公开应用运行与会话记录。不复制工作流执行逻辑，也不改变原生公开 API。

对齐 MaxKB v2 的开源实现：
- 非流式接口统一返回 {code, message, data} 包络；
- 流式为 data: {...} 帧，字段含 operate/node_id/up_node_id_list/usage 等；
- 知识来源通过 historical_conversation 记录接口返回（knowledge_list/paragraph_list）；
- re_chat 复用同一 chat_record_id（record_uid）覆盖旧轮次。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
import uuid
from typing import Annotated, Any, AsyncIterator, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.datastructures import UploadFile as StarletteUploadFile

from app.api.deps import get_db
from app.api.v1.endpoints.workflow_app_public import (
    _MAX_STREAM_SECONDS,
    _SSE_HEADERS,
    _TERMINAL_EVENTS,
    _drain_events,
    _load_payload,
    _on_record_done,
    _record_conversation_turn,
)
from app.core import request_limits
from app.models.workflow import WfNodeExecution
from app.models.workflow_conversation import WfAppConversation, WfAppConversationTurn
from app.services import workflow_app_service as app_service
from app.services import workflow_conversation_service as conversation_service
from app.services.answer_stream import AnswerStreamSelector

router = APIRouter(prefix="/chat/api", tags=["MaxKB 兼容"])
DbDep = Annotated[Session, Depends(get_db)]

_MAX_CHAT_ID_CHARS = 128
_TRUTHY = {"1", "true", "yes", "on"}
_RESERVED_FORM_KEYS = {
    "message", "stream", "re_chat", "chat_record_id", "node_id",
    "runtime_node_id", "node_data", "form_data", "image_list",
    "document_list", "audio_list", "other_list", "child_node",
}


class CompatError(Exception):
    """MaxKB 风格业务错误：HTTP 200 + {code, message, data: null}。"""

    def __init__(self, message: str, code: int = 500):
        self.message = message
        self.code = code


def _ok(data: Any) -> dict[str, Any]:
    return {"code": 200, "message": "Success", "data": data}


def _error(detail: Any, code: int = 500) -> JSONResponse:
    message = str(detail) if not isinstance(detail, str) else detail
    return JSONResponse(
        status_code=200, content={"code": code, "message": message, "data": None}
    )


def _token_of(request: Request) -> str:
    raw = str(request.headers.get("authorization") or "").strip()
    if raw.lower().startswith("bearer "):
        return raw[7:].strip()
    return str(request.headers.get("x-api-key") or "").strip()


def _require_app(db: Session, request: Request):
    token = _token_of(request)
    if not token:
        raise CompatError("invalid or missing api key")
    try:
        app = app_service.get_app_by_token(db, token)
    except HTTPException as exc:
        raise CompatError("invalid or missing api key") from exc
    if not app.is_enabled:
        raise CompatError("application disabled")
    return app, token


def _fields(db: Session, app) -> list[dict[str, Any]]:
    try:
        return app_service.input_fields(db, app)
    except HTTPException as exc:
        raise CompatError(str(exc.detail)) from exc
    except Exception as exc:  # noqa: BLE001
        raise CompatError(f"application workflow unavailable: {exc}") from exc


def _primary_field(fields: list[dict[str, Any]]) -> str:
    names = {str(field.get("name") or ""): field for field in fields}
    for candidate in ("question", "q"):
        if candidate in names and names[candidate].get("type") == "string":
            return candidate
    for field in fields:
        if field.get("type") == "string":
            return str(field["name"])
    raise CompatError("应用没有可用于 message 的文本输入字段")


def _default_inputs(fields: list[dict[str, Any]], values: dict[str, Any]) -> dict[str, Any]:
    names = {str(field.get("name") or "") for field in fields}
    result = {
        str(key): value
        for key, value in (values or {}).items()
        if str(key) in names
    }
    for field in fields:
        name = str(field.get("name") or "")
        if name and name not in result and field.get("default") not in (None, ""):
            result[name] = field["default"]
    return result


def _map_form_data(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            value = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise CompatError("form_data 不是合法的 JSON") from exc
        if not isinstance(value, dict):
            raise CompatError("form_data 必须是 JSON 对象")
        return value
    return {}


def _file_target(fields: list[dict[str, Any]], key: str) -> str:
    by_name = {str(field.get("name") or ""): field for field in fields}
    if key in by_name and by_name[key].get("type") in ("document", "image"):
        return key
    kind = "document" if key in ("document", "document_list", "other", "other_list") else (
        "image" if key in ("image", "image_list") else ""
    )
    if not kind:
        if key in ("audio", "audio_list"):
            raise CompatError("音频输入暂不支持")
        raise CompatError(f"未知的文件字段：{key}")
    for field in fields:
        if field.get("type") == kind:
            return str(field["name"])
    raise CompatError(f"应用没有声明 {kind} 输入字段")


def _map_files(fields: list[dict[str, Any]], raw_files: dict[str, list[Any]]) -> dict[str, list[Any]]:
    mapped: dict[str, list[Any]] = {}
    for key, parts in raw_files.items():
        if not parts:
            continue
        if key in ("audio", "audio_list"):
            raise CompatError("音频输入暂不支持")
        target = _file_target(fields, key)
        mapped.setdefault(target, []).extend(parts)
    return mapped


def _text_from_payload(payload: dict[str, Any]) -> str:
    outputs = payload.get("outputs") if isinstance(payload.get("outputs"), dict) else {}
    text = conversation_service.answer_text_from_outputs(outputs)
    if text:
        return text
    return json.dumps(outputs, ensure_ascii=False, default=str)


def _as_bool(value: Any) -> bool:
    if value is True:
        return True
    return str(value or "").strip().lower() in _TRUTHY


def _node_meta(plan) -> dict[str, tuple[str, str]]:
    return {
        str(node.get("id") or ""): (
            str(node.get("type") or ""),
            str(node.get("title") or node.get("id") or ""),
        )
        for node in (plan.graph_dsl or {}).get("nodes") or []
        if node.get("id")
    }


def _mb_type(node_type: str) -> str:
    return app_service.MAXKB_NODE_TYPES.get(node_type, node_type or "")


def _load_usage(plan, run_id: int) -> dict[str, int]:
    try:
        with app_service.SessionLocal() as db:  # type: ignore[call-arg]
            return app_service.load_run_usage(db, tenant_id=plan.tenant_id, run_id=int(run_id))
    except Exception:  # noqa: BLE001 - usage 是附加信息
        return {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}


def _load_answer_node(plan, run_id: int) -> tuple[str, str]:
    """最后一次成功执行的输出型节点（用于 answer_list/节点字段）。"""
    try:
        with app_service.SessionLocal() as db:  # type: ignore[call-arg]
            row = db.scalar(
                select(WfNodeExecution)
                .where(
                    WfNodeExecution.tenant_id == int(plan.tenant_id),
                    WfNodeExecution.run_id == int(run_id),
                    WfNodeExecution.status == "succeeded",
                    WfNodeExecution.node_type.in_(("llm", "answer", "code", "end")),
                )
                .order_by(WfNodeExecution.sequence.desc())
                .limit(1)
            )
            return (str(row.node_id), str(row.node_type)) if row is not None else ("", "")
    except Exception:  # noqa: BLE001
        return ("", "")


def _load_answer_reasoning(plan, run_id: int) -> str:
    try:
        with app_service.SessionLocal() as db:  # type: ignore[call-arg]
            return app_service.load_run_reasoning(
                db, tenant_id=plan.tenant_id, run_id=int(run_id)
            )
    except Exception:  # noqa: BLE001 - 附加信息失败不影响对话
        return ""


def _load_knowledge_sources(plan, run_id: int) -> list[dict[str, Any]]:
    """知识来源取自节点执行表；取不到时返回空列表，不影响对话结果。"""
    try:
        with app_service.SessionLocal() as session:  # type: ignore[call-arg]
            return app_service.load_run_knowledge_sources(
                session,
                tenant_id=plan.tenant_id,
                app_id=plan.app_id,
                run_id=int(run_id),
            )
    except Exception:  # noqa: BLE001 - 附加信息失败不应打断对话
        return []


def _conversation_of(db: Session, app, chat_id: str) -> Optional[WfAppConversation]:
    key = conversation_service.make_external_key(
        conversation_service.CHANNEL_PUBLIC, app.id, chat_id
    )
    return db.scalar(
        select(WfAppConversation).where(
            WfAppConversation.tenant_id == int(app.tenant_id),
            WfAppConversation.app_id == int(app.id),
            WfAppConversation.channel == conversation_service.CHANNEL_PUBLIC,
            WfAppConversation.external_key == key,
        )
    )


def _turns_of(db: Session, app, chat_id: str) -> list[WfAppConversationTurn]:
    conversation = _conversation_of(db, app, chat_id)
    if conversation is None:
        return []
    return list(
        db.scalars(
            select(WfAppConversationTurn)
            .where(WfAppConversationTurn.conversation_id == int(conversation.id))
            .order_by(WfAppConversationTurn.id.desc())
        ).all()
    )


def _find_turn(db: Session, app, chat_id: str, record_id: str) -> Optional[WfAppConversationTurn]:
    conversation = _conversation_of(db, app, chat_id)
    if conversation is None:
        return None
    turn = conversation_service.get_turn_by_record_id(
        db, tenant_id=int(app.tenant_id), app_id=int(app.id), record_id=record_id
    )
    if turn is None or int(turn.conversation_id) != int(conversation.id):
        return None
    return turn


async def _parse_request(
    request: Request,
) -> tuple[str, bool, dict[str, Any], dict[str, list[Any]], bool, Optional[str]]:
    content_type = (
        request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    )
    if content_type in ("multipart/form-data", "application/x-www-form-urlencoded"):
        try:
            form = await request.form()
        except Exception as exc:  # noqa: BLE001
            raise CompatError("无法解析表单请求") from exc
        message = str(form.get("message") or "").strip()
        # 与 MaxKB 一致：不传 stream 视为流式，显式传 false 才返回 JSON。
        stream = True if form.get("stream") is None else _as_bool(form.get("stream"))
        re_chat = _as_bool(form.get("re_chat"))
        record_id = str(form.get("chat_record_id") or "").strip() or None
        form_data = _map_form_data(form.get("form_data"))
        file_parts: dict[str, list[Any]] = {}
        for key, value in form.multi_items():
            if isinstance(value, StarletteUploadFile):
                file_parts.setdefault(str(key), []).append(value)
            elif key not in _RESERVED_FORM_KEYS and not str(key).startswith("_"):
                form_data.setdefault(str(key), value)
        return message, stream, form_data, file_parts, re_chat, record_id

    if content_type in ("", "application/json"):
        try:
            payload = await request.json()
        except Exception as exc:  # noqa: BLE001
            raise CompatError("请求体不是合法的 JSON") from exc
        if not isinstance(payload, dict):
            raise CompatError("请求体必须是 JSON 对象")
        message = str(payload.get("message") or "").strip()
        # 与 MaxKB 一致：不传 stream 视为流式，显式传 false 才返回 JSON。
        stream = True if payload.get("stream") is None else _as_bool(payload.get("stream"))
        re_chat = _as_bool(payload.get("re_chat"))
        record_id = str(payload.get("chat_record_id") or "").strip() or None
        form_data = _map_form_data(payload.get("form_data"))
        if payload.get("audio_list") or payload.get("audio"):
            raise CompatError("音频输入暂不支持")
        if payload.get("image_list") or payload.get("document_list") or payload.get("other_list"):
            raise CompatError(
                "文件请使用 multipart/form-data 上传（字段名 image_list/document_list/other_list）"
            )
        return message, stream, form_data, {}, re_chat, record_id

    raise CompatError("只支持 application/json 或 multipart/form-data")


async def _maxkb_stream(
    handle, plan, chat_id: str, record_uid: str, node_meta: dict, record_task: asyncio.Task
) -> AsyncIterator[str]:
    selector = AnswerStreamSelector(
        candidates=getattr(plan, "stream_candidates", None),
        fixed_node_id=plan.stream_node_id,
    )
    started = time.monotonic()
    emitted = False
    active_node_id: Optional[str] = None
    candidate_ids = {
        str(item.get("id")) for item in (plan.stream_candidates or []) if item.get("id")
    }

    def reasoning_allowed(node_id: str) -> bool:
        if plan.stream_node_id:
            return node_id == plan.stream_node_id
        return node_id in candidate_ids

    def frame(data: dict[str, Any]) -> str:
        return f"data: {json.dumps(data, ensure_ascii=False, default=str)}\n\n"

    def node_fields(node_id: Optional[str], *, node_is_end: bool, node_status: str = "SUCCESS") -> dict[str, Any]:
        node_id = node_id or ""
        node_type, title = node_meta.get(node_id, ("", ""))
        mb_type = _mb_type(node_type)
        return {
            "node_id": node_id,
            "up_node_id_list": [],
            "node_type": mb_type,
            "runtime_node_id": f"{record_uid}:{node_id}" if node_id else record_uid,
            "node_name": title,
            "view_type": mb_type,
            "child_node": {},
            "node_is_end": node_is_end,
            "real_node_id": node_id,
            "reasoning_content": "",
            "node_status": node_status,
        }

    # 降级流：调用方要了流式，但工作流的最终节点没有开启流式输出（plan.mode 回落为
    # json）。此时仍然返回合法 SSE：先给一帧“已开始”避免客户端空等，结束时由终态帧
    # 一次性带上完整答案。正常增量流的标记是 live。
    stream_mode = "live" if str(getattr(plan, "mode", "") or "") == "stream" else "final_only"
    if stream_mode == "final_only":
        yield frame({
            "chat_id": chat_id,
            "chat_record_id": record_uid,
            "operate": True,
            "content": "",
            "answer": "",
            "is_end": False,
            "usage": {"completion_tokens": 0, "prompt_tokens": 0, "total_tokens": 0},
            "run_id": handle.run_id,
            "stream_mode": stream_mode,
        })

    try:
        while True:
            if time.monotonic() - started > _MAX_STREAM_SECONDS:
                yield frame({
                    "chat_id": chat_id,
                    "chat_record_id": record_uid,
                    "operate": True,
                    "content": "",
                    "is_end": True,
                    "node_is_end": True,
                    "status": "failed",
                    "error": "stream timeout",
                })
                return
            try:
                event = await asyncio.wait_for(handle.queue.get(), timeout=15)
            except asyncio.TimeoutError:
                yield ": ping\n\n"
                continue
            if event.type == "reasoning":
                payload = event.payload or {}
                reason_node = str(payload.get("node_id") or "")
                reason_chunk = str(payload.get("chunk") or "")
                if reason_chunk and reasoning_allowed(reason_node):
                    data = {
                        "chat_id": chat_id,
                        "chat_record_id": record_uid,
                        "operate": True,
                        "content": "",
                        "answer": "",
                        "is_end": False,
                        "usage": {"completion_tokens": 0, "prompt_tokens": 0, "total_tokens": 0},
                        "run_id": handle.run_id,
                        **node_fields(reason_node, node_is_end=False),
                        "reasoning_content": reason_chunk,
                    }
                    yield frame(data)
                continue
            if event.type == "answer":
                accepted = selector.accept(event)
                if accepted is None:
                    continue
                node_id, chunk, _just_started = accepted
                active_node_id = node_id
                if chunk:
                    emitted = True
                    yield frame({
                        "chat_id": chat_id,
                        "chat_record_id": record_uid,
                        "operate": True,
                        "content": chunk,
                        "answer": chunk,
                        "is_end": False,
                        "usage": {"completion_tokens": 0, "prompt_tokens": 0, "total_tokens": 0},
                        "run_id": handle.run_id,
                        **node_fields(node_id, node_is_end=False),
                    })
            elif event.type in _TERMINAL_EVENTS:
                await handle.finished.wait()
                if record_task is not None:
                    await record_task
                payload = await asyncio.to_thread(_load_payload, plan, handle.run_id)
                status = str(payload.get("status") or "failed")
                final_text = (
                    _text_from_payload(payload)
                    if status == "succeeded" and not emitted
                    else ""
                )
                run_id = payload.get("run_id") or handle.run_id
                sources = await asyncio.to_thread(_load_knowledge_sources, plan, run_id)
                usage = await asyncio.to_thread(_load_usage, plan, run_id)
                final_node_id = active_node_id
                if not final_node_id:
                    final_node_id, _final_type = await asyncio.to_thread(_load_answer_node, plan, run_id)
                yield frame({
                    "chat_id": chat_id,
                    "chat_record_id": record_uid,
                    "operate": True,
                    "content": final_text,
                    "answer": final_text,
                    "is_end": True,
                    "status": status,
                    "usage": usage,
                    "run_id": run_id,
                    "stream_mode": stream_mode,
                    "outputs": payload.get("outputs") or {},
                    "knowledge_sources": sources,
                    "error": payload.get("error_message") or payload.get("error_code") or "",
                    **node_fields(
                        final_node_id,
                        node_is_end=True,
                        node_status="SUCCESS" if status == "succeeded" else "ERROR",
                    ),
                })
                return
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001
        yield frame({
            "chat_id": chat_id,
            "chat_record_id": record_uid,
            "operate": True,
            "content": "",
            "is_end": True,
            "status": "failed",
            "error": str(exc),
        })


def _answer_list_item(
    record_uid: str, content: str, node_id: str, node_type: str, reasoning: str = ""
) -> dict[str, Any]:
    return {
        "view_type": _mb_type(node_type) or "ai-chat-node",
        "content": content,
        "runtime_node_id": f"{record_uid}:{node_id}" if node_id else record_uid,
        "chat_record_id": record_uid,
        "child_node": {},
        "real_node_id": node_id,
        "reasoning_content": reasoning,
    }


def _chat_block(
    chat_id: str,
    record_uid: str,
    payload: dict[str, Any],
    sources: list[dict[str, Any]],
    usage: dict[str, int],
    answer_node: tuple[str, str],
    reasoning: str = "",
) -> dict[str, Any]:
    status = str(payload.get("status") or "failed")
    text = _text_from_payload(payload)
    node_id, node_type = answer_node
    data = {
        "chat_id": chat_id,
        "id": record_uid,
        "operate": True,
        "content": text,
        "is_end": True,
        "answer_list": [_answer_list_item(record_uid, text, node_id, node_type, reasoning)],
        "completion_tokens": usage["completion_tokens"],
        "prompt_tokens": usage["prompt_tokens"],
        # enjiu 扩展字段（增量，不影响 MaxKB 解析）
        "chat_record_id": record_uid,
        "answer": text,
        "status": status,
        "run_id": payload.get("run_id"),
        "outputs": payload.get("outputs") or {},
        "knowledge_sources": sources,
        "error": payload.get("error_message") or payload.get("error_code") or "",
    }
    return data


@router.get("/open")
def open_chat(request: Request, db: DbDep) -> dict:
    try:
        _require_app(db, request)
    except CompatError as exc:
        return _error(exc.message, exc.code)
    return _ok(str(uuid.uuid4()))


@router.get("/application/profile")
def application_profile(request: Request, db: DbDep) -> dict:
    try:
        app, _token = _require_app(db, request)
        fields = _fields(db, app)
    except CompatError as exc:
        return _error(exc.message, exc.code)
    has_document = any(field.get("type") == "document" for field in fields)
    has_image = any(field.get("type") == "image" for field in fields)
    input_list = [
        {
            "field": str(field.get("name") or ""),
            "label": str(field.get("description") or field.get("name") or ""),
            "required": bool(field.get("required")),
            "input_type": "TextInput",
            "default_value": field.get("default"),
        }
        for field in fields
    ]
    base_node = {
        "id": "base-node",
        "type": "base-node",
        "x": 0,
        "y": 0,
        "properties": {
            "stepName": "基本信息",
            "config": {
                "fields": [
                    {"label": item["label"], "value": item["field"]} for item in input_list
                ],
                "globalFields": [],
            },
            "user_input_field_list": input_list,
            "chat_input_field_list": input_list,
            "api_input_field_list": [
                {
                    "variable": item["field"],
                    "desc": item["label"],
                    "is_required": item["required"],
                    "default_value": item["default_value"],
                }
                for item in input_list
            ],
            "node_data": {
                "file_upload_enable": bool(has_document or has_image),
                "file_upload_setting": {
                    "document": has_document,
                    "image": has_image,
                    "maxFiles": 10,
                },
            },
        },
    }
    return _ok({
        "id": app.slug,
        "name": app.name,
        "desc": app.description,
        "prologue": "",
        "icon": app.icon,
        "type": "WORK_FLOW",
        "dialogue_number": conversation_service.history_turn_limit(),
        "problem_optimization": False,
        "stt_model_id": None,
        "tts_model_id": None,
        "stt_model_enable": False,
        "tts_model_enable": False,
        "tts_type": "",
        "tts_autoplay": False,
        "stt_autosend": False,
        "file_upload_enable": bool(has_document or has_image),
        "file_upload_setting": {
            "document": has_document,
            "image": has_image,
            "maxFiles": 10,
        },
        "work_flow": {"nodes": [base_node]},
        "show_source": True,
        "show_exec": True,
        "show_share": True,
        "language": "zh-CN",
        "avatar": None,
        "show_avatar": False,
        "float_icon": None,
        "draggable": True,
        "show_guide": False,
        "show_history": True,
        "disclaimer": False,
        "disclaimer_value": "",
        "custom_theme": {"theme_color": "", "header_font_color": ""},
        "user_avatar": None,
        "show_user_avatar": False,
        "float_location": {"x": {"type": "", "value": ""}, "y": {"type": "", "value": ""}},
        "chat_background": None,
        # enjiu 扩展字段（增量）
        "description": app.description,
        "input_fields": fields,
        "input_field_list": fields,
    })


@router.post("/chat_message/{chat_id}")
async def chat_message(chat_id: str, request: Request, db: DbDep):
    try:
        app, token = _require_app(db, request)
        chat_id = str(chat_id or "").strip()
        if not chat_id or len(chat_id) > _MAX_CHAT_ID_CHARS:
            raise CompatError("chat_id 不合法")
        fields = _fields(db, app)
        message, stream, form_data, raw_files, re_chat, chat_record_id = await _parse_request(request)
        if not message:
            raise CompatError("message 不能为空")

        record_uid = str(uuid.uuid4())
        exclude_turn_id: Optional[int] = None
        replace_turn_id: Optional[int] = None
        if re_chat or chat_record_id:
            if not chat_record_id:
                raise CompatError("Conversation record does not exist")
            turn = _find_turn(db, app, chat_id, chat_record_id)
            if turn is None:
                raise CompatError("Conversation record does not exist")
            record_uid = str(turn.record_uid or uuid.uuid4())
            exclude_turn_id = int(turn.id)
            replace_turn_id = int(turn.id)

        inputs = _default_inputs(fields, form_data)
        inputs[_primary_field(fields)] = message
        file_parts = _map_files(fields, raw_files)

        request_limits.enforce_rate_limit(
            f"wf:app-invoke:{app.id}", limiter=request_limits.get_run_limiter()
        )
        if file_parts:
            request_limits.enforce_rate_limit(
                f"wf:app-invoke-upload:{app.id}", limiter=request_limits.get_upload_limiter()
            )

        plan = await app_service.prepare_public_invoke(
            db,
            token=token,
            inputs=inputs,
            file_parts=file_parts,
            mode="auto" if stream else "json",
            conversation_key=chat_id,
            exclude_turn_id=exclude_turn_id,
            record_uid=record_uid,
            replace_turn_id=replace_turn_id,
        )
    except CompatError as exc:
        return _error(exc.message, exc.code)
    except HTTPException as exc:
        return _error(str(exc.detail))

    handle = await app_service.start_invoke_run(plan)
    record_task: asyncio.Task = asyncio.create_task(_record_conversation_turn(plan, handle))
    record_task.add_done_callback(_on_record_done)

    if not stream:
        drain = asyncio.create_task(_drain_events(handle))
        try:
            await handle.finished.wait()
        finally:
            drain.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await drain
        payload = await asyncio.to_thread(_load_payload, plan, handle.run_id)
        await record_task
        run_id = payload.get("run_id") or handle.run_id
        sources = await asyncio.to_thread(_load_knowledge_sources, plan, run_id)
        usage = await asyncio.to_thread(_load_usage, plan, run_id)
        answer_node = await asyncio.to_thread(_load_answer_node, plan, run_id)
        reasoning = await asyncio.to_thread(_load_answer_reasoning, plan, run_id)
        return _ok(_chat_block(chat_id, record_uid, payload, sources, usage, answer_node, reasoning))

    node_meta = _node_meta(plan)
    return StreamingResponse(
        _maxkb_stream(handle, plan, chat_id, record_uid, node_meta, record_task),
        media_type="text/event-stream",
        headers=_SSE_HEADERS,
    )


@router.get("/historical_conversation/{chat_id}/record/{record_id}")
def record_detail(chat_id: str, record_id: str, request: Request, db: DbDep):
    try:
        app, _token = _require_app(db, request)
        turn = _find_turn(db, app, str(chat_id or "").strip(), str(record_id or "").strip())
        if turn is None:
            raise CompatError("Conversation record does not exist")
        record = app_service.load_run_record(
            db, tenant_id=int(app.tenant_id), app_id=int(app.id),
            turn=turn, chat_id=str(chat_id).strip(),
        )
    except CompatError as exc:
        return _error(exc.message, exc.code)
    except HTTPException as exc:
        return _error(str(exc.detail), exc.status_code)
    return _ok(record)


@router.get("/historical_conversation_record/{chat_id}")
def record_list(
    chat_id: str,
    request: Request,
    db: DbDep,
    current_page: int = 1,
    page_size: int = 20,
):
    try:
        app, _token = _require_app(db, request)
        turns = _turns_of(db, app, str(chat_id or "").strip())
        total = len(turns)
        page = max(1, int(current_page))
        size = max(1, min(int(page_size), 100))
        start = (page - 1) * size
        records = [
            app_service.load_run_record(
                db, tenant_id=int(app.tenant_id), app_id=int(app.id),
                turn=turn, chat_id=str(chat_id).strip(),
            )
            for turn in turns[start : start + size]
        ]
    except CompatError as exc:
        return _error(exc.message, exc.code)
    except HTTPException as exc:
        return _error(str(exc.detail), exc.status_code)
    return _ok({"total": total, "records": records, "current": page, "size": size})


def _openai_error(
    message: str, status_code: int = 400, error_type: str = "invalid_request_error"
) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={
            "error": {
                "message": message,
                "type": error_type,
                "param": None,
                "code": None,
            }
        },
    )


def _openai_chunk(
    record_uid: str,
    chat_id: str,
    created: int,
    content: str,
    finish_reason: Optional[str],
    usage: Optional[dict[str, int]] = None,
    reasoning: str = "",
) -> str:
    usage = usage or {"completion_tokens": 0, "prompt_tokens": 0, "total_tokens": 0}
    payload = {
        "id": record_uid,
        "object": "chat.completion.chunk",
        "created": created,
        "model": "",
        "choices": [{
            "index": 0,
            "delta": {"content": content, "reasoning_content": reasoning, "chat_id": chat_id},
            "finish_reason": finish_reason,
        }],
        "usage": usage,
    }
    return f"data: {json.dumps(payload, ensure_ascii=False, default=str)}\n\n"


async def _openai_stream(
    handle, plan, chat_id: str, record_uid: str, record_task: asyncio.Task
) -> AsyncIterator[str]:
    selector = AnswerStreamSelector(
        candidates=getattr(plan, "stream_candidates", None),
        fixed_node_id=plan.stream_node_id,
    )
    started = time.monotonic()
    created = int(time.time())
    emitted = False
    candidate_ids = {
        str(item.get("id")) for item in (plan.stream_candidates or []) if item.get("id")
    }

    def reasoning_allowed(node_id: str) -> bool:
        if plan.stream_node_id:
            return node_id == plan.stream_node_id
        return node_id in candidate_ids

    # 降级流：调用方要了流式，但工作流没有开启流式输出的最终节点（plan.mode 回落为
    # json）。仍然返回合法 SSE，先给一个空增量块，结束时由终态块一次性带上完整内容。
    if str(getattr(plan, "mode", "") or "") != "stream":
        yield _openai_chunk(record_uid, chat_id, created, "", None)

    try:
        while True:
            if time.monotonic() - started > _MAX_STREAM_SECONDS:
                yield _openai_chunk(record_uid, chat_id, created, "Exception: stream timeout", "stop")
                return
            try:
                event = await asyncio.wait_for(handle.queue.get(), timeout=15)
            except asyncio.TimeoutError:
                yield ": ping\n\n"
                continue
            if event.type == "reasoning":
                payload = event.payload or {}
                reason_node = str(payload.get("node_id") or "")
                reason_chunk = str(payload.get("chunk") or "")
                if reason_chunk and reasoning_allowed(reason_node):
                    yield _openai_chunk(
                        record_uid, chat_id, created, "", None, reasoning=reason_chunk
                    )
                continue
            if event.type == "answer":
                accepted = selector.accept(event)
                if accepted is None:
                    continue
                _node_id, chunk, _just_started = accepted
                if chunk:
                    emitted = True
                    yield _openai_chunk(record_uid, chat_id, created, chunk, None)
            elif event.type in _TERMINAL_EVENTS:
                await handle.finished.wait()
                if record_task is not None:
                    await record_task
                payload = await asyncio.to_thread(_load_payload, plan, handle.run_id)
                status = str(payload.get("status") or "failed")
                usage = await asyncio.to_thread(
                    _load_usage, plan, payload.get("run_id") or handle.run_id
                )
                final_text = ""
                if status == "succeeded":
                    final_text = _text_from_payload(payload) if not emitted else ""
                else:
                    error = payload.get("error_message") or payload.get("error_code") or "run failed"
                    final_text = f"Exception: {error}" if not emitted else ""
                yield _openai_chunk(record_uid, chat_id, created, final_text, "stop", usage)
                return
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001
        yield _openai_chunk(record_uid, chat_id, created, f"Exception: {exc}", "stop")


async def _openai_completions(request: Request, db: Session):
    """OpenAI Chat Completions 兼容入口（对齐 MaxKB 的 /chat/api/{app_id}/chat/completions）。"""
    try:
        app, token = _require_app(db, request)
        try:
            payload = await request.json()
        except Exception as exc:  # noqa: BLE001
            raise CompatError("请求体不是合法的 JSON") from exc
        if not isinstance(payload, dict):
            raise CompatError("请求体必须是 JSON 对象")
        messages = payload.get("messages")
        if not isinstance(messages, list) or not messages:
            raise CompatError("messages 不能为空")
        last = messages[-1] if isinstance(messages[-1], dict) else {}
        content = last.get("content")
        if not isinstance(content, str) or not content.strip():
            raise CompatError("messages[-1].content 不能为空")
        if payload.get("image_list") or payload.get("document_list") or payload.get("audio_list") or payload.get("other_list"):
            raise CompatError("该接口只支持文本；文件请使用 /chat/api/chat_message 的 multipart 上传")
        chat_id = str(payload.get("chat_id") or "").strip() or str(uuid.uuid4())
        if len(chat_id) > _MAX_CHAT_ID_CHARS:
            raise CompatError("chat_id 不合法")
        stream = _as_bool(payload.get("stream"))
        form_data = _map_form_data(payload.get("form_data"))

        fields = _fields(db, app)
        inputs = _default_inputs(fields, form_data)
        inputs[_primary_field(fields)] = content.strip()
        record_uid = str(uuid.uuid4())

        request_limits.enforce_rate_limit(
            f"wf:app-invoke:{app.id}", limiter=request_limits.get_run_limiter()
        )
        plan = await app_service.prepare_public_invoke(
            db,
            token=token,
            inputs=inputs,
            file_parts={},
            mode="auto" if stream else "json",
            conversation_key=chat_id,
            record_uid=record_uid,
        )
    except CompatError as exc:
        return _openai_error(exc.message, 400)
    except HTTPException as exc:
        status_code = 429 if exc.status_code == 429 else 400
        return _openai_error(str(exc.detail), status_code)

    handle = await app_service.start_invoke_run(plan)
    record_task: asyncio.Task = asyncio.create_task(_record_conversation_turn(plan, handle))
    record_task.add_done_callback(_on_record_done)

    if stream:
        return StreamingResponse(
            _openai_stream(handle, plan, chat_id, record_uid, record_task),
            media_type="text/event-stream",
            headers=_SSE_HEADERS,
        )

    drain = asyncio.create_task(_drain_events(handle))
    try:
        await handle.finished.wait()
    finally:
        drain.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await drain
    payload = await asyncio.to_thread(_load_payload, plan, handle.run_id)
    await record_task
    run_id = payload.get("run_id") or handle.run_id
    usage = await asyncio.to_thread(_load_usage, plan, run_id)
    answer_node = await asyncio.to_thread(_load_answer_node, plan, run_id)
    reasoning = await asyncio.to_thread(_load_answer_reasoning, plan, run_id)
    status = str(payload.get("status") or "failed")
    text = _text_from_payload(payload) if status == "succeeded" else ""
    if status != "succeeded" and not text:
        error = payload.get("error_message") or payload.get("error_code") or "run failed"
        text = f"Exception: {error}"
    node_id, node_type = answer_node
    data = {
        "id": record_uid,
        "object": "chat.completion",
        "created": int(time.time()),
        "model": "",
        "choices": [{
            "index": 0,
            "finish_reason": "stop",
            "chat_id": chat_id,
            "answer_list": [_answer_list_item(record_uid, text, node_id, node_type, reasoning)],
            "message": {"role": "assistant", "content": text, "reasoning_content": reasoning},
        }],
        "usage": usage,
    }
    return JSONResponse(content=data)


@router.post("/chat/completions")
async def openai_completions(request: Request, db: DbDep):
    return await _openai_completions(request, db)


def _register_app_scoped_routes(api: APIRouter) -> None:
    """兼容 Base URL 带 app_id 的调用方式：app_id 仅占位，实际按 Bearer Key 定位应用。"""
    @api.get("/{app_id}/open")
    def open_chat_scoped(app_id: str, request: Request, db: DbDep) -> dict:
        return open_chat(request, db)

    @api.get("/{app_id}/application/profile")
    def profile_scoped(app_id: str, request: Request, db: DbDep) -> dict:
        return application_profile(request, db)

    @api.post("/{app_id}/chat_message/{chat_id}")
    async def chat_scoped(app_id: str, chat_id: str, request: Request, db: DbDep):
        return await chat_message(chat_id, request, db)

    @api.post("/{app_id}/chat/completions")
    async def openai_completions_scoped(app_id: str, request: Request, db: DbDep):
        return await _openai_completions(request, db)

    @api.get("/{app_id}/historical_conversation/{chat_id}/record/{record_id}")
    def record_scoped(app_id: str, chat_id: str, record_id: str, request: Request, db: DbDep):
        return record_detail(chat_id, record_id, request, db)

    @api.get("/{app_id}/historical_conversation_record/{chat_id}")
    def record_list_scoped(
        app_id: str, chat_id: str, request: Request, db: DbDep,
        current_page: int = 1, page_size: int = 20,
    ):
        return record_list(chat_id, request, db, current_page, page_size)


_register_app_scoped_routes(router)
