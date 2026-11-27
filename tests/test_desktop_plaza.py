from __future__ import annotations

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.api.deps import get_current_active_user, get_permission_context
from app.api.v1.endpoints import desktop_plaza, knowledge
from app.db.base_class import Base
from app.db.session import get_db
from app.models.import_task import IMPORT_STATUS_SUCCESS, TASK_TYPE_DOCUMENT, KnowledgeImportTask
from app.models.knowledge import KnowledgeBase
from app.models.knowledge_chunk import KnowledgeChunk
from app.models.knowledge_folder import KnowledgeFolder
from app.models.tenant import VISIBILITY_PRIVATE, VISIBILITY_PUBLIC_TENANT
from app.models.user import User
from app.services.permission_service import PermissionContext


@pytest.fixture
def fixture(tmp_path):
    import app.models.base  # noqa: F401

    engine = create_engine(f"sqlite:///{tmp_path / 'plaza.sqlite'}")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)
    with session() as db:
        db.add_all([User(id=number, username=name, tenant_id=tenant, hashed_password="unused")
                    for number, name, tenant in ((1, "王老师", 1), (2, "陈老师", 1), (3, "其他组织", 2))])
        db.add_all([KnowledgeBase(id=kbid, name=name, description="教学设计", tenant_id=tenant,
                                  owner_id=owner, visibility=visibility)
                    for kbid, name, tenant, owner, visibility in (
                       (1, "机械制造基础", 1, 1, VISIBILITY_PUBLIC_TENANT),
                       (2, "教研协作", 1, 1, VISIBILITY_PUBLIC_TENANT),
                       (3, "个人未公开", 1, 1, VISIBILITY_PRIVATE),
                       (4, "其他组织资料", 2, 3, VISIBILITY_PUBLIC_TENANT))])
        db.add(KnowledgeFolder(id=11, tenant_id=1, kb_id=1, name="课堂任务单"))
        for name, visibility, owner in (("handout", VISIBILITY_PUBLIC_TENANT, 1), ("private", VISIBILITY_PRIVATE, 1)):
            db.add(KnowledgeImportTask(task_id=name, batch_id="demo", tenant_id=1, kb_id=1, filename=name + ".md",
                source_path="", output_dir="", config="{}", image_paths_json="[]", file_size=10,
                status=IMPORT_STATUS_SUCCESS,
                task_type=TASK_TYPE_DOCUMENT, visibility=visibility, owner_id=owner, folder_id=11))
            db.add(KnowledgeChunk(task_id=name, kb_id=1, tenant_id=1, chunk_index=0, content="可核对正文 " + name))
        db.commit()

    def database():
        with session() as db:
            yield db

    def context(request: Request):
        return PermissionContext(user_id=int(request.headers.get("x-test-user", "1")),
                                 tenant_id=int(request.headers.get("x-test-tenant", "1")))

    app = FastAPI()
    app.include_router(desktop_plaza.router)
    app.dependency_overrides[get_db] = database
    app.dependency_overrides[get_permission_context] = context
    app.dependency_overrides[get_current_active_user] = lambda: User(id=1, tenant_id=1)
    with TestClient(app, base_url="http://testserver/desktop-plaza/") as client:
        yield client, session
    engine.dispose()


def publish(client, id, kind="course", headers=None):
    return client.put(f"{id}/publication", headers=headers, json={
        "type": kind, "course": "专业课程", "summary": "已发布的内容", "about": "任课教师", "tags": ["教学"]})


def test_publish_follow_author_search_and_favorite(fixture):
    client, _ = fixture
    reader = {"x-test-user": "2"}
    other = {"x-test-user": "3", "x-test-tenant": "2"}
    assert publish(client, 3).status_code == 400
    assert publish(client, 4, headers=other).is_success
    assert publish(client, 1, headers=reader).status_code == 404
    assert publish(client, 1).is_success
    assert publish(client, 2, "experience").is_success
    assert client.get("?", params={"q": "王老师", "mode": "course"}, headers=reader).json()["total"] == 1
    assert client.put("authors/1/follow", headers=reader).json() == {"following": True}
    assert client.put("authors/1/follow", headers=reader).json() == {"following": True}
    assert client.get("?", params={"mode": "following"}, headers=reader).json()["total"] == 2
    assert client.get("?", params={"mode": "mine"}, headers=reader).json()["total"] == 0
    assert client.get("?", params={"mode": "mine"}).json()["total"] == 2
    assert client.post("1/favorite", headers=reader).is_success
    assert client.get("?", params={"mode": "favorites"}, headers=reader).json()["items"][0]["id"] == 1
    assert client.get("?", params={"mode": "all"}, headers=reader).json()["total"] == 2
    assert client.get("1", headers=other).status_code == 404


