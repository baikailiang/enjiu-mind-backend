"""资料库团队空间服务：团队、成员权限、目录与文件。"""

from __future__ import annotations

from datetime import datetime
from typing import BinaryIO
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.library_team import (
    LibraryTeam,
    LibraryTeamFile,
    LibraryTeamFolder,
    LibraryTeamMember,
)
from app.models.tenant import DEFAULT_TENANT_ID
from app.models.user import User
from app.services.storage import get_storage

ROLE_ADMIN = "admin"
ROLE_EDITOR = "editor"
ROLE_VIEWER = "viewer"
ROLE_VALUES = (ROLE_ADMIN, ROLE_EDITOR, ROLE_VIEWER)
WRITE_ROLES = (ROLE_ADMIN, ROLE_EDITOR)
MAX_NAME = 120
MAX_FILE_NAME = 180
MAX_FILE_SIZE = 32 * 1024 * 1024


def tenant_of(user: User) -> int:
    return user.tenant_id or DEFAULT_TENANT_ID


def _tenant_user(tenant_id: int):
    return func.coalesce(User.tenant_id, DEFAULT_TENANT_ID) == tenant_id


def _name(value: str, *, limit: int = MAX_NAME) -> str:
    text = str(value or "").strip()
    if not text or len(text) > limit or any(ch in text for ch in "\\/<>:\"|?*\x00"):
        raise HTTPException(400, "名称无效")
    return text


def _upload_id(value: str) -> str:
    text = str(value or "").strip()
    if not text or len(text) > 64 or any(ch in text for ch in "\\/<>:\"|?*\x00"):
        raise HTTPException(400, "上传标识无效")
    return text


def _mime(value: str) -> str:
    return str(value or "").strip()[:128]


def access_team(
    db: Session,
    team_id: str,
    user: User,
    *,
    roles: tuple[str, ...] | None = None,
    lock: bool = False,
) -> tuple[LibraryTeam, str]:
    tenant_id = tenant_of(user)
    if lock:
        db.execute(
            update(LibraryTeam)
            .where(LibraryTeam.id == team_id, LibraryTeam.tenant_id == tenant_id)
            .values(name=LibraryTeam.name)
        )
    query = (
        select(LibraryTeam, LibraryTeamMember.role)
        .join(LibraryTeamMember, LibraryTeamMember.team_id == LibraryTeam.id)
        .join(User, User.id == LibraryTeamMember.user_id)
        .where(
            LibraryTeam.id == team_id,
            LibraryTeam.tenant_id == tenant_id,
            LibraryTeamMember.user_id == user.id,
            User.is_active.is_(True),
            _tenant_user(tenant_id),
        )
    )
    if lock:
        query = query.with_for_update()
    row = db.execute(query).one_or_none()
    if row is None:
        raise HTTPException(404, "团队不存在或无权访问")
    team, role = row
    if roles is not None and role not in roles:
        raise HTTPException(403, "您没有执行此操作的权限")
    return team, role


def _can_edit(role: str, created_by: int, user_id: int) -> bool:
    return role == ROLE_ADMIN or (role == ROLE_EDITOR and created_by == user_id)


def _username(db: Session, user_id: int) -> str:
    value = db.scalar(select(User.username).where(User.id == user_id))
    return str(value or "")


def team_out(
    team: LibraryTeam,
    role: str,
    member_count: int = 0,
    material_count: int = 0,
    updated_at: datetime | None = None,
) -> dict:
    return {
        "id": team.id,
        "name": team.name,
        "owner_id": team.owner_id,
        "role": role,
        "member_count": member_count,
        "material_count": int(material_count),
        "created_at": team.created_at.isoformat() if team.created_at else "",
        "updated_at": updated_at.isoformat() if updated_at else "",
    }


