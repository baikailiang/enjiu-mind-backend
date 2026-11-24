"""可执行智能体定义管理 API。"""

from __future__ import annotations

from typing import Annotated, Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.api.deps import (
    PermissionDep,
    get_current_active_user,
    get_db,
    require_org_admin,
)
from app.models.user import User
from app.services import agent_definition_service as service

router = APIRouter(prefix="/agent-definitions", tags=["agent-definitions"])


class AgentDefinitionCreate(BaseModel):
    model_config = ConfigDict(protected_namespaces=())

    slug: str = Field(min_length=1, max_length=64)
    name: str = Field(min_length=1, max_length=80)
    role: str = ""
    description: str = ""
    category: str = ""
    system_prompt: str = ""
    tools: list[str] = Field(default_factory=list, max_length=32)
    write_scopes: list[str] = Field(default_factory=list, max_length=8)
    read_only: bool = False
    output_contract: dict[str, Any] = Field(default_factory=dict)
    model_id: Optional[int] = None
    max_tokens: Optional[int] = None
    reasoning_effort: str = ""
    team_enabled: bool = True


class AgentDefinitionUpdate(BaseModel):
    model_config = ConfigDict(protected_namespaces=())

    slug: Optional[str] = None
    name: Optional[str] = None
    role: Optional[str] = None
    description: Optional[str] = None
    category: Optional[str] = None
    system_prompt: Optional[str] = None
    tools: Optional[list[str]] = None
    write_scopes: Optional[list[str]] = None
    read_only: Optional[bool] = None
    output_contract: Optional[dict[str, Any]] = None
    model_id: Optional[int] = None
    max_tokens: Optional[int] = None
    reasoning_effort: Optional[str] = None
    team_enabled: Optional[bool] = None


def _get_or_404(
    db: Session, tenant_id: int, agent_id: int
) -> Any:
    row = service.get_row(db, tenant_id, agent_id=agent_id)
    if row is None:
        raise HTTPException(status_code=404, detail="智能体定义不存在")
    return row


@router.get("", summary="智能体定义列表")
def list_agent_definitions(
    db: Annotated[Session, Depends(get_db)],
    user: Annotated[User, Depends(get_current_active_user)],
    ctx: PermissionDep,
    team_only: bool = Query(False),
    include_drafts: bool = Query(False),
    include_prompt: bool = Query(False),
) -> dict[str, Any]:
    service.ensure_seed(db, ctx.tenant_id, user_id=user.id)
    published_only = not (include_drafts and (ctx.is_superuser or ctx.tenant_role in ("owner", "admin")))
    rows = service.list_definitions(
        db, ctx.tenant_id, published_only=published_only, team_only=team_only
    )
    if not include_prompt:
        return {"items": rows}
    detailed = []
    for item in rows:
        row = service.get_row(db, ctx.tenant_id, slug=item["slug"])
        detailed.append(service.to_public(row, include_prompt=True) if row else item)
    return {"items": detailed}


@router.get("/{agent_id}", summary="智能体定义详情")
def get_agent_definition(
    agent_id: int,
    db: Annotated[Session, Depends(get_db)],
    user: Annotated[User, Depends(get_current_active_user)],
    ctx: PermissionDep,
) -> dict[str, Any]:
    service.ensure_seed(db, ctx.tenant_id, user_id=user.id)
    row = _get_or_404(db, ctx.tenant_id, agent_id)
    return service.to_public(row, include_prompt=True)


@router.post("", status_code=201, summary="创建智能体定义")
def create_agent_definition(
    body: AgentDefinitionCreate,
    db: Annotated[Session, Depends(get_db)],
    ctx: Annotated[Any, Depends(require_org_admin)],
    user: Annotated[User, Depends(get_current_active_user)],
) -> dict[str, Any]:
    try:
        row = service.create_definition(
            db, ctx.tenant_id, user.id, body.model_dump()
        )
    except service.AgentDefinitionError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return service.to_public(row, include_prompt=True)


@router.patch("/{agent_id}", summary="更新智能体定义")
def update_agent_definition(
    agent_id: int,
    body: AgentDefinitionUpdate,
    db: Annotated[Session, Depends(get_db)],
    ctx: Annotated[Any, Depends(require_org_admin)],
    user: Annotated[User, Depends(get_current_active_user)],
) -> dict[str, Any]:
    row = _get_or_404(db, ctx.tenant_id, agent_id)
    try:
        row = service.update_definition(
            db, row, user.id, body.model_dump(exclude_unset=True)
        )
    except service.AgentDefinitionError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return service.to_public(row, include_prompt=True)


@router.post("/{agent_id}/publish", summary="发布智能体")
def publish_agent_definition(
    agent_id: int,
    db: Annotated[Session, Depends(get_db)],
    ctx: Annotated[Any, Depends(require_org_admin)],
    user: Annotated[User, Depends(get_current_active_user)],
) -> dict[str, Any]:
    row = _get_or_404(db, ctx.tenant_id, agent_id)
    try:
        row = service.publish_definition(db, row, user.id)
    except service.AgentDefinitionError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return service.to_public(row, include_prompt=True)


@router.post("/{agent_id}/disable", summary="下架智能体")
def disable_agent_definition(
    agent_id: int,
    db: Annotated[Session, Depends(get_db)],
    ctx: Annotated[Any, Depends(require_org_admin)],
    user: Annotated[User, Depends(get_current_active_user)],
) -> dict[str, Any]:
    row = _get_or_404(db, ctx.tenant_id, agent_id)
    row = service.disable_definition(db, row, user.id)
    return service.to_public(row, include_prompt=True)


@router.delete("/{agent_id}", summary="删除智能体定义")
def delete_agent_definition(
    agent_id: int,
    db: Annotated[Session, Depends(get_db)],
    ctx: Annotated[Any, Depends(require_org_admin)],
) -> dict[str, bool]:
    row = _get_or_404(db, ctx.tenant_id, agent_id)
    service.delete_definition(db, row)
    return {"deleted": True}
