"""桌面端组织资料库只读接口。"""
from __future__ import annotations

from typing import Annotated, Optional
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.api.deps import get_current_active_user, get_db
from app.models.user import User
from app.services import school_library as svc

router = APIRouter(prefix="/library", tags=["资料库组织"])
DB = Annotated[Session, Depends(get_db)]
Actor = Annotated[User, Depends(get_current_active_user)]


class OrgLibrarySummary(BaseModel):
    id: int
    name: str
    unit_type: str
    path: str
    material_count: int = 0
    updated_at: str = ""


class OrgLibraryListOut(BaseModel):
    items: list[OrgLibrarySummary]


class OrgLibraryOrgOut(BaseModel):
    id: int
    name: str
    unit_type: str
    path: str
    archived: bool = False
    archived_at: Optional[str] = None
    material_count: int = 0


class OrgLibraryMaterialOut(BaseModel):
    id: int
    org_unit_id: int
    name: str
    version: int
    size_bytes: int = 0
    content_type: str = ""
    updated_at: str


class OrgLibraryMaterialsOut(BaseModel):
    org: OrgLibraryOrgOut
    materials: list[OrgLibraryMaterialOut]


@router.get("/org-libraries", response_model=OrgLibraryListOut)
def list_org_libraries(db: DB, actor: Actor) -> OrgLibraryListOut:
    return OrgLibraryListOut(items=svc.list_user_org_libraries(db, actor))


@router.get("/org-libraries/{org_id}/materials", response_model=OrgLibraryMaterialsOut)
def list_org_library_materials(
    org_id: int,
    db: DB,
    actor: Actor,
    q: str = Query(default="", max_length=100),
) -> OrgLibraryMaterialsOut:
    return OrgLibraryMaterialsOut(**svc.get_user_org_materials(db, actor, org_id, query=q))


@router.get("/org-libraries/{org_id}/materials/{material_id}/download")
def download_org_library_material(
    org_id: int,
    material_id: int,
    db: DB,
    actor: Actor,
):
    row, handle = svc.open_user_org_material(db, actor, org_id, material_id)

    def chunks():
        try:
            while True:
                block = handle.read(64 * 1024)
                if not block:
                    break
                yield block
        finally:
            handle.close()

    filename = quote(row.name)
    return StreamingResponse(
        chunks(),
        media_type=row.content_type or "application/octet-stream",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{filename}"},
    )
