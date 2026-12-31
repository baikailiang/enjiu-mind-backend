"""学校管理端组织资料库接口。"""
from __future__ import annotations

from typing import Annotated, Optional

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.api.deps import OrgAdminDep, get_db
from app.services import school_audit_service as audit, school_library as svc

router = APIRouter(prefix="/school-library", tags=["学校资料库"])


class LibraryOrgOut(BaseModel):
    id: int
    name: str
    unit_type: str
    parent_id: Optional[int] = None
    path: str
    archived: bool = False
    archived_at: Optional[str] = None
    material_count: int = 0


class LibraryOrgTreeOut(BaseModel):
    active: list[LibraryOrgOut]
    deleted: list[LibraryOrgOut]


class LibraryMaterialOut(BaseModel):
    id: int
    org_unit_id: int
    name: str
    version: int
    size_bytes: int = 0
    updated_at: str


class LibraryOrgMaterialsOut(BaseModel):
    org: LibraryOrgOut
    materials: list[LibraryMaterialOut]


class MigrationRequest(BaseModel):
    source_org_id: int = Field(ge=1)
    target_org_id: int = Field(ge=1)
    material_ids: list[int] = Field(min_length=1, max_length=200)


class MigrationConflictOut(BaseModel):
    name: str
    existing_version: int


class MigrationPreviewOut(BaseModel):
    conflicts: list[MigrationConflictOut]
    target: LibraryOrgOut


class MigrationResultOut(BaseModel):
    moved: list[LibraryMaterialOut]
    source: LibraryOrgOut
    target: LibraryOrgOut


@router.get("/orgs", response_model=LibraryOrgTreeOut, summary="资料库组织树")
def list_orgs(ctx: OrgAdminDep, db: Annotated[Session, Depends(get_db)]):
    return svc.list_org_libraries(db, ctx.tenant_id)


@router.get(
    "/orgs/{org_id}/materials",
    response_model=LibraryOrgMaterialsOut,
    summary="组织资料库资料列表",
)
def list_materials(
    org_id: int,
    ctx: OrgAdminDep,
    db: Annotated[Session, Depends(get_db)],
):
    return svc.get_org_materials(db, ctx.tenant_id, org_id)


@router.post(
    "/orgs/{org_id}/materials",
    response_model=LibraryMaterialOut,
    status_code=201,
    summary="上传组织资料（同名递增版本）",
)
async def upload_material(
    org_id: int,
    ctx: OrgAdminDep,
    db: Annotated[Session, Depends(get_db)],
    file: UploadFile = File(...),
):
    data = await file.read(svc.MAX_MATERIAL_BYTES + 1)
    if len(data) > svc.MAX_MATERIAL_BYTES:
        raise HTTPException(413, "文件不能超过 32 MiB")
    if not data:
        raise HTTPException(400, "上传文件为空")
    row = svc.upload_material(
        db,
        tenant_id=ctx.tenant_id,
        user_id=ctx.user_id,
        org_id=org_id,
        filename=file.filename or "",
        content_type=file.content_type or "",
        data=data,
    )
    audit.record(
        db,
        tenant_id=ctx.tenant_id,
        actor_id=ctx.user_id,
        category=audit.CATEGORY_RESOURCE_CONFIG,
        action="上传资料",
        target_type="school_library_material",
        target_id=row.id,
        target_name=row.name,
        detail={
            "org_unit_id": org_id,
            "version": row.version,
            "size_bytes": row.size_bytes,
        },
    )
    return svc._material_out(row)


@router.post(
    "/migrations/preview",
    response_model=MigrationPreviewOut,
    summary="预览资料迁移同名冲突",
)
def preview_migration(
    body: MigrationRequest,
    ctx: OrgAdminDep,
    db: Annotated[Session, Depends(get_db)],
):
    return svc.preview_migration(
        db,
        tenant_id=ctx.tenant_id,
        source_org_id=body.source_org_id,
        target_org_id=body.target_org_id,
        material_ids=body.material_ids,
    )


@router.post(
    "/migrations",
    response_model=MigrationResultOut,
    summary="迁移组织资料",
)
def migrate_materials(
    body: MigrationRequest,
    ctx: OrgAdminDep,
    db: Annotated[Session, Depends(get_db)],
):
    result = svc.migrate_materials(
        db,
        tenant_id=ctx.tenant_id,
        source_org_id=body.source_org_id,
        target_org_id=body.target_org_id,
        material_ids=body.material_ids,
    )
    moved = result.get("moved") or []
    audit.record(
        db,
        tenant_id=ctx.tenant_id,
        actor_id=ctx.user_id,
        category=audit.CATEGORY_RESOURCE_CONFIG,
        action="迁移资料",
        target_type="school_library_org",
        target_id=body.target_org_id,
        target_name=str((result.get("target") or {}).get("path") or (result.get("target") or {}).get("name") or ""),
        related_name=str((result.get("source") or {}).get("path") or (result.get("source") or {}).get("name") or ""),
        detail={
            "count": len(moved),
            "materials": [str(item.get("name") or "") for item in moved[:20]],
        },
    )
    return result
