"""对话分享：生成只读链接、按链接读取会话。

链接本身是凭据（随机 token，数据库只存 hash），过期时间 7 天；关闭应用的
「允许分享对话记录」开关后，该应用的所有分享链接立即失效。
"""
from __future__ import annotations

import hashlib
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from fastapi import HTTPException
from sqlalchemy import select

from app.models.workflow_app import WfWorkflowApp
from app.models.workflow_conversation import (
    WfAppConversation,
    WfAppConversationShare,
    WfAppConversationTurn,
)
from app.services import workflow_app_service as app_service

SHARE_TTL_DAYS = 7


def _now() -> datetime:
    """库里的 DATETIME 是 naive 的，统一用去掉时区的 UTC。"""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _token_hash(token: str) -> str:
    return hashlib.sha256(str(token).encode("utf-8")).hexdigest()


def create_share(db, *, app, conversation: WfAppConversation) -> dict[str, Any]:
    if not bool(getattr(app, "allow_share_conversation", False)):
        raise HTTPException(status_code=403, detail="该应用未开启分享对话记录")
    token = secrets.token_urlsafe(24)
    row = WfAppConversationShare(
        tenant_id=int(app.tenant_id),
        app_id=int(app.id),
        conversation_id=int(conversation.id),
        token_hash=_token_hash(token),
        token_prefix=token[:8],
        created_by=0,
        revoked=False,
        expires_at=_now() + timedelta(days=SHARE_TTL_DAYS),
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return {
        "share_token": token,
        "share_url": f"/share/c/{token}",
        "expires_at": row.expires_at,
    }


def resolve_share(db, token: str) -> Optional[tuple[WfAppConversationShare, WfWorkflowApp]]:
    value = str(token or "").strip()
    if not value or len(value) > 128:
        return None
    row = db.scalar(
        select(WfAppConversationShare).where(
            WfAppConversationShare.token_hash == _token_hash(value)
        )
    )
    if row is None or row.revoked:
        return None
    if row.expires_at is not None and row.expires_at < _now():
        return None
    app = db.get(WfWorkflowApp, int(row.app_id))
    if (
        app is None
        or not app.is_enabled
        or not bool(app.allow_share_conversation)
    ):
        return None
    return row, app


def display_payload(app) -> dict[str, Any]:
    """分享只读页需要的品牌信息（不含令牌、口令、执行身份）。"""
    return {
        "name": app.name,
        "description": app.description or "",
        "icon": app.icon or "",
        "logo_url": app.logo_url or "",
        "theme_color": app.theme_color or "",
        "header_text_color": app.header_text_color or "",
        "background_url": app.background_url or "",
        "user_avatar_url": app.user_avatar_url or "",
        "assistant_avatar_url": app.assistant_avatar_url or "",
        "disclaimer_text": app.disclaimer_text or "",
        "locale": app.locale or "zh-CN",
    }


def load_shared_messages(
    db, *, app, conversation_id: int
) -> list[dict[str, Any]]:
    turns = list(
        db.scalars(
            select(WfAppConversationTurn)
            .where(WfAppConversationTurn.conversation_id == int(conversation_id))
            .order_by(WfAppConversationTurn.id)
        ).all()
    )
    messages: list[dict[str, Any]] = []
    for turn in turns:
        created = turn.created_at.isoformat() if turn.created_at else ""
        messages.append(
            {
                "role": "user",
                "content": str(turn.user_content or ""),
                "created_at": created,
            }
        )
        item: dict[str, Any] = {
            "role": "assistant",
            "content": str(turn.assistant_content or ""),
            "record_id": str(turn.record_uid or turn.id),
            "status": str(turn.status or ""),
            "created_at": created,
        }
        if turn.run_id:
            if bool(app.show_reasoning):
                item["reasoning_content"] = app_service.load_run_reasoning(
                    db, tenant_id=int(app.tenant_id), run_id=int(turn.run_id)
                )
            if bool(app.show_source):
                item["knowledge_sources"] = app_service.load_run_knowledge_sources(
                    db,
                    tenant_id=int(app.tenant_id),
                    app_id=int(app.id),
                    run_id=int(turn.run_id),
                )
            if bool(app.show_execution_detail):
                item["execution_steps"] = app_service.load_run_execution_steps(
                    db, tenant_id=int(app.tenant_id), run_id=int(turn.run_id)
                )
        messages.append(item)
    return messages
