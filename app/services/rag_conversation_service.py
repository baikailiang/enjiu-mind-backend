"""RAG 会话与消息的服务层。

职责边界：会话归属、消息落库、历史读取、流式状态收尾、软删除与陈旧流对账。
检索与提示词组装仍在 `rag_chat_service`，本模块不碰 Milvus / LLM。
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Optional

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.rag_chat import (
    MESSAGE_ROLE_ASSISTANT,
    MESSAGE_ROLE_USER,
    MESSAGE_STATUS_COMPLETED,
    MESSAGE_STATUS_EMPTY,
    MESSAGE_STATUS_FAILED,
    MESSAGE_STATUS_STOPPED,
    MESSAGE_STATUS_STREAMING,
    RagConversation,
    RagMessage,
)
from app.services.permission_service import PermissionContext

log = logging.getLogger(__name__)

#: 可进入大模型历史的状态：完成、无命中兜底；stopped 由服务层额外判断内容是否为空
HISTORY_STATUSES = (
    MESSAGE_STATUS_COMPLETED,
    MESSAGE_STATUS_EMPTY,
    MESSAGE_STATUS_STOPPED,
)


class RagConversationError(Exception):
    """会话领域错误；endpoint 统一转成 HTTP 响应。"""

    status_code = 400


class RagConversationNotFound(RagConversationError):
    status_code = 404


class RagConversationBusy(RagConversationError):
    status_code = 409


class RagConversationDeleted(RagConversationError):
    status_code = 409


class RagConversationScopeMismatch(RagConversationError):
    status_code = 400


class RagRegenerateNotLatest(RagConversationError):
    status_code = 409


class DuplicateTurn(RagConversationError):
    """同一个 client_message_id 已经处理过；调用方返回 409 让前端拉取。"""

    status_code = 409

    def __init__(self, user_message_id: int, assistant_message_id: Optional[int]):
        self.user_message_id = user_message_id
        self.assistant_message_id = assistant_message_id
        super().__init__("该消息已提交，请刷新会话")


@dataclass
class HistoryTurn:
    user_message_id: int
    assistant_message_id: int
    user_content: str
    assistant_content: str
    status: str
    cited_indices: list[int]


@dataclass
class PreparedTurn:
    conversation: RagConversation
    user_message: RagMessage
    assistant_message: RagMessage
    history: list[HistoryTurn]
    is_new_conversation: bool


@dataclass
class RegeneratePlan:
    conversation: RagConversation
    user_message: RagMessage
    assistant_message: RagMessage
    history: list[HistoryTurn]
    #: 重新生成前的回答快照；新回答在首字前失败时恢复
    snapshot: dict[str, Any]


def _now() -> datetime:
    return datetime.now()


def _json_list(raw: Optional[str]) -> list[Any]:
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return []
    return data if isinstance(data, list) else []


def _title_from_query(query: str) -> str:
    title = " ".join((query or "").split())
    limit = max(1, settings.RAG_CHAT_TITLE_MAX_CHARS)
    return title[:limit] + ("…" if len(title) > limit else "")


def _owned_conditions(ctx: PermissionContext, conversation_id: int) -> list[Any]:
    return [
        RagConversation.id == conversation_id,
        RagConversation.tenant_id == ctx.tenant_id,
        RagConversation.owner_id == ctx.user_id,
        RagConversation.is_deleted.is_(False),
    ]


def get_owned_conversation(
    db: Session, conversation_id: int, ctx: PermissionContext
) -> Optional[RagConversation]:
    return db.scalar(select(RagConversation).where(*_owned_conditions(ctx, conversation_id)))


def find_by_client_id(
    db: Session, client_conversation_id: str, ctx: PermissionContext
) -> Optional[RagConversation]:
    """按前端幂等键查会话；不过滤 is_deleted，便于识别已删除会话。"""
    return db.scalar(
        select(RagConversation).where(
            RagConversation.tenant_id == ctx.tenant_id,
            RagConversation.owner_id == ctx.user_id,
            RagConversation.client_conversation_id == client_conversation_id,
        )
    )


def _lock_by_id(
    db: Session, conversation_id: int, ctx: PermissionContext
) -> Optional[RagConversation]:
    return db.scalar(
        select(RagConversation)
        .where(*_owned_conditions(ctx, conversation_id))
        .with_for_update()
    )


def _active_stream(
    db: Session, conversation_id: int, *, exclude_message_id: Optional[int] = None
) -> Optional[RagMessage]:
    conditions = [
        RagMessage.conversation_id == conversation_id,
        RagMessage.status == MESSAGE_STATUS_STREAMING,
    ]
    if exclude_message_id is not None:
        conditions.append(RagMessage.id != exclude_message_id)
    return db.scalar(select(RagMessage).where(*conditions).order_by(RagMessage.id.desc()))


def stop_active_streams(db: Session, conversation: RagConversation) -> int:
    """用户主动停止：把本会话残留的 streaming 消息收尾，并解绑旧引擎会话。

    客户端断开 SSE 时，服务端生成器不一定会及时收到 CancelledError；
    如果只在前端 abort，数据库里的 assistant 行会一直是 streaming，
    下一次发送就会被判成“会话正在生成”。这里由停止按钮显式兜底。
    """
    rows = db.scalars(
        select(RagMessage).where(
            RagMessage.conversation_id == conversation.id,
            RagMessage.status == MESSAGE_STATUS_STREAMING,
        )
    ).all()
    now = _now()
    for row in rows:
        row.status = MESSAGE_STATUS_STOPPED
        row.error_message = "用户已停止生成"
        row.updated_at = now
    # 旧引擎会话可能还在跑：清掉绑定，让下一轮用新 dsh 会话，避免继续被忙锁卡住。
    conversation.agent_session_id = None
    conversation.agent_engine_instance_id = None
    conversation.updated_at = now
    db.commit()
    if rows:
        log.info("用户停止生成：conversation_id=%s，收尾 %d 条", conversation.id, len(rows))
    return len(rows)


def reconcile_stale_streams(db: Session, conversation_id: Optional[int] = None) -> int:
    """把超过阈值仍停在 streaming 的行标记为失败。

    服务进程被杀、请求被代理吞掉时不会走 CancelledError，靠这里兜底。
    """
    cutoff = _now() - timedelta(minutes=max(1, settings.RAG_CHAT_STALE_STREAM_MINUTES))
    conditions = [
        RagMessage.status == MESSAGE_STATUS_STREAMING,
        func.coalesce(RagMessage.updated_at, RagMessage.created_at) < cutoff,
    ]
    if conversation_id is not None:
        conditions.append(RagMessage.conversation_id == conversation_id)
    rows = db.scalars(select(RagMessage).where(*conditions)).all()
    if not rows:
        return 0
    for row in rows:
        row.status = MESSAGE_STATUS_FAILED
        row.error_message = "生成中断，请重新生成"
    db.commit()
    log.info("RAG 陈旧流对账：%d 条消息标记为失败", len(rows))
    return len(rows)


def list_conversations(
    db: Session, ctx: PermissionContext, *, page: int, page_size: int
) -> tuple[list[RagConversation], int]:
    reconcile_stale_streams(db)
    conditions = [
        RagConversation.tenant_id == ctx.tenant_id,
        RagConversation.owner_id == ctx.user_id,
        RagConversation.is_deleted.is_(False),
    ]
    total = db.scalar(
        select(func.count()).select_from(RagConversation).where(*conditions)
    ) or 0
    rows = db.scalars(
        select(RagConversation)
        .where(*conditions)
        .order_by(
            func.coalesce(RagConversation.last_message_at, RagConversation.created_at).desc(),
            RagConversation.id.desc(),
        )
        .offset((page - 1) * page_size)
        .limit(page_size)
    ).all()
    return list(rows), int(total)


def list_messages(
    db: Session,
    conversation_id: int,
    *,
    before_id: Optional[int],
    limit: int,
) -> tuple[list[RagMessage], bool, Optional[int]]:
    conditions = [RagMessage.conversation_id == conversation_id]
    if before_id is not None:
        conditions.append(RagMessage.id < before_id)
    rows = db.scalars(
        select(RagMessage)
        .where(*conditions)
        .order_by(RagMessage.id.desc())
        .limit(limit + 1)
    ).all()
    has_more = len(rows) > limit
    items = list(rows[:limit])
    items.reverse()
    next_before_id = items[0].id if (has_more and items) else None
    return items, has_more, next_before_id


def load_history(
    db: Session,
    conversation_id: int,
    *,
    before_message_id: Optional[int] = None,
    limit_turns: Optional[int] = None,
) -> list[HistoryTurn]:
    """读取最近的“有效问答对”。

    completed/empty 正常纳入；stopped 仅在部分内容非空时纳入，调用方会在 prompt
    里加“未完成”标记；failed 整对丢弃，避免留下没有回答的用户问题。
    """
    limit = max(1, limit_turns or settings.RAG_CHAT_HISTORY_TURNS)
    conditions = [
        RagMessage.conversation_id == conversation_id,
        RagMessage.role == MESSAGE_ROLE_ASSISTANT,
        RagMessage.reply_to_id.is_not(None),
        RagMessage.status.in_(HISTORY_STATUSES),
    ]
    if before_message_id is not None:
        conditions.append(RagMessage.id < before_message_id)
    assistants = db.scalars(
        select(RagMessage)
        .where(*conditions)
        .order_by(RagMessage.id.desc())
        .limit(limit * 4)
    ).all()

    selected: list[RagMessage] = []
    seen_reply: set[int] = set()
    for assistant in assistants:
        reply_id = assistant.reply_to_id
        if reply_id is None or reply_id in seen_reply:
            continue
        if assistant.status == MESSAGE_STATUS_STOPPED and not (assistant.content or "").strip():
            continue
        seen_reply.add(reply_id)
        selected.append(assistant)
        if len(selected) >= limit:
            break

    if not selected:
        return []
    users = db.scalars(
        select(RagMessage).where(
            RagMessage.id.in_([a.reply_to_id for a in selected if a.reply_to_id is not None]),
            RagMessage.role == MESSAGE_ROLE_USER,
        )
    ).all()
    users_by_id = {user.id: user for user in users}

    turns: list[HistoryTurn] = []
    for assistant in selected:
        user = users_by_id.get(assistant.reply_to_id) if assistant.reply_to_id else None
        if user is None or not (user.content or "").strip():
            continue
        turns.append(
            HistoryTurn(
                user_message_id=user.id,
                assistant_message_id=assistant.id,
                user_content=user.content,
                assistant_content=assistant.content or "",
                status=assistant.status,
                cited_indices=[
                    int(item)
                    for item in _json_list(assistant.cited_indices_json)
                    if isinstance(item, int)
                ],
            )
        )
    turns.reverse()
    return turns


def _validate_scope(
    conversation: RagConversation,
    *,
    kb_id: Optional[int],
    doc_ids: Optional[list[str]],
) -> None:
    if kb_id is not None and conversation.kb_id != kb_id:
        raise RagConversationScopeMismatch("会话的知识库范围不匹配，请新开会话")
    if doc_ids is not None:
        stored = _json_list(conversation.doc_ids_json)
        if stored != doc_ids:
            raise RagConversationScopeMismatch("会话的文档范围不匹配，请新开会话")


def _resolve_conversation(
    db: Session,
    ctx: PermissionContext,
    *,
    conversation_id: Optional[int],
    client_conversation_id: Optional[str],
    kb_id: Optional[int],
    kb_name: str,
    doc_ids: Optional[list[str]],
) -> tuple[RagConversation, bool]:
    if conversation_id is not None:
        conversation = _lock_by_id(db, conversation_id, ctx)
        if conversation is None:
            raise RagConversationNotFound("会话不存在")
        _validate_scope(conversation, kb_id=kb_id, doc_ids=doc_ids)
        return conversation, False

    assert client_conversation_id, "新会话缺少 client_conversation_id"
    existing = find_by_client_id(db, client_conversation_id, ctx)
    if existing is not None:
        if existing.is_deleted:
            raise RagConversationDeleted("会话已删除，请新开会话")
        _validate_scope(existing, kb_id=kb_id, doc_ids=doc_ids)
        locked = _lock_by_id(db, existing.id, ctx)
        if locked is None:
            raise RagConversationNotFound("会话不存在")
        return locked, False

    now = _now()
    conversation = RagConversation(
        tenant_id=ctx.tenant_id,
        owner_id=ctx.user_id,
        client_conversation_id=client_conversation_id,
        title="",
        kb_id=kb_id,
        kb_name_snapshot=kb_name,
        doc_ids_json=json.dumps(doc_ids, ensure_ascii=False) if doc_ids else None,
        turn_count=0,
        created_at=now,
        updated_at=now,
    )
    db.add(conversation)
    db.flush()
    return conversation, True


def prepare_turn(
    db: Session,
    ctx: PermissionContext,
    *,
    conversation_id: Optional[int],
    client_conversation_id: Optional[str],
    kb_id: Optional[int],
    kb_name: str,
    doc_ids: Optional[list[str]],
    query: str,
    client_message_id: str,
) -> PreparedTurn:
    """校验/创建会话，读取历史并插入本轮 user + assistant(streaming)。"""
    if conversation_id is not None:
        reconcile_stale_streams(db, conversation_id)

    conversation, is_new = _resolve_conversation(
        db,
        ctx,
        conversation_id=conversation_id,
        client_conversation_id=client_conversation_id,
        kb_id=kb_id,
        kb_name=kb_name,
        doc_ids=doc_ids,
    )

    active = _active_stream(db, conversation.id)
    if active is not None:
        raise RagConversationBusy("当前会话正在生成，请先停止或等待完成")

    history = load_history(db, conversation.id)

    existing_user = db.scalar(
        select(RagMessage).where(
            RagMessage.conversation_id == conversation.id,
            RagMessage.client_message_id == client_message_id,
        )
    )
    if existing_user is not None:
        existing_assistant = db.scalar(
            select(RagMessage).where(
                RagMessage.conversation_id == conversation.id,
                RagMessage.reply_to_id == existing_user.id,
            )
        )
        raise DuplicateTurn(
            existing_user.id, existing_assistant.id if existing_assistant else None
        )

    now = _now()
    user_message = RagMessage(
        conversation_id=conversation.id,
        tenant_id=ctx.tenant_id,
        role=MESSAGE_ROLE_USER,
        content=query,
        status=MESSAGE_STATUS_COMPLETED,
        client_message_id=client_message_id,
        created_at=now,
        updated_at=now,
    )
    db.add(user_message)
    db.flush()

    assistant_message = RagMessage(
        conversation_id=conversation.id,
        tenant_id=ctx.tenant_id,
        role=MESSAGE_ROLE_ASSISTANT,
        content="",
        status=MESSAGE_STATUS_STREAMING,
        reply_to_id=user_message.id,
        created_at=now,
        updated_at=now,
    )
    db.add(assistant_message)
    db.flush()

    conversation.turn_count += 1
    conversation.last_message_at = _now()
    if not conversation.title:
        conversation.title = _title_from_query(query)

    conversation_pk = conversation.id
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        # 并发重试：另一个请求已经写入同一个 client_message_id
        existing_user = db.scalar(
            select(RagMessage).where(
                RagMessage.conversation_id == conversation_pk,
                RagMessage.client_message_id == client_message_id,
            )
        )
        if existing_user is not None:
            existing_assistant = db.scalar(
                select(RagMessage).where(
                    RagMessage.conversation_id == conversation.id,
                    RagMessage.reply_to_id == existing_user.id,
                )
            )
            raise DuplicateTurn(
                existing_user.id, existing_assistant.id if existing_assistant else None
            ) from exc
        raise

    db.refresh(conversation)
    db.refresh(user_message)
    db.refresh(assistant_message)
    return PreparedTurn(
        conversation=conversation,
        user_message=user_message,
        assistant_message=assistant_message,
        history=history,
        is_new_conversation=is_new,
    )


def save_retrieval_query(
    db: Session, user_message_id: int, *, retrieval_query: str, rewrite_status: str
) -> None:
    message = db.get(RagMessage, user_message_id)
    if message is None:
        return
    message.retrieval_query = retrieval_query[:2000]
    message.rewrite_status = rewrite_status
    message.updated_at = _now()
    db.commit()


def save_sources(db: Session, assistant_message_id: int, sources: list[dict[str, Any]]) -> None:
    message = db.get(RagMessage, assistant_message_id)
    if message is None:
        return
    message.sources_json = json.dumps(sources, ensure_ascii=False)
    message.updated_at = _now()
    db.commit()


def finalize_assistant(
    db: Session,
    assistant_message_id: int,
    *,
    content: str,
    status: str,
    sources: Optional[list[dict[str, Any]]] = None,
    cited_indices: Optional[list[int]] = None,
    prompt_tokens: Optional[int] = None,
    completion_tokens: Optional[int] = None,
    elapsed_ms: Optional[int] = None,
    finish_reason: Optional[str] = None,
    error_message: Optional[str] = None,
    model_name: Optional[str] = None,
) -> None:
    message = db.get(RagMessage, assistant_message_id)
    if message is None:
        return
    message.content = content
    message.status = status
    if sources is not None:
        message.sources_json = json.dumps(sources, ensure_ascii=False)
    if cited_indices is not None:
        message.cited_indices_json = json.dumps(cited_indices, ensure_ascii=False)
    message.prompt_tokens = prompt_tokens
    message.completion_tokens = completion_tokens
    message.elapsed_ms = elapsed_ms
    message.finish_reason = finish_reason
    message.error_message = (error_message or "")[:500] or None
    message.updated_at = _now()
    if model_name:
        message.model_name = model_name[:128]
    conversation = db.get(RagConversation, message.conversation_id)
    if conversation is not None and not conversation.is_deleted:
        conversation.last_message_at = _now()
    db.commit()


def rename_conversation(
    db: Session, conversation: RagConversation, title: str
) -> RagConversation:
    conversation.title = title
    db.commit()
    db.refresh(conversation)
    return conversation


def delete_conversation(db: Session, conversation: RagConversation) -> None:
    reconcile_stale_streams(db, conversation.id)
    active = _active_stream(db, conversation.id)
    if active is not None:
        raise RagConversationBusy("会话正在生成，请先停止再删除")
    conversation.is_deleted = True
    conversation.deleted_at = _now()
    db.commit()


def prepare_regenerate(
    db: Session,
    ctx: PermissionContext,
    *,
    conversation_id: int,
    assistant_message_id: int,
) -> RegeneratePlan:
    reconcile_stale_streams(db, conversation_id)
    conversation = _lock_by_id(db, conversation_id, ctx)
    if conversation is None:
        raise RagConversationNotFound("会话不存在")

    active = _active_stream(db, conversation_id, exclude_message_id=assistant_message_id)
    if active is not None:
        raise RagConversationBusy("当前会话正在生成，请先停止或等待完成")

    assistant = db.get(RagMessage, assistant_message_id)
    if (
        assistant is None
        or assistant.conversation_id != conversation_id
        or assistant.role != MESSAGE_ROLE_ASSISTANT
    ):
        raise RagConversationNotFound("回答不存在")
    if assistant.status == MESSAGE_STATUS_STREAMING:
        raise RagConversationBusy("当前回答正在生成，请先停止或等待完成")

    latest_id = db.scalar(
        select(func.max(RagMessage.id)).where(RagMessage.conversation_id == conversation_id)
    )
    if latest_id != assistant.id:
        raise RagRegenerateNotLatest("只能重新生成最后一条回答")

    user = db.get(RagMessage, assistant.reply_to_id) if assistant.reply_to_id else None
    if user is None or user.role != MESSAGE_ROLE_USER:
        raise RagConversationNotFound("原问题不存在")

    history = load_history(
        db, conversation_id, before_message_id=assistant.id
    )

    snapshot = {
        "content": assistant.content,
        "status": assistant.status,
        "sources_json": assistant.sources_json,
        "cited_indices_json": assistant.cited_indices_json,
        "prompt_tokens": assistant.prompt_tokens,
        "completion_tokens": assistant.completion_tokens,
        "elapsed_ms": assistant.elapsed_ms,
        "finish_reason": assistant.finish_reason,
        "error_message": assistant.error_message,
        "model_name": assistant.model_name,
    }
    assistant.content = ""
    assistant.status = MESSAGE_STATUS_STREAMING
    assistant.sources_json = None
    assistant.cited_indices_json = None
    assistant.prompt_tokens = None
    assistant.completion_tokens = None
    assistant.elapsed_ms = None
    assistant.finish_reason = None
    assistant.error_message = None
    assistant.updated_at = _now()
    conversation.last_message_at = _now()
    db.commit()
    db.refresh(assistant)
    db.refresh(conversation)

    return RegeneratePlan(
        conversation=conversation,
        user_message=user,
        assistant_message=assistant,
        history=history,
        snapshot=snapshot,
    )


def restore_assistant_snapshot(
    db: Session, assistant_message_id: int, snapshot: dict[str, Any]
) -> None:
    message = db.get(RagMessage, assistant_message_id)
    if message is None:
        return
    message.content = snapshot.get("content") or ""
    message.status = snapshot.get("status") or MESSAGE_STATUS_FAILED
    message.sources_json = snapshot.get("sources_json")
    message.cited_indices_json = snapshot.get("cited_indices_json")
    message.prompt_tokens = snapshot.get("prompt_tokens")
    message.completion_tokens = snapshot.get("completion_tokens")
    message.elapsed_ms = snapshot.get("elapsed_ms")
    message.finish_reason = snapshot.get("finish_reason")
    message.error_message = snapshot.get("error_message")
    message.model_name = snapshot.get("model_name")
    message.updated_at = _now()
    db.commit()
