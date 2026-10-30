"""工作流应用的会话记忆：会话键、历史加载、轮次回写。"""
from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime
from typing import Any, Optional

from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError

from app.core.config import settings
from app.core.workflow_engine import parse_graph
from app.models.workflow_conversation import (
    CONVERSATION_STATUS_ACTIVE,
    TURN_STATUS_SUCCEEDED,
    WfAppConversation,
    WfAppConversationTurn,
)

CHANNEL_APP = "app"
CHANNEL_PUBLIC = "public"
CHANNEL_DINGTALK = "dingtalk"
CHANNEL_FEISHU = "feishu"

_REPLY_KEYS = ("answer", "reply", "result", "content", "text", "output", "message")
_MAX_USER_CHARS = 8000
_MAX_ASSISTANT_CHARS = 16000


def _clip(text: Any, limit: int) -> str:
    value = str(text or "")
    if len(value) <= limit:
        return value
    suffix = "\n\n（内容过长，已截断）"
    return value[: max(0, limit - len(suffix))] + suffix


def make_external_key(*parts: Any) -> str:
    """把渠道/用户/话题等外部标识哈希成一个稳定的会话键。"""
    raw = "\0".join(str(part or "") for part in parts)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def workflow_uses_history(graph_dsl: dict[str, Any]) -> bool:
    """工作流是否需要短期会话：总开关打开且至少有一个 LLM 节点。

    不再看节点级开关：LLM 节点默认都会读取最近几轮历史。
    """
    if not settings.WORKFLOW_LLM_HISTORY_ENABLED:
        return False
    try:
        graph = parse_graph(graph_dsl, require_node_config=False)
    except Exception:  # noqa: BLE001 - 图不可用时按“不启用”处理
        return False
    return any(node.type == "llm" for node in graph.nodes.values())


def history_turn_limit() -> int:
    """全局短期历史轮数（一轮 = 用户 + 助手）；节点不再单独配置。"""
    try:
        turns = int(settings.WORKFLOW_LLM_HISTORY_TURNS or 6)
    except (TypeError, ValueError):
        turns = 6
    return max(1, min(turns, 20))


def get_or_create_conversation(
    db,
    *,
    tenant_id: int,
    app_id: int,
    workflow_id: int,
    channel: str,
    external_key: str,
    user_id: Optional[int] = None,
):
    stmt = select(WfAppConversation).where(
        WfAppConversation.tenant_id == int(tenant_id),
        WfAppConversation.app_id == int(app_id),
        WfAppConversation.channel == str(channel),
        WfAppConversation.external_key == str(external_key),
    )
    conversation = db.scalar(stmt)
    if conversation is not None:
        if user_id is not None and conversation.user_id is None:
            conversation.user_id = int(user_id)
            db.commit()
        return conversation

    conversation = WfAppConversation(
        tenant_id=int(tenant_id),
        app_id=int(app_id),
        workflow_id=int(workflow_id),
        channel=str(channel),
        external_key=str(external_key),
        user_id=int(user_id) if user_id is not None else None,
        status=CONVERSATION_STATUS_ACTIVE,
    )
    db.add(conversation)
    try:
        db.commit()
    except IntegrityError:
        # 并发创建同一个会话时，回滚后复用已存在的那一行。
        db.rollback()
        conversation = db.scalar(stmt)
        if conversation is None:
            raise
    db.refresh(conversation)
    return conversation


