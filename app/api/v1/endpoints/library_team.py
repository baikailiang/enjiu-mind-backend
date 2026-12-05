"""资料库团队空间 API（桌面端专用，独立于协作项目）。"""

from __future__ import annotations

import hashlib
from tempfile import SpooledTemporaryFile
from typing import Annotated, Literal
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, StringConstraints
from sqlalchemy.orm import Session

from app.api.deps import get_current_active_user, get_db
from app.models.user import User
from app.services import library_team_service as svc
from app.services.storage import get_storage

router = APIRouter(prefix="/library", tags=["资料库团队"])
DB = Annotated[Session, Depends(get_db)]
Actor = Annotated[User, Depends(get_current_active_user)]
TeamId = Annotated[str, Path(pattern=r"^[a-f0-9]{32}$")]
ItemId = Annotated[str, Path(pattern=r"^[a-f0-9]{32}$")]
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
Role = Literal["admin", "editor", "viewer"]


class TeamCreate(BaseModel):
    name: Name


class MemberChange(BaseModel):
    username: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]
    role: Role


class FolderCreate(BaseModel):
    name: Name
    parent_id: str = Field(default="", max_length=32)


class FolderChange(BaseModel):
    name: Name


class FolderMove(BaseModel):
    parent_id: str = Field(default="", max_length=32)


class FileChange(BaseModel):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=180)]


class FileMove(BaseModel):
    folder_id: str = Field(default="", max_length=32)


@router.get("/teams")
def list_teams(db: DB, actor: Actor) -> dict:
    return {"items": svc.list_teams(db, actor)}


@router.post("/teams", status_code=201)
def create_team(body: TeamCreate, db: DB, actor: Actor) -> dict:
    return svc.create_team(db, actor, body.name)


@router.get("/teams/{team_id}")
def read_team(team_id: TeamId, db: DB, actor: Actor) -> dict:
    return svc.get_team(db, team_id, actor)


@router.put("/teams/{team_id}/members")
def set_member(team_id: TeamId, body: MemberChange, db: DB, actor: Actor) -> dict:
    return svc.set_member(db, team_id, actor, body.username, body.role)


@router.delete("/teams/{team_id}/members/{user_id}", status_code=204, response_class=Response)
def remove_member(team_id: TeamId, user_id: int, db: DB, actor: Actor) -> Response:
    svc.remove_member(db, team_id, actor, user_id)
    return Response(status_code=204)


@router.get("/teams/{team_id}/items")
def list_items(
    team_id: TeamId,
    db: DB,
    actor: Actor,
    folder_id: str = Query(default="", max_length=32),
    q: str = Query(default="", max_length=100),
) -> dict:
    return svc.list_items(db, team_id, actor, folder_id=folder_id, query=q)


@router.post("/teams/{team_id}/folders", status_code=201)
def create_folder(team_id: TeamId, body: FolderCreate, db: DB, actor: Actor) -> dict:
    return svc.create_folder(db, team_id, actor, body.name, body.parent_id)


@router.patch("/teams/{team_id}/folders/{folder_id}")
def rename_folder(
    team_id: TeamId, folder_id: ItemId, body: FolderChange, db: DB, actor: Actor
) -> dict:
    return svc.rename_folder(db, team_id, actor, folder_id, body.name)


@router.post("/teams/{team_id}/folders/{folder_id}/move")
def move_folder(
    team_id: TeamId, folder_id: ItemId, body: FolderMove, db: DB, actor: Actor
) -> dict:
    return svc.move_folder(db, team_id, actor, folder_id, body.parent_id)


@router.delete("/teams/{team_id}/folders/{folder_id}", status_code=204, response_class=Response)
def remove_folder(team_id: TeamId, folder_id: ItemId, db: DB, actor: Actor) -> Response:
    svc.remove_folder(db, team_id, actor, folder_id)
    return Response(status_code=204)


@router.post("/teams/{team_id}/files", status_code=201)
async def upload_file(
    team_id: TeamId,
    request: Request,
    db: DB,
    actor: Actor,
    folder_id: str = Query(default="", max_length=32),
    upload_id: str = Query(min_length=1, max_length=64),
    name: str = Query(min_length=1, max_length=180),
    mime: str = Query(default="", max_length=128),
) -> dict:
    svc.access_team(db, team_id, actor, roles=svc.WRITE_ROLES)
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > svc.MAX_FILE_SIZE:
        raise HTTPException(413, "文件不能超过 32 MiB")
    digest = hashlib.sha256()
    size = 0
    with SpooledTemporaryFile(max_size=8 * 1024 * 1024) as temp:
        async for chunk in request.stream():
            if not chunk:
                continue
            size += len(chunk)
            if size > svc.MAX_FILE_SIZE:
                raise HTTPException(413, "文件不能超过 32 MiB")
            digest.update(chunk)
            temp.write(chunk)
        if size == 0:
            raise HTTPException(400, "上传文件为空")
        temp.seek(0)
        return svc.upload_file(
            db,
            team_id,
            actor,
            folder_id=folder_id,
            upload_id=upload_id,
            name=name,
            mime=mime,
            stream=temp,
            size=size,
            sha256=digest.hexdigest(),
        )


@router.patch("/teams/{team_id}/files/{file_id}")
def rename_file(
    team_id: TeamId, file_id: ItemId, body: FileChange, db: DB, actor: Actor
) -> dict:
    return svc.rename_file(db, team_id, actor, file_id, body.name)


@router.post("/teams/{team_id}/files/{file_id}/move")
def move_file(
    team_id: TeamId, file_id: ItemId, body: FileMove, db: DB, actor: Actor
) -> dict:
    return svc.move_file(db, team_id, actor, file_id, body.folder_id)


@router.delete("/teams/{team_id}/files/{file_id}", status_code=204, response_class=Response)
def remove_file(team_id: TeamId, file_id: ItemId, db: DB, actor: Actor) -> Response:
    svc.remove_file(db, team_id, actor, file_id)
    return Response(status_code=204)


@router.get("/teams/{team_id}/files/{file_id}/download")
def download_file(team_id: TeamId, file_id: ItemId, db: DB, actor: Actor):
    file = svc.download_file(db, team_id, actor, file_id)
    try:
        handle = get_storage().open(file.storage_key)
    except FileNotFoundError as exc:
        raise HTTPException(404, "文件内容不存在") from exc

    def chunks():
        try:
            while True:
                block = handle.read(64 * 1024)
                if not block:
                    break
                yield block
        finally:
            handle.close()

    filename = quote(file.name)
    return StreamingResponse(
        chunks(),
        media_type=file.mime or "application/octet-stream",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{filename}"},
    )