def list_teams(db: Session, user: User) -> list[dict]:
    tenant_id = tenant_of(user)
    rows = db.execute(
        select(LibraryTeam, LibraryTeamMember.role)
        .join(LibraryTeamMember, LibraryTeamMember.team_id == LibraryTeam.id)
        .join(User, User.id == LibraryTeamMember.user_id)
        .where(
            LibraryTeam.tenant_id == tenant_id,
            LibraryTeamMember.user_id == user.id,
            User.is_active.is_(True),
            _tenant_user(tenant_id),
        )
        .order_by(LibraryTeam.created_at.desc(), LibraryTeam.id.desc())
    ).all()
    if not rows:
        return []
    team_ids = [team.id for team, _ in rows]
    member_counts = dict(
        db.execute(
            select(LibraryTeamMember.team_id, func.count())
            .where(LibraryTeamMember.team_id.in_(team_ids))
            .group_by(LibraryTeamMember.team_id)
        ).all()
    )
    file_stats = {
        row[0]: (int(row[1] or 0), row[2])
        for row in db.execute(
            select(
                LibraryTeamFile.team_id,
                func.count(LibraryTeamFile.id),
                func.max(LibraryTeamFile.updated_at),
            )
            .where(LibraryTeamFile.team_id.in_(team_ids))
            .group_by(LibraryTeamFile.team_id)
        ).all()
    }
    folder_updated = dict(
        db.execute(
            select(LibraryTeamFolder.team_id, func.max(LibraryTeamFolder.updated_at))
            .where(LibraryTeamFolder.team_id.in_(team_ids))
            .group_by(LibraryTeamFolder.team_id)
        ).all()
    )
    result: list[dict] = []
    for team, role in rows:
        material_count, file_updated_at = file_stats.get(team.id, (0, None))
        stamps = [stamp for stamp in (file_updated_at, folder_updated.get(team.id)) if stamp]
        result.append(team_out(
            team,
            role,
            int(member_counts.get(team.id, 0)),
            material_count,
            max(stamps) if stamps else None,
        ))
    return result


def create_team(db: Session, user: User, name: str) -> dict:
    tenant_id = tenant_of(user)
    clean = _name(name)
    duplicate = db.scalar(
        select(LibraryTeam.id).where(
            LibraryTeam.tenant_id == tenant_id,
            func.lower(LibraryTeam.name) == clean.lower(),
        )
    )
    if duplicate:
        raise HTTPException(409, "该名称已被占用")
    team = LibraryTeam(id=uuid4().hex, tenant_id=tenant_id, name=clean, owner_id=user.id)
    db.add(team)
    db.flush()
    db.add(LibraryTeamMember(team_id=team.id, user_id=user.id, role=ROLE_ADMIN))
    db.commit()
    return team_out(team, ROLE_ADMIN, 1)


def get_team(db: Session, team_id: str, user: User) -> dict:
    team, role = access_team(db, team_id, user)
    members = db.execute(
        select(User.id, User.username, LibraryTeamMember.role)
        .join(LibraryTeamMember, LibraryTeamMember.user_id == User.id)
        .where(
            LibraryTeamMember.team_id == team.id,
            _tenant_user(tenant_of(user)),
            User.is_active.is_(True),
        )
        .order_by(User.username)
    ).all()
    return {
        **team_out(team, role, len(members)),
        "members": [
            {"id": int(uid), "username": str(username), "role": str(member_role)}
            for uid, username, member_role in members
        ],
    }


def set_member(db: Session, team_id: str, actor: User, username: str, role: str) -> dict:
    if role not in ROLE_VALUES:
        raise HTTPException(400, "角色无效")
    team, _ = access_team(db, team_id, actor, roles=(ROLE_ADMIN,), lock=True)
    target = db.scalar(
        select(User).where(
            User.username == str(username or "").strip(),
            _tenant_user(tenant_of(actor)),
            User.is_active.is_(True),
        )
    )
    if target is None:
        raise HTTPException(404, "此组织内找不到启用的恩久账号")
    if target.id == team.owner_id and role != ROLE_ADMIN:
        raise HTTPException(409, "团队创建者的权限固定为管理员")
    member = db.get(LibraryTeamMember, (team.id, target.id), with_for_update=True)
    if member is None:
        db.add(LibraryTeamMember(team_id=team.id, user_id=target.id, role=role))
    else:
        member.role = role
    db.commit()
    return {"id": target.id, "username": target.username, "role": role}


