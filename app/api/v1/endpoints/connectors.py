"""学校只读连接器接口（独立功能切片）。

- 列表 / 详情 / 新增 / 编辑 / 启停；
- 接入测试：服务端真实发起一次 GET（内网/保留地址拒绝）；
- 角色开放：与模型授权共用外部角色目录。

只对学校管理员（owner/admin）开放，按 tenant_id 隔离。
"""
from typing import Annotated, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.api.deps import PermissionDep, get_db
from app.models.school_connector import SchoolConnector
from app.services import connector_service, permission_service

router = APIRouter(prefix="/connectors", tags=["学校连接器"])


def _require_admin(ctx) -> None:
    if not permission_service.is_school_admin(ctx):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="仅学校管理员可管理连接器"
        )


class ConnectorIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=128)
    url: str = Field(..., min_length=1, max_length=1024)
    #: 新增时可为空；编辑时留空表示保留已保存凭据
    credential: Optional[str] = Field(default=None, max_length=1024)


class ConnectorStatusIn(BaseModel):
    enabled: bool


class RoleGrantIn(BaseModel):
    role_ref: str = Field(..., min_length=1, max_length=128)


class ConnectorOut(BaseModel):
    id: int
    name: str
    type: str
    url: str
    enabled: bool
    has_credential: bool
    last_test_success: Optional[bool] = None
    last_test_message: str = ""
    last_tested_at: Optional[str] = None
    roles: list[str] = Field(default_factory=list)


class ConnectorTestOut(BaseModel):
    success: bool
    http_status: Optional[int] = None
    latency_ms: int
    message: str
    tested_at: Optional[str] = None


class RoleGrantOut(BaseModel):
    ref: str
    name: str
    granted: bool
    missing: bool = False


def _serialize(record: SchoolConnector, roles: list[str]) -> ConnectorOut:
    return ConnectorOut(
        id=int(record.id),
        name=str(record.name),
        type=str(record.connector_type),
        url=str(record.url),
        enabled=bool(record.enabled),
        has_credential=bool(record.credential),
        last_test_success=record.last_test_success,
        last_test_message=str(record.last_test_message or ""),
        last_tested_at=(
            record.last_tested_at.isoformat() if record.last_tested_at else None
        ),
        roles=roles,
    )


def _get_or_404(db: Session, ctx, connector_id: int) -> SchoolConnector:
    record = connector_service.get_connector(db, ctx.tenant_id, connector_id)
    if record is None:
        raise HTTPException(status_code=404, detail="连接器不存在")
    return record


@router.get("", response_model=list[ConnectorOut], summary="连接器列表")
def list_connectors(
    db: Annotated[Session, Depends(get_db)],
    ctx: PermissionDep,
    q: Optional[str] = Query(default=None, description="按接口名称搜索"),
) -> list[ConnectorOut]:
    _require_admin(ctx)
    rows = connector_service.list_connectors(db, ctx.tenant_id, q=q)
    roles_map = connector_service.granted_role_names_map(
        db, ctx.tenant_id, [int(row.id) for row in rows]
    )
    return [_serialize(row, roles_map.get(int(row.id), [])) for row in rows]


@router.post("", response_model=ConnectorOut, status_code=201, summary="新增连接器")
def create_connector(
    payload: ConnectorIn,
    db: Annotated[Session, Depends(get_db)],
    ctx: PermissionDep,
) -> ConnectorOut:
    _require_admin(ctx)
    try:
        record = connector_service.create_connector(
            db,
            ctx.tenant_id,
            name=payload.name,
            url=payload.url,
            credential=payload.credential,
        )
    except connector_service.ConnectorValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return _serialize(record, [])


@router.get("/{connector_id}", response_model=ConnectorOut, summary="连接器详情")
def get_connector(
    connector_id: int,
    db: Annotated[Session, Depends(get_db)],
    ctx: PermissionDep,
) -> ConnectorOut:
    _require_admin(ctx)
    record = _get_or_404(db, ctx, connector_id)
    roles_map = connector_service.granted_role_names_map(
        db, ctx.tenant_id, [int(record.id)]
    )
    return _serialize(record, roles_map.get(int(record.id), []))


@router.put("/{connector_id}", response_model=ConnectorOut, summary="编辑连接器")
def update_connector(
    connector_id: int,
    payload: ConnectorIn,
    db: Annotated[Session, Depends(get_db)],
    ctx: PermissionDep,
) -> ConnectorOut:
    _require_admin(ctx)
    record = _get_or_404(db, ctx, connector_id)
    try:
        record = connector_service.update_connector(
            db,
            record,
            name=payload.name,
            url=payload.url,
            credential=payload.credential,
        )
    except connector_service.ConnectorValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    roles_map = connector_service.granted_role_names_map(
        db, ctx.tenant_id, [int(record.id)]
    )
    return _serialize(record, roles_map.get(int(record.id), []))


@router.put("/{connector_id}/status", response_model=ConnectorOut, summary="学校启停连接器")
def set_connector_status(
    connector_id: int,
    payload: ConnectorStatusIn,
    db: Annotated[Session, Depends(get_db)],
    ctx: PermissionDep,
) -> ConnectorOut:
    _require_admin(ctx)
    record = _get_or_404(db, ctx, connector_id)
    record = connector_service.set_enabled(db, record, payload.enabled)
    roles_map = connector_service.granted_role_names_map(
        db, ctx.tenant_id, [int(record.id)]
    )
    return _serialize(record, roles_map.get(int(record.id), []))


@router.post("/{connector_id}/test", response_model=ConnectorTestOut, summary="接入测试")
def test_connector(
    connector_id: int,
    db: Annotated[Session, Depends(get_db)],
    ctx: PermissionDep,
) -> ConnectorTestOut:
    _require_admin(ctx)
    record = _get_or_404(db, ctx, connector_id)
    return ConnectorTestOut(**connector_service.test_connector(db, record))


@router.get(
    "/{connector_id}/role-grants",
    response_model=list[RoleGrantOut],
    summary="连接器角色开放矩阵",
)
def list_role_grants(
    connector_id: int,
    db: Annotated[Session, Depends(get_db)],
    ctx: PermissionDep,
) -> list[RoleGrantOut]:
    _require_admin(ctx)
    record = _get_or_404(db, ctx, connector_id)
    return [
        RoleGrantOut(**item)
        for item in connector_service.list_role_grants(
            db, ctx.tenant_id, int(record.id)
        )
    ]


@router.post(
    "/{connector_id}/role-grants",
    response_model=RoleGrantOut,
    summary="开放连接器给角色（幂等）",
)
def grant_role(
    connector_id: int,
    payload: RoleGrantIn,
    db: Annotated[Session, Depends(get_db)],
    ctx: PermissionDep,
) -> RoleGrantOut:
    _require_admin(ctx)
    record = _get_or_404(db, ctx, connector_id)
    try:
        item = connector_service.grant_role(
            db,
            ctx.tenant_id,
            int(record.id),
            payload.role_ref,
            actor_id=ctx.user_id,
        )
    except connector_service.ConnectorRoleNotInDirectoryError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return RoleGrantOut(**item)


@router.delete(
    "/{connector_id}/role-grants",
    status_code=204,
    summary="撤回连接器角色授权（幂等）",
)
def revoke_role(
    connector_id: int,
    db: Annotated[Session, Depends(get_db)],
    ctx: PermissionDep,
    role_ref: str = Query(..., min_length=1, max_length=128),
) -> None:
    _require_admin(ctx)
    record = _get_or_404(db, ctx, connector_id)
    connector_service.revoke_role(db, ctx.tenant_id, int(record.id), role_ref)