def test_reference_checks_file_scope_revision_and_unpublish(fixture):
    client, session = fixture
    reader = {"x-test-user": "2"}
    assert publish(client, 1).is_success
    listed = client.get("1/files", headers=reader).json()
    assert [item["id"] for item in listed["files"]] == ["handout"]
    assert listed["folders"][0]["id"] == 11
    assert client.get("1/files/private/preview", headers=reader).status_code == 404
    assert client.post("1/references", headers=reader, json={"task_id": "private"}).status_code == 404
    chosen = client.post("1/references", headers=reader, json={"task_id": "handout"}).json()
    ref = {"ref": chosen["ref"]}
    preview = client.post("references/read", headers=reader, json=ref)
    assert preview.json()["text"] == "可核对正文 handout"
    assert client.post("references/read", json=ref).status_code == 403
    assert client.post("references/validate", headers=reader, json={"refs": [chosen["ref"]]}).json()[0]["name"] == "handout.md"
    with session() as db:
        db.scalar(select(KnowledgeChunk).where(KnowledgeChunk.task_id == "handout")).content = "更新的正文"
        db.commit()
    assert client.post("references/read", headers=reader, json=ref).status_code == 409
    refreshed = client.post("1/references", headers=reader, json={"task_id": "handout"}).json()["ref"]
    assert client.delete("1/publication", headers=reader).status_code == 404
    assert client.delete("1/publication").is_success
    assert client.post("references/read", headers=reader, json={"ref": refreshed}).status_code == 404
    with session() as db:
        assert db.get(KnowledgeBase, 1).is_deleted is False
        assert db.scalar(select(KnowledgeImportTask).where(KnowledgeImportTask.task_id == "handout"))
    assert publish(client, 1).is_success
    assert client.post("references/read", headers=reader, json={"ref": refreshed}).status_code == 409


def test_documents_search_only_covers_published_kbs(fixture):
    client, _ = fixture
    reader = {"x-test-user": "2"}
    other = {"x-test-user": "3", "x-test-tenant": "2"}
    assert publish(client, 1).is_success
    found = client.get("documents/search", params={"keyword": "可核对", "limit": 10}, headers=reader).json()["items"]
    assert {item["kb_id"] for item in found} == {1}
    assert client.get("documents/search", params={"keyword": "可核对"}, headers=other).json()["items"] == []
    assert client.get("documents/search", params={"keyword": "可核对", "limit": 51}).status_code == 422
    assert client.get("documents/search").status_code == 422
    assert client.delete("1/publication").is_success
    assert client.get("documents/search", params={"keyword": "可核对"}, headers=reader).json()["items"] == []


def test_replace_preserves_visibility_and_folder(fixture, monkeypatch):
    client, session = fixture
    deleted = []
    monkeypatch.setattr(knowledge.cleanup_deleted_task, "delay", deleted.append)
    assert publish(client, 1).is_success
    assert client.post("1/files/handout/replace", json={"replacement_id": "private"}).status_code == 422
    with session() as db:
        db.add(KnowledgeImportTask(task_id="updated", batch_id="demo", tenant_id=1, kb_id=1,
            filename="updated.md", source_path="", output_dir="", config="{}", image_paths_json="[]",
            status=IMPORT_STATUS_SUCCESS, task_type=TASK_TYPE_DOCUMENT, owner_id=1))
        db.commit()
    assert client.post("1/files/handout/replace", json={"replacement_id": "updated"}).json() == {"id": "updated"}
    assert deleted[0]["task_id"] == "handout"
    listed = client.get("1/files", headers={"x-test-user": "2"}).json()
    assert [(item["id"], item["folderId"]) for item in listed["files"]] == [("updated", 11)]
