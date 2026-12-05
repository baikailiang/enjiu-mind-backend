"""资料库团队资料：团队权限、目录、上传幂等、撤权与租户隔离。"""

from __future__ import annotations

from uuid import uuid4

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker

from app.api.deps import get_current_active_user, get_db
from app.api.v1.endpoints import library_team
from app.db.base_class import Base
from app.models.library_team import LibraryTeamFile
from app.models.user import User
from app.services import library_team_service as service
from app.services.storage.local import LocalStorage


@pytest.fixture
def setup(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{(tmp_path / 'library-teams.db').as_posix()}")
    with engine.begin() as connection:
        connection.exec_driver_sql("BEGIN")
        Base.metadata.create_all(connection)
    sessions = sessionmaker(engine, expire_on_commit=False, autoflush=False)
    with sessions.begin() as db:
        db.add_all([
            User(id=1, username="alice", tenant_id=1, hashed_password="test"),
            User(id=2, username="bob", tenant_id=1, hashed_password="test"),
            User(id=3, username="carol", tenant_id=1, hashed_password="test"),
            User(id=4, username="other", tenant_id=2, hashed_password="test"),
        ])
    storage = LocalStorage(tmp_path / "storage")
    monkeypatch.setattr(service, "get_storage", lambda: storage)
    monkeypatch.setattr(library_team, "get_storage", lambda: storage)

    app = FastAPI()
    app.include_router(library_team.router)

    def db_override():
        with sessions() as db:
            yield db

    def actor_override(request: Request):
        with sessions() as db:
            return db.get(User, int(request.headers["x-test-user"]))

    app.dependency_overrides[get_db] = db_override
    app.dependency_overrides[get_current_active_user] = actor_override
    with TestClient(app) as client:
        yield client, sessions
    engine.dispose()


def headers(user_id: int):
    return {"x-test-user": str(user_id)}


def create_team(client, user=1, name="资料组"):
    response = client.post("/library/teams", headers=headers(user), json={"name": name})
    assert response.status_code == 201, response.text
    return response.json()["id"]


def add_member(client, team, owner, username, role):
    response = client.put(
        f"/library/teams/{team}/members",
        headers=headers(owner),
        json={"username": username, "role": role},
    )
    assert response.status_code == 200, response.text
    return response.json()


def upload(client, team, user, name, content=b"hello", upload_id=None, folder_id=""):
    return client.post(
        f"/library/teams/{team}/files",
        params={
            "folder_id": folder_id,
            "upload_id": upload_id or str(uuid4()),
            "name": name,
            "mime": "text/plain",
        },
        headers={**headers(user), "content-type": "application/octet-stream"},
        content=content,
    )


def test_team_members_roles_and_tenant_isolation(setup):
    client, _ = setup
    alice_team = create_team(client, 1)
    assert client.post("/library/teams", headers=headers(1), json={"name": "资料组"}).status_code == 409
    add_member(client, alice_team, 1, "bob", "editor")
    add_member(client, alice_team, 1, "carol", "viewer")
    assert client.put(
        f"/library/teams/{alice_team}/members",
        headers=headers(1),
        json={"username": "other", "role": "editor"},
    ).status_code == 404
    team = client.get(f"/library/teams/{alice_team}", headers=headers(1)).json()
    assert {item["username"]: item["role"] for item in team["members"]} == {
        "alice": "admin", "bob": "editor", "carol": "viewer",
    }
    assert client.get("/library/teams", headers=headers(2)).json()["items"][0]["role"] == "editor"
    assert client.get("/library/teams", headers=headers(4)).json()["items"] == []
    assert client.get(f"/library/teams/{alice_team}/items", headers=headers(4)).status_code == 404
    assert client.put(
        f"/library/teams/{alice_team}/members",
        headers=headers(2),
        json={"username": "carol", "role": "viewer"},
    ).status_code == 403
    assert client.put(
        f"/library/teams/{alice_team}/members",
        headers=headers(1),
        json={"username": "alice", "role": "viewer"},
    ).status_code == 409


def test_folders_files_search_move_and_remove(setup):
    client, sessions = setup
    team = create_team(client)
    add_member(client, team, 1, "bob", "editor")
    add_member(client, team, 1, "carol", "viewer")

    folder = client.post(
        f"/library/teams/{team}/folders", headers=headers(1), json={"name": "课程资料"}
    )
    assert folder.status_code == 201
    folder_id = folder.json()["id"]
    assert client.post(
        f"/library/teams/{team}/folders", headers=headers(1), json={"name": "课程资料"}
    ).status_code == 409
    inner = client.post(
        f"/library/teams/{team}/folders",
        headers=headers(1),
        json={"name": "子目录", "parent_id": folder_id},
    ).json()
    assert client.post(
        f"/library/teams/{team}/folders/{folder_id}/move",
        headers=headers(1),
        json={"parent_id": inner["id"]},
    ).status_code == 409

    uploaded = upload(client, team, 1, "a.txt", b"alice", upload_id="retry-1")
    assert uploaded.status_code == 201, uploaded.text
    file_id = uploaded.json()["id"]
    retried = upload(client, team, 1, "a.txt", b"alice", upload_id="retry-1")
    assert retried.status_code == 201 and retried.json()["id"] == file_id
    with sessions() as db:
        assert db.scalar(select(func.count()).select_from(LibraryTeamFile)) == 1
    assert upload(
        client, team, 1, "a.txt", b"again", upload_id="retry-2"
    ).status_code == 409
    assert upload(client, team, 3, "blocked.txt", b"viewer").status_code == 403

    moved = client.post(
        f"/library/teams/{team}/files/{file_id}/move",
        headers=headers(1),
        json={"folder_id": folder_id},
    )
    assert moved.status_code == 200 and moved.json()["id"] == file_id
    renamed = client.patch(
        f"/library/teams/{team}/files/{file_id}", headers=headers(1), json={"name": "b.txt"}
    )
    assert renamed.status_code == 200 and renamed.json()["name"] == "b.txt"
    search = client.get(
        f"/library/teams/{team}/items", headers=headers(3), params={"q": "b.txt"}
    ).json()
    assert [item["name"] for item in search["items"]] == ["b.txt"]

    assert client.post(
        f"/library/teams/{team}/folders/{folder_id}/move",
        headers=headers(1),
        json={"parent_id": ""},
    ).status_code == 200
    assert client.delete(
        f"/library/teams/{team}/folders/{folder_id}", headers=headers(1)
    ).status_code == 409
    assert client.delete(
        f"/library/teams/{team}/files/{file_id}", headers=headers(1)
    ).status_code == 204
    assert client.delete(
        f"/library/teams/{team}/folders/{inner['id']}", headers=headers(1)
    ).status_code == 204
    assert client.delete(
        f"/library/teams/{team}/folders/{folder_id}", headers=headers(1)
    ).status_code == 204

    bob_file = upload(client, team, 2, "bob.txt", b"bob")
    assert bob_file.status_code == 201
    bob_id = bob_file.json()["id"]
    assert client.patch(
        f"/library/teams/{team}/files/{bob_id}", headers=headers(2), json={"name": "bob2.txt"}
    ).status_code == 200
    assert client.patch(
        f"/library/teams/{team}/files/{bob_id}", headers=headers(1), json={"name": "admin.txt"}
    ).status_code == 200
    assert client.delete(
        f"/library/teams/{team}/files/{bob_id}", headers=headers(2)
    ).status_code == 204


def test_download_revocation_and_viewer_permissions(setup):
    client, _ = setup
    team = create_team(client)
    add_member(client, team, 1, "carol", "viewer")
    response = upload(client, team, 1, "report.md", b"# report")
    file_id = response.json()["id"]
    download = client.get(
        f"/library/teams/{team}/files/{file_id}/download", headers=headers(3)
    )
    assert download.status_code == 200
    assert download.content == b"# report"
    assert client.delete(
        f"/library/teams/{team}/folders/ffffffffffffffffffffffffffffffff", headers=headers(3)
    ).status_code in (403, 404)
    assert client.delete(f"/library/teams/{team}/members/3", headers=headers(1)).status_code == 204
    assert client.get(
        f"/library/teams/{team}/files/{file_id}/download", headers=headers(3)
    ).status_code == 404
    assert client.get("/library/teams", headers=headers(3)).json()["items"] == []
    assert client.delete(f"/library/teams/{team}/members/1", headers=headers(1)).status_code == 409