def remove_member(db: Session, team_id: str, actor: User, user_id: int) -> None:
    team, _ = access_team(db, team_id, actor, roles=(ROLE_ADMIN,), lock=True)
    if int(user_id) == team.owner_id:
        raise HTTPException(409, "团队创建者必须保留")
    member = db.get(LibraryTeamMember, (team.id, int(user_id)), with_for_update=True)
    if member is not None:
        db.delete(member)
    db.commit()


def _folder(db: Session, team_id: str, folder_id: str) -> LibraryTeamFolder | None:
    if not folder_id:
        return None
    folder = db.get(LibraryTeamFolder, str(folder_id))
    if folder is None or folder.team_id != team_id:
        raise HTTPException(404, "文件夹不存在")
    return folder


def _all_folders(db: Session, team_id: str) -> list[LibraryTeamFolder]:
    return list(
        db.scalars(
            select(LibraryTeamFolder)
            .where(LibraryTeamFolder.team_id == team_id)
            .order_by(LibraryTeamFolder.name, LibraryTeamFolder.id)
        )
    )


def _folder_path(
    folders: list[LibraryTeamFolder], folder_id: str
) -> list[LibraryTeamFolder]:
    by_id = {folder.id: folder for folder in folders}
    chain: list[LibraryTeamFolder] = []
    seen: set[str] = set()
    cursor = by_id.get(folder_id)
    while cursor and cursor.id not in seen:
        seen.add(cursor.id)
        chain.append(cursor)
        cursor = by_id.get(cursor.parent_id) if cursor.parent_id else None
    chain.reverse()
    return chain


def _folder_path_text(folders: list[LibraryTeamFolder], folder_id: str) -> str:
    return " / ".join(folder.name for folder in _folder_path(folders, folder_id))


def _folder_entry(
    folder: LibraryTeamFolder,
    role: str,
    user_id: int,
    team_name: str,
    folders: list[LibraryTeamFolder],
    usernames: dict[int, str],
) -> dict:
    return {
        "id": folder.id,
        "kind": "folder",
        "name": folder.name,
        "parent_id": folder.parent_id,
        "path": (team_name + (" / " + _folder_path_text(folders, folder.parent_id) if folder.parent_id else "")),
        "size": 0,
        "mime": "",
        "created_by": folder.created_by,
        "created_by_name": usernames.get(folder.created_by, ""),
        "created_at": folder.created_at.isoformat() if folder.created_at else "",
        "updated_at": folder.updated_at.isoformat() if folder.updated_at else "",
        "can_edit": _can_edit(role, folder.created_by, user_id),
    }


def _file_entry(
    file: LibraryTeamFile,
    role: str,
    user_id: int,
    team_name: str,
    folders: list[LibraryTeamFolder],
    usernames: dict[int, str],
) -> dict:
    return {
        "id": file.id,
        "kind": "file",
        "name": file.name,
        "parent_id": file.folder_id,
        "path": team_name + (" / " + _folder_path_text(folders, file.folder_id) if file.folder_id else ""),
        "size": int(file.size),
        "mime": file.mime,
        "created_by": file.uploader_id,
        "created_by_name": usernames.get(file.uploader_id, ""),
        "created_at": file.created_at.isoformat() if file.created_at else "",
        "updated_at": file.updated_at.isoformat() if file.updated_at else "",
        "can_edit": _can_edit(role, file.uploader_id, user_id),
    }


