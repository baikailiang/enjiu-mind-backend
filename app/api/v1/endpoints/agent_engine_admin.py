"""平台超管维护租户级 agent-engine 实例映射。"""
from __future__ import annotations

from typing import Annotated, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.api.deps import get_current_active_user, get_db
from app.core import secret_box
from app.models.agent_engine import (
    ENGINE_PURPOSE_DOCUMENT,
    AgentEngineInstance,
)
from app.models.user import User
from app.services import agent_engine_registry

router = APIRouter(
    prefix="/agent-engine/instances", tags=["agent-engine 实例管理"]
)


class InstanceIn(BaseModel):
    base_url: str = Field(min_length=8, max_length=512)
    # 新建必填；编辑不传表示保留原令牌
    token: Optional[str] = Field(default=None, max_length=512)
    name: str = Field(default="", max_length=128)
    agent_id: Optional[str] = Field(default=None, max_length=128)
    enabled: bool = True
    purpose: str = Field(default=ENGINE_PURPOSE_DOCUMENT, max_length=16)


class InstanceOut(BaseModel):
    id: int
    tenant_id: int
    purpose: str
    name: str
    base_url: str
    agent_id: Optional[str]
    enabled: bool
    token_masked: str


def _out(row: AgentEngineInstance) -> InstanceOut:
    try:
        masked = secret_box.mask_secret(
            secret_box.decrypt_secret(row.token_encrypted)
        )
    except secret_box.SecretDecryptError:
        masked = "****"
    return InstanceOut(
        id=row.id,
        tenant_id=row.tenant_id,
        purpose=row.purpose,
        name=row.name,
        base_url=row.base_url,
        agent_id=row.agent_id,
        enabled=row.enabled,
        token_masked=masked,
    )


def _require_superuser(user: User) -> None:
    if not bool(getattr(user, "is_superuser", False)):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="只有平台超级管理员可以维护租户引擎实例",
        )


@router.get("", response_model=list[InstanceOut])
def list_agent_engine_instances(
    db: Annotated[Session, Depends(get_db)],
    user: Annotated[User, Depends(get_current_active_user)],
) -> list[InstanceOut]:
    _require_superuser(user)
    return [_out(row) for row in agent_engine_registry.list_instances(db)]


@router.put("/{tenant_id}", response_model=InstanceOut)
def upsert_agent_engine_instance(
    tenant_id: int,
    body: InstanceIn,
    db: Annotated[Session, Depends(get_db)],
    user: Annotated[User, Depends(get_current_active_user)],
) -> InstanceOut:
    _require_superuser(user)
    try:
        row = agent_engine_registry.upsert_instance(
            db,
            tenant_id=tenant_id,
            base_url=body.base_url,
            token=body.token,
            name=body.name,
            agent_id=body.agent_id,
            enabled=body.enabled,
            purpose=body.purpose,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
        ) from exc
    return _out(row)


@router.delete(
    "/{tenant_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_model=None,
    response_class=Response,
)
def delete_agent_engine_instance(
    tenant_id: int,
    db: Annotated[Session, Depends(get_db)],
    user: Annotated[User, Depends(get_current_active_user)],
    purpose: str = Query(default=ENGINE_PURPOSE_DOCUMENT),
) -> None:
    _require_superuser(user)
    try:
        deleted = agent_engine_registry.delete_instance(db, tenant_id, purpose)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
        ) from exc
    if not deleted:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="租户引擎实例不存在"
        )