def load_history(
    db,
    conversation_id: int,
    *,
    max_turns: Optional[int] = None,
    max_chars: Optional[int] = None,
    exclude_turn_id: Optional[int] = None,
) -> list[dict[str, str]]:
    """加载最近 N 轮成功问答，按时间正序返回 messages。

    exclude_turn_id 用于 re_chat：被重跑的旧轮次不进入历史。
    """
    if not settings.WORKFLOW_LLM_HISTORY_ENABLED or not conversation_id:
        return []

    turn_limit = max(1, int(max_turns or settings.WORKFLOW_LLM_HISTORY_TURNS or 6))
    char_limit = max(200, int(max_chars or settings.WORKFLOW_LLM_HISTORY_MAX_CHARS or 8000))
    stmt = (
        select(WfAppConversationTurn)
        .where(
            WfAppConversationTurn.conversation_id == int(conversation_id),
            WfAppConversationTurn.status == TURN_STATUS_SUCCEEDED,
        )
        .order_by(WfAppConversationTurn.id.desc())
        .limit(turn_limit)
    )
    if exclude_turn_id is not None:
        stmt = stmt.where(WfAppConversationTurn.id != int(exclude_turn_id))
    rows = list(db.scalars(stmt).all())
    if not rows:
        return []

    selected: list[list[dict[str, str]]] = []
    used_chars = 0
    for row in rows:  # 从新到旧
        user_content = str(row.user_content or "").strip()
        assistant_content = str(row.assistant_content or "").strip()
        if not user_content or not assistant_content:
            continue
        pair = [
            {"role": "user", "content": user_content},
            {"role": "assistant", "content": assistant_content},
        ]
        cost = len(user_content) + len(assistant_content)
        if not selected and cost > char_limit:
            # 最新一轮就超预算：截断后仍提供一段上下文。
            per = max(1, char_limit // 2 - 10)
            pair = [
                {"role": "user", "content": _clip(user_content, per)},
                {"role": "assistant", "content": _clip(assistant_content, per)},
            ]
            selected.append(pair)
            break
        if selected and used_chars + cost > char_limit:
            break
        selected.append(pair)
        used_chars += cost

    selected.reverse()
    return [message for pair in selected for message in pair]


def _conversation_user_text(inputs: dict[str, Any], fields: list[dict[str, Any]]) -> str:
    string_fields = [
        field
        for field in fields
        if field.get("type") == "string" and inputs.get(field["name"]) not in (None, "")
    ]
    parts: list[str] = []
    for field in fields:
        name = str(field.get("name") or "")
        value = inputs.get(name)
        if value in (None, "", []):
            continue
        field_type = field.get("type")
        if field_type == "string":
            text = str(value).strip()
            if not text:
                continue
            parts.append(text if len(string_fields) == 1 else f"{name}: {text}")
        elif field_type == "number":
            parts.append(f"{name}: {value}")
        elif field_type == "image":
            parts.append("[图片]")
        elif field_type == "document":
            parts.append("[文件]")
        else:
            parts.append(f"{name}: {json.dumps(value, ensure_ascii=False)}")
    return _clip("\n".join(parts), 2000)


def conversation_user_text(inputs: dict[str, Any], fields: list[dict[str, Any]]) -> str:
    """把应用输入投影成一段可写入历史的用户内容。"""
    return _conversation_user_text(inputs, fields)


def answer_text_from_outputs(outputs: Any) -> str:
    """从结束节点输出里提取可写入历史的最终回答。"""
    if not outputs:
        return ""
    if not isinstance(outputs, dict):
        return _clip(outputs, _MAX_ASSISTANT_CHARS)
    value: Any = None
    for key in _REPLY_KEYS:
        if key in outputs and outputs[key] not in (None, ""):
            value = outputs[key]
            break
    if value is None:
        if len(outputs) == 1:
            value = next(iter(outputs.values()))
        else:
            value = outputs
    if isinstance(value, (dict, list)):
        text = json.dumps(value, ensure_ascii=False, indent=2)
    else:
        text = str(value)
    return _clip(text, _MAX_ASSISTANT_CHARS)


def get_turn_by_record_id(
    db, *, tenant_id: int, app_id: int, record_id: str
) -> Optional[WfAppConversationTurn]:
    """按对外 record_uid 定位轮次；也接受历史数据的自增 id（兼容旧记录）。"""
    raw = str(record_id or "").strip()
    if not raw:
        return None
    stmt = select(WfAppConversationTurn).where(
        WfAppConversationTurn.tenant_id == int(tenant_id),
        WfAppConversationTurn.app_id == int(app_id),
    )
    if raw.isdigit():
        by_id = db.scalar(stmt.where(WfAppConversationTurn.id == int(raw)))
        if by_id is not None:
            return by_id
    return db.scalar(stmt.where(WfAppConversationTurn.record_uid == raw))


def record_turn_for_run(
    db,
    *,
    conversation_id: Optional[int],
    run_id: int,
    user_content: str,
    assistant_content: str,
    status: str = TURN_STATUS_SUCCEEDED,
    memory_user_id: Optional[int] = None,
    tenant_id: Optional[int] = None,
    app_id: Optional[int] = None,
    workflow_id: Optional[int] = None,
    channel: str = "",
    record_uid: Optional[str] = None,
    replace_turn_id: Optional[int] = None,
) -> Optional[WfAppConversationTurn]:
    """写一轮问答：有会话则写短期轮次；长期记忆始终按 run_id 幂等沉淀。

    replace_turn_id（re_chat）：覆盖旧轮次而不是新增，对外 record_uid 不变。
    长期记忆不因替换而跳过 —— re_chat 重跑仍按 run_id 再次沉淀。
    """
    if not run_id:
        return None
    user_text = _clip(user_content, _MAX_USER_CHARS).strip()
    assistant_text = _clip(assistant_content, _MAX_ASSISTANT_CHARS).strip()
    if not user_text and not assistant_text:
        return None

    turn: Optional[WfAppConversationTurn] = None
    conversation = (
        db.get(WfAppConversation, int(conversation_id)) if conversation_id else None
    )
    if conversation is not None:
        if replace_turn_id:
            turn = db.get(WfAppConversationTurn, int(replace_turn_id))
            if turn is None or int(turn.conversation_id) != int(conversation.id):
                turn = None
        if turn is not None:
            if str(status or TURN_STATUS_SUCCEEDED) != TURN_STATUS_SUCCEEDED:
                # re_chat 重跑失败：保留旧轮次与旧答案，不做覆盖。
                return turn
            turn.run_id = int(run_id)
            if not turn.record_uid:
                turn.record_uid = str(record_uid or uuid.uuid4())
            turn.user_content = user_text
            turn.assistant_content = assistant_text
            turn.status = str(status or TURN_STATUS_SUCCEEDED)
        else:
            turn = WfAppConversationTurn(
                tenant_id=int(conversation.tenant_id),
                app_id=int(conversation.app_id),
                conversation_id=int(conversation.id),
                run_id=int(run_id),
                record_uid=str(record_uid or uuid.uuid4()),
                user_content=user_text,
                assistant_content=assistant_text,
                status=str(status or TURN_STATUS_SUCCEEDED),
            )
            db.add(turn)
        conversation.last_message_at = datetime.now()
        try:
            db.commit()
        except IntegrityError:
            # 同一次运行已经写过（重投/重试），短记忆与长记忆都视为已处理。
            db.rollback()
            return None
        db.refresh(turn)
        ctx_tenant = int(conversation.tenant_id)
        ctx_app = int(conversation.app_id)
        ctx_workflow = int(conversation.workflow_id)
        ctx_channel = conversation.channel
        owner = int(memory_user_id) if memory_user_id is not None else conversation.user_id
    else:
        ctx_tenant = tenant_id
        ctx_app = app_id
        ctx_workflow = workflow_id
        ctx_channel = channel
        owner = int(memory_user_id) if memory_user_id is not None else None

    # 长期记忆只在成功轮次沉淀；失败轮次只保留短期记录（历史加载也只看 succeeded）。
    if str(status or TURN_STATUS_SUCCEEDED) != TURN_STATUS_SUCCEEDED:
        return turn
    if ctx_tenant is None or ctx_workflow is None or not user_text:
        return turn
    from app.services import workflow_memory_service as memory_service

    memory_service.schedule_turn_capture(
        ctx_tenant,
        owner,
        user_text=user_text,
        assistant_text=assistant_text,
        task_id=f"workflow:{int(ctx_workflow)}",
        app_id=ctx_app,
        workflow_id=int(ctx_workflow),
        run_id=run_id,
        channel=ctx_channel,
    )
    return turn


def cleanup_app_conversations(db, *, tenant_id: int, app_id: int) -> None:
    conversation_ids = list(
        db.scalars(
            select(WfAppConversation.id).where(
                WfAppConversation.tenant_id == int(tenant_id),
                WfAppConversation.app_id == int(app_id),
            )
        ).all()
    )
    if not conversation_ids:
        return
    db.execute(
        delete(WfAppConversationTurn).where(
            WfAppConversationTurn.conversation_id.in_(conversation_ids)
        )
    )
    db.execute(
        delete(WfAppConversation).where(WfAppConversation.id.in_(conversation_ids))
    )