def list_items(
    db: Session,
    team_id: str,
    user: User,
    *,
    folder_id: str = "",
    query: str = "",
) -> dict:
    team, role = access_team(db, team_id, user)
    current = _folder(db, team.id, folder_id)
    all_folders = _all_folders(db, team.id)
    all_files = list(
        db.scalars(select(LibraryTeamFile).where(LibraryTeamFile.team_id == team.id))
    )
    users = {
        row.id: row.username
        for row in db.scalars(
            select(User).where(
                User.id.in_(
                    {folder.created_by for folder in all_folders}
                    | {file.uploader_id for file in all_files}
                )
            )
        )
    }
    keyword = str(query or "").strip()
    files_query = select(LibraryTeamFile).where(LibraryTeamFile.team_id == team.id)
    if keyword:
        pattern = "%" + keyword + "%"
        selected_folders = [
            folder for folder in all_folders if keyword.lower() in folder.name.lower()
        ]
        files_query = files_query.where(LibraryTeamFile.name.like(pattern))
    else:
        selected_folders = [
            folder
            for folder in all_folders
            if folder.parent_id == (current.id if current else "")
        ]
        files_query = files_query.where(
            LibraryTeamFile.folder_id == (current.id if current else "")
        )
    files = list(db.scalars(files_query.order_by(LibraryTeamFile.name, LibraryTeamFile.id)))
    items = [
        _folder_entry(folder, role, user.id, team.name, all_folders, users)
        for folder in selected_folders
    ] + [
        _file_entry(file, role, user.id, team.name, all_folders, users)
        for file in files
    ]
    items.sort(key=lambda item: (item["kind"] != "folder", item["name"].lower(), item["id"]))
    path = _folder_path(all_folders, current.id) if current else []
    breadcrumbs = [{"id": "", "name": team.name}] + [
        {"id": folder.id, "name": folder.name} for folder in path
    ]
    return {
        "role": role,
        "current_user_id": user.id,
        "items": items,
        "breadcrumbs": breadcrumbs,
        "folders": [
            {"id": folder.id, "name": folder.name, "parent_id": folder.parent_id}
            for folder in all_folders
        ],
    }


def _check_folder_name(
    db: Session, team_id: str, parent_id: str, name: str, *, exclude: str = ""
) -> None:
    duplicate = db.scalar(
        select(LibraryTeamFolder.id).where(
            LibraryTeamFolder.team_id == team_id,
            LibraryTeamFolder.parent_id == parent_id,
            func.lower(LibraryTeamFolder.name) == name.lower(),
            LibraryTeamFolder.id != exclude,
        )
    )
    if duplicate:
        raise HTTPException(409, "当前目录已有同名文件夹")


def create_folder(
    db: Session, team_id: str, user: User, name: str, parent_id: str = ""
) -> dict:
    team, role = access_team(db, team_id, user, roles=WRITE_ROLES, lock=True)
    parent = _folder(db, team.id, parent_id)
    clean = _name(name)
    _check_folder_name(db, team.id, parent.id if parent else "", clean)
    folder = LibraryTeamFolder(
        id=uuid4().hex,
        team_id=team.id,
        parent_id=parent.id if parent else "",
        name=clean,
        created_by=user.id,
    )
    db.add(folder)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(409, "当前目录已有同名文件夹") from exc
    folders = _all_folders(db, team.id)
    return _folder_entry(folder, role, user.id, team.name, folders, {user.id: user.username})


def rename_folder(
    db: Session, team_id: str, user: User, folder_id: str, name: str
) -> dict:
    team, role = access_team(db, team_id, user, roles=WRITE_ROLES, lock=True)
    folder = _folder(db, team.id, folder_id)
    if folder is None:
        raise HTTPException(404, "文件夹不存在")
    if not _can_edit(role, folder.created_by, user.id):
        raise HTTPException(403, "只能整理自己创建的内容")
    clean = _name(name)
    _check_folder_name(db, team.id, folder.parent_id, clean, exclude=folder.id)
    folder.name = clean
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(409, "当前目录已有同名文件夹") from exc
    folders = _all_folders(db, team.id)
    users = {user.id: user.username}
    return _folder_entry(folder, role, user.id, team.name, folders, users)


