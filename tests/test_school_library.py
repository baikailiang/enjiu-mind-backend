"""学校管理端组织资料库：同名版本、归档保留、迁移冲突与权限隔离。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.deps import get_current_active_user, get_db
from app.api.v1.endpoints import org as org_router
from app.api.v1.endpoints import library_org, school_library
from app.db.base_class import Base
from app.models.school_library import SchoolLibraryMaterial
from app.models.tenant import OrgUnit, Tenant, TenantMember, UserOrgUnit
from app.models.user import User
from app.services import school_library as service
from app.services.storage.local import LocalStorage


@pytest.fixture
def env(tmp_path, monkeypatch):
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Session = sessionmaker(bind=engine, autocommit=False, autoflush=False, expire_on_commit=False)
    import app.models.base as _mb  # noqa: F401

    Base.metadata.create_all(bind=engine)
    with Session() as db:
        db.add_all([
            Tenant(id=1, name="青禾学院", is_default=True),
            Tenant(id=2, name="另一所学校", is_default=False),
            User(id=1, username="admin", hashed_password="x", is_active=True, tenant_id=1),
            User(id=2, username="member", hashed_password="x", is_active=True, tenant_id=1),
            User(id=3, username="other_admin", hashed_password="x", is_active=True, tenant_id=2),
            TenantMember(tenant_id=1, user_id=1, role="owner"),
            TenantMember(tenant_id=1, user_id=2, role="member"),
            TenantMember(tenant_id=2, user_id=3, role="owner"),
            OrgUnit(id=1, tenant_id=1, unit_type="college", name="青禾学院"),
            OrgUnit(id=2, tenant_id=1, unit_type="department", name="教务处", parent_id=1),
            OrgUnit(id=3, tenant_id=1, unit_type="department", name="信息中心", parent_id=1),
            OrgUnit(id=4, tenant_id=1, unit_type="college", name="教师教育系", parent_id=1),
            OrgUnit(id=5, tenant_id=2, unit_type="department", name="别家部门"),
        ])
        db.commit()

    storage = LocalStorage(tmp_path / "storage")
    monkeypatch.setattr(service, "get_storage", lambda: storage)

    app = FastAPI()
    app.include_router(org_router.router)
    app.include_router(school_library.router)
    app.include_router(library_org.router)

    state = SimpleNamespace(user_id=1)

    def override_db():
        with Session() as db:
            yield db

    def override_user():
        with Session() as db:
            return db.get(User, state.user_id)

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_current_active_user] = override_user
    with TestClient(app) as client:
        yield SimpleNamespace(
            client=client,
            session=Session,
            storage=storage,
            login=lambda user_id: setattr(state, "user_id", user_id),
        )
    engine.dispose()


def upload(client, org_id: int, name: str, content: bytes = b"hello"):
    return client.post(
        f"/school-library/orgs/{org_id}/materials",
        files={"file": (name, content, "text/plain")},
    )


def test_same_name_upload_increments_version(env):
    client = env.client
    tree = client.get("/school-library/orgs")
    assert tree.status_code == 200, tree.text
    active = {item["id"]: item for item in tree.json()["active"]}
    assert active[2]["path"] == "青禾学院 / 教务处"
    assert active[2]["material_count"] == 0
    assert tree.json()["deleted"] == []

    first = upload(client, 2, "教学大纲编写规范.pdf", b"version-one")
    assert first.status_code == 201, first.text
    assert first.json()["version"] == 1
    assert first.json()["size_bytes"] == len(b"version-one")

    detail = client.get("/school-library/orgs/2/materials")
    assert detail.status_code == 200
    rows = detail.json()["materials"]
    assert len(rows) == 1
    assert rows[0]["name"] == "教学大纲编写规范.pdf"
    assert rows[0]["version"] == 1
    assert rows[0]["size_bytes"] == len(b"version-one")

    with env.session() as db:
        old_key = db.scalar(select(SchoolLibraryMaterial.storage_key))
    assert old_key and env.storage.exists(old_key)

    second = upload(client, 2, "教学大纲编写规范.pdf", b"version-two-updated")
    assert second.status_code == 201, second.text
    assert second.json()["version"] == 2
    rows = client.get("/school-library/orgs/2/materials").json()["materials"]
    assert len(rows) == 1
    assert rows[0]["version"] == 2
    assert rows[0]["size_bytes"] == len(b"version-two-updated")
    assert not env.storage.exists(old_key)

    assert upload(client, 2, "实践课时认定办法.docx", b"another").status_code == 201
    rows = client.get("/school-library/orgs/2/materials").json()["materials"]
    assert {row["name"] for row in rows} == {"教学大纲编写规范.pdf", "实践课时认定办法.docx"}
    assert client.get("/school-library/orgs").json()["active"][1]["material_count"] == 2
    assert upload(client, 2, "empty.txt", b"").status_code == 400


def test_archive_retains_materials_and_blocks_upload(env):
    client = env.client
    assert upload(client, 2, "教学大纲编写规范.pdf", b"v1").status_code == 201

    deleted = client.delete("/org/units/2")
    assert deleted.status_code == 204, deleted.text

    tree = client.get("/school-library/orgs").json()
    assert 2 not in {item["id"] for item in tree["active"]}
    archived = {item["id"]: item for item in tree["deleted"]}
    assert archived[2]["archived"] is True
    assert archived[2]["path"] == "青禾学院 / 教务处"
    assert archived[2]["material_count"] == 1
    assert 2 not in {item["id"] for item in client.get("/org/units").json()}

    detail = client.get("/school-library/orgs/2/materials")
    assert detail.status_code == 200
    assert detail.json()["org"]["archived"] is True
    assert len(detail.json()["materials"]) == 1

    blocked = upload(client, 2, "new.pdf", b"data")
    assert blocked.status_code == 409
    assert "组织已删除" in blocked.json()["detail"]


def test_migration_conflict_guard_and_success(env):
    client = env.client
    for name in ("教学大纲编写规范.pdf", "实践课时认定办法.pdf"):
        assert upload(client, 2, name, b"source").status_code == 201
    assert client.delete("/org/units/2").status_code == 204
    assert upload(client, 3, "教学大纲编写规范.pdf", b"target").status_code == 201
    detail = client.get("/school-library/orgs/2/materials").json()
    material_ids = [row["id"] for row in detail["materials"]]
    assert len(material_ids) == 2

    body = {
        "source_org_id": 2,
        "target_org_id": 3,
        "material_ids": material_ids,
    }
    preview = client.post("/school-library/migrations/preview", json=body)
    assert preview.status_code == 200, preview.text
    assert preview.json()["conflicts"] == [
        {"name": "教学大纲编写规范.pdf", "existing_version": 1}
    ]

    conflict = client.post("/school-library/migrations", json=body)
    assert conflict.status_code == 409
    assert "目标已存在「教学大纲编写规范.pdf」" in conflict.json()["detail"]
    assert len(client.get("/school-library/orgs/2/materials").json()["materials"]) == 2
    assert len(client.get("/school-library/orgs/3/materials").json()["materials"]) == 1

    clean_body = {**body, "target_org_id": 4}
    assert client.post("/school-library/migrations/preview", json=clean_body).json()["conflicts"] == []
    moved = client.post("/school-library/migrations", json=clean_body)
    assert moved.status_code == 200, moved.text
    result = moved.json()
    assert len(result["moved"]) == 2
    assert {item["version"] for item in result["moved"]} == {1}
    assert {item["size_bytes"] for item in result["moved"]} == {len(b"source")}
    assert result["target"]["material_count"] == 2

    source_rows = client.get("/school-library/orgs/2/materials").json()["materials"]
    target_rows = client.get("/school-library/orgs/4/materials").json()["materials"]
    assert source_rows == []
    assert {row["name"] for row in target_rows} == {
        "教学大纲编写规范.pdf",
        "实践课时认定办法.pdf",
    }
    deleted_ids = {item["id"] for item in client.get("/school-library/orgs").json()["deleted"]}
    assert 2 not in deleted_ids

    same_target = client.post(
        "/school-library/migrations",
        json={**body, "source_org_id": 3, "target_org_id": 3},
    )
    assert same_target.status_code == 400


def test_upload_has_no_processing_status_or_retry_endpoint(env):
    client = env.client
    created = upload(client, 3, "直接可用.pdf", b"direct")
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["size_bytes"] == len(b"direct")
    assert "status" not in body
    assert "status_label" not in body
    assert "error_message" not in body
    rows = client.get("/school-library/orgs/3/materials").json()["materials"]
    assert rows[0]["size_bytes"] == len(b"direct")
    assert "status" not in rows[0]
    assert client.post(f"/school-library/materials/{body['id']}/retry").status_code == 404


def test_library_requires_org_admin_and_tenant_scope(env):
    client = env.client
    env.login(2)
    assert client.get("/school-library/orgs").status_code == 403

    env.login(3)
    tree = client.get("/school-library/orgs")
    assert tree.status_code == 200
    assert {item["id"] for item in tree.json()["active"]} == {5}
    assert client.get("/school-library/orgs/2/materials").status_code == 404
    assert client.post(
        "/school-library/migrations",
        json={"source_org_id": 2, "target_org_id": 3, "material_ids": [1]},
    ).status_code == 404


def test_desktop_org_library_is_readonly_and_scoped_to_direct_org(env):
    client = env.client
    assert upload(client, 2, "教务处资料.pdf", b"abc").status_code == 201
    assert upload(client, 3, "信息中心资料.pdf", b"defgh").status_code == 201
    assert upload(client, 4, "教师教育系资料.pdf", b"other").status_code == 201
    with env.session() as db:
        db.add(UserOrgUnit(user_id=2, org_unit_id=2))
        db.add(UserOrgUnit(user_id=3, org_unit_id=5))
        db.commit()

    env.login(2)
    libraries = client.get("/library/org-libraries")
    assert libraries.status_code == 200, libraries.text
    items = libraries.json()["items"]
    assert len(items) == 1
    assert items[0]["id"] == 2
    assert items[0]["path"] == "青禾学院 / 教务处"
    assert items[0]["material_count"] == 1
    assert items[0]["updated_at"]

    detail = client.get("/library/org-libraries/2/materials")
    assert detail.status_code == 200, detail.text
    row = detail.json()["materials"][0]
    assert row["name"] == "教务处资料.pdf"
    assert row["size_bytes"] == 3
    assert row["content_type"] == "text/plain"
    assert client.get("/library/org-libraries/2/materials", params={"q": "不存在"}).json()["materials"] == []
    assert client.get("/library/org-libraries/3/materials").status_code == 404
    assert client.get(
        f"/library/org-libraries/3/materials/{row['id']}/download"
    ).status_code == 404
    downloaded = client.get(f"/library/org-libraries/2/materials/{row['id']}/download")
    assert downloaded.status_code == 200
    assert downloaded.content == b"abc"

    env.login(1)
    assert client.get("/library/org-libraries").json()["items"] == []

    env.login(3)
    other = client.get("/library/org-libraries").json()["items"]
    assert {item["id"] for item in other} == {5}
    assert client.get("/library/org-libraries/2/materials").status_code == 404