def _descendant_ids(folders: list[LibraryTeamFolder], folder_id: str) -> set[str]:
    children: dict[str, list[str]] = {}
    for folder in folders:
        children.setdefault(folder.parent_id, []).append(folder.id)
    result: set[str] = set()
    pending = [folder_id]
    while pending:
        current = pending.pop()
        for child in children.get(current, []):
            if child not in result:
                result.add(child)
                pending.append(child)
    return result


def move_folder(
    db: Session, team_id: str, user: User, folder_id: str, parent_id: str
) -> dict:
    team, role = access_team(db, team_id, user, roles=WRITE_ROLES, lock=True)
    folder = _folder(db, team.id, folder_id)
    if folder is None:
        raise HTTPException(404, "文件夹不存在")
    if not _can_edit(role, folder.created_by, user.id):
        raise HTTPException(403, "只能整理自己创建的内容")
    target = _folder(db, team.id, parent_id)
    target_id = target.id if target else ""
    folders = _all_folders(db, team.id)
    if target_id == folder.id or target_id in _descendant_ids(folders, folder.id):
        raise HTTPException(409, "不能移动到自身或子文件夹")
    _check_folder_name(db, team.id, target_id, folder.name, exclude=folder.id)
    folder.parent_id = target_id
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(409, "当前目录已有同名文件夹") from exc
    folders = _all_folders(db, team.id)
    return _folder_entry(folder, role, user.id, team.name, folders, {user.id: user.username})


def remove_folder(db: Session, team_id: str, user: User, folder_id: str) -> None:
    team, role = access_team(db, team_id, user, roles=WRITE_ROLES, lock=True)
    folder = _folder(db, team.id, folder_id)
    if folder is None:
        raise HTTPException(404, "文件夹不存在")
    if not _can_edit(role, folder.created_by, user.id):
        raise HTTPException(403, "只能整理自己创建的内容")
    child_folder = db.scalar(
        select(LibraryTeamFolder.id).where(
            LibraryTeamFolder.team_id == team.id,
            LibraryTeamFolder.parent_id == folder.id,
        )
    )
    child_file = db.scalar(
        select(LibraryTeamFile.id).where(
            LibraryTeamFile.team_id == team.id,
            LibraryTeamFile.folder_id == folder.id,
        )
    )
    if child_folder or child_file:
        raise HTTPException(409, "只能移除空文件夹")
    db.delete(folder)
    db.commit()


def _file(db: Session, team_id: str, file_id: str) -> LibraryTeamFile:
    file = db.get(LibraryTeamFile, str(file_id))
    if file is None or file.team_id != team_id:
        raise HTTPException(404, "文件不存在")
    return file


def _check_file_name(
    db: Session, team_id: str, folder_id: str, name: str, *, exclude: str = ""
) -> None:
    duplicate = db.scalar(
        select(LibraryTeamFile.id).where(
            LibraryTeamFile.team_id == team_id,
            LibraryTeamFile.folder_id == folder_id,
            func.lower(LibraryTeamFile.name) == name.lower(),
            LibraryTeamFile.id != exclude,
        )
    )
    if duplicate:
        raise HTTPException(409, "当前目录已有同名文件")


def rename_file(
    db: Session, team_id: str, user: User, file_id: str, name: str
) -> dict:
    team, role = access_team(db, team_id, user, roles=WRITE_ROLES, lock=True)
    file = _file(db, team.id, file_id)
    if not _can_edit(role, file.uploader_id, user.id):
        raise HTTPException(403, "只能整理自己创建的内容")
    clean = _name(name, limit=MAX_FILE_NAME)
    _check_file_name(db, team.id, file.folder_id, clean, exclude=file.id)
    file.name = clean
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(409, "当前目录已有同名文件") from exc
    folders = _all_folders(db, team.id)
    return _file_entry(file, role, user.id, team.name, folders, {user.id: user.username})


def move_file(
    db: Session, team_id: str, user: User, file_id: str, folder_id: str
) -> dict:
    team, role = access_team(db, team_id, user, roles=WRITE_ROLES, lock=True)
    file = _file(db, team.id, file_id)
    if not _can_edit(role, file.uploader_id, user.id):
        raise HTTPException(403, "只能整理自己创建的内容")
    target = _folder(db, team.id, folder_id)
    target_id = target.id if target else ""
    _check_file_name(db, team.id, target_id, file.name, exclude=file.id)
    file.folder_id = target_id
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(409, "当前目录已有同名文件") from exc
    folders = _all_folders(db, team.id)
    return _file_entry(file, role, user.id, team.name, folders, {user.id: user.username})


def remove_file(db: Session, team_id: str, user: User, file_id: str) -> None:
    team, role = access_team(db, team_id, user, roles=WRITE_ROLES, lock=True)
    file = _file(db, team.id, file_id)
    if not _can_edit(role, file.uploader_id, user.id):
        raise HTTPException(403, "只能整理自己创建的内容")
    key = file.storage_key
    db.delete(file)
    db.commit()
    try:
        get_storage().delete(key)
    except Exception:  # noqa: BLE001
        pass


def _existing_upload(
    db: Session, team_id: str, uploader_id: int, upload_id: str
) -> LibraryTeamFile | None:
    return db.scalar(
        select(LibraryTeamFile).where(
            LibraryTeamFile.team_id == team_id,
            LibraryTeamFile.uploader_id == uploader_id,
            LibraryTeamFile.upload_id == upload_id,
        )
    )


def upload_file(
    db: Session,
    team_id: str,
    user: User,
    *,
    folder_id: str,
    upload_id: str,
    name: str,
    mime: str,
    stream: BinaryIO,
    size: int,
    sha256: str,
) -> dict:
    team, role = access_team(db, team_id, user, roles=WRITE_ROLES, lock=True)
    upload = _upload_id(upload_id)
    existing = _existing_upload(db, team.id, user.id, upload)
    if existing is not None:
        folders = _all_folders(db, team.id)
        return _file_entry(existing, role, user.id, team.name, folders, {user.id: user.username})
    if size <= 0:
        raise HTTPException(400, "上传文件为空")
    if size > MAX_FILE_SIZE:
        raise HTTPException(413, "文件不能超过 32 MiB")
    folder = _folder(db, team.id, folder_id)
    target_id = folder.id if folder else ""
    clean = _name(name, limit=MAX_FILE_NAME)
    _check_file_name(db, team.id, target_id, clean)
    key = (
        f"library/teams/{tenant_of(user)}/{team.id}/uploads/"
        f"{user.id}/{upload}"
    )
    try:
        stored = get_storage().save_stream(
            stream, key=key, length=size, content_type=_mime(mime)
        )
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(503, "团队文件存储暂不可用，请稍后重试") from exc
    file = LibraryTeamFile(
        id=uuid4().hex,
        team_id=team.id,
        folder_id=target_id,
        upload_id=upload,
        name=clean,
        mime=_mime(mime),
        size=int(stored.size),
        sha256=sha256,
        storage_key=stored.key,
        uploader_id=user.id,
    )
    db.add(file)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        try:
            get_storage().delete(stored.key)
        except Exception:  # noqa: BLE001
            pass
        existing = _existing_upload(db, team.id, user.id, upload)
        if existing is not None:
            folders = _all_folders(db, team.id)
            return _file_entry(existing, role, user.id, team.name, folders, {user.id: user.username})
        raise HTTPException(409, "当前目录已有同名文件") from exc
    folders = _all_folders(db, team.id)
    return _file_entry(file, role, user.id, team.name, folders, {user.id: user.username})


def download_file(db: Session, team_id: str, user: User, file_id: str) -> LibraryTeamFile:
    team, _ = access_team(db, team_id, user)
    return _file(db, team.id, file_id)
