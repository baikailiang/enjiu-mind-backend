"""The shared task boundary is exercised with separate users and real SQL transactions."""

import asyncio
import base64
import io
import json
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from uuid import UUID, uuid4
from zipfile import ZipFile

import httpx
import pytest
from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.api.deps import get_current_active_user, get_db
from app.api.v1.endpoints import collab
from app.core.config import settings
from app.models.base import Base
from app.models.agent_task import TASK_STATUS_COMPLETED, AgentTask, AgentTaskArtifact
from app.models.user import User
from app.services import agent_task_service, collab_file_service, collab_repo_service as repositories, collab_service as service
from app.services.storage.local import LocalStorage


@pytest.fixture
def setup(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{(tmp_path / 'collab.db').as_posix()}")
    with engine.begin() as connection:
        connection.exec_driver_sql("BEGIN")
        Base.metadata.create_all(connection)
    sessions = sessionmaker(engine, expire_on_commit=False, autoflush=False)
    with sessions.begin() as db:
        db.add_all([
            User(id=1, username="alice", tenant_id=1, hashed_password="test"),
            User(id=2, username="bob", tenant_id=1, hashed_password="test"),
            User(id=3, username="other-org", tenant_id=2, hashed_password="test"),
        ])
    app = FastAPI()
    app.include_router(collab.router)

    def db_override():
        with sessions() as db:
            yield db

    def actor_override(request: Request):
        with sessions() as db:
            return db.get(User, int(request.headers["x-test-user"]))

    app.dependency_overrides[get_db] = db_override
    app.dependency_overrides[get_current_active_user] = actor_override
    monkeypatch.setattr(collab, "SessionLocal", sessions)
    monkeypatch.setattr(service, "SessionLocal", sessions)
    monkeypatch.setattr(settings, "AGENT_TASK_ENABLED", True)
    monkeypatch.setattr(settings, "AGENT_TASK_ENGINE_URL", "http://engine.test")
    monkeypatch.setattr(settings, "AGENT_TASK_QUOTA_ENABLED", False)
    with TestClient(app) as client:
        yield client, sessions
    engine.dispose()


def headers(user_id):
    return {"x-test-user": str(user_id)}


def create_shared_project(client):
    project_id = client.post("/collab/projects", headers=headers(1), json={"name": "共享项目"}).json()["id"]
    project = f"/collab/projects/{project_id}"
    client.put(project + "/members", headers=headers(1), json={"username": "bob", "role": "editor"}).raise_for_status()
    thread_id = client.post(project + "/threads", headers=headers(1), json={"title": "采购评审"}).json()["id"]
    return project, thread_id


def test_member_permissions_compose_and_revoked_download(setup, monkeypatch, tmp_path):
    client, sessions = setup
    project, thread_id = create_shared_project(client)
    thread = f"/collab/threads/{thread_id}"
    assert client.get(project, headers=headers(2)).json()["role"] == "editor"
    assert client.get(thread, headers=headers(3)).status_code == 404
    assert client.put(project + "/members", headers=headers(1), json={
        "username": "other-org", "role": "viewer",
    }).status_code == 404
    assert client.put(project + "/members", headers=headers(2), json={
        "username": "bob", "role": "admin",
    }).status_code == 403
    assert client.delete(project + "/members/1", headers=headers(1)).status_code == 409
    result = client.post(thread + "/messages", headers=headers(2), json={
        "text": "和 Alice 确认需求", "client_request_id": str(uuid4()),
    })
    assert result.status_code == 202
    task_id = result.json()["id"]
    output = tmp_path / "report.txt"
    output.write_text("shared report")
    monkeypatch.setattr(collab, "get_storage", lambda: SimpleNamespace(localize=lambda _: output))
    with sessions.begin() as db:
        assert agent_task_service.get_owned(db, task_id, tenant_id=1, user_id=2) is None
        db.add(AgentTaskArtifact(id=1, task_id=task_id, tenant_id=1, name="report.txt",
                                 storage_key="reports/test", source_path="report.txt",
                                 mime="text/plain", kind="file", size_bytes=13))
    assert client.get(thread + "/artifacts/1", headers=headers(2)).text == "shared report"
    client.put(project + "/members", headers=headers(1), json={"username": "bob", "role": "viewer"}).raise_for_status()
    assert client.get(thread, headers=headers(2)).json()["role"] == "viewer"
    assert client.post(thread + "/messages", headers=headers(2), json={
        "text": "不会写入", "client_request_id": str(uuid4()),
    }).status_code == 403
    assert client.delete(project + "/members/2", headers=headers(1)).status_code == 204
    assert client.get(thread + "/artifacts/1", headers=headers(2)).status_code == 404
    assert client.get(thread + "/events", headers=headers(2)).status_code == 404


def test_project_file_upload_search_and_download_recheck_membership(setup, monkeypatch, tmp_path):
    client, _ = setup
    storage = LocalStorage(tmp_path / "files")
    monkeypatch.setattr(collab_file_service, "get_storage", lambda: storage)
    project, _ = create_shared_project(client)
    files = project + "/files"
    request_id = str(uuid4())
    params = {"name": "核对%明细.txt", "client_request_id": request_id}

    def upload():
        return client.post(files, headers=headers(1), params=params, content=b"same payload")

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(lambda _: upload(), range(2)))
    assert [response.status_code for response in results] == [201, 201], [response.text for response in results]
    file = results[0].json()
    assert results[1].json() == file
    assert client.post(files, headers=headers(1), params=params, content=b"different payload").status_code == 409
    viewer_headers = headers(2)
    listed = client.get(files, headers=viewer_headers, params={"q": "%"}).raise_for_status().json()
    assert [item["id"] for item in listed["items"]] == [file["id"]]
    assert listed["items"][0]["can_remove"] is False
    assert client.get(files, headers=viewer_headers, params={"q": "missing"}).json()["items"] == []
    content = files + "/" + file["id"] + "/content"
    response = client.get(content, headers=viewer_headers)
    assert response.content == b"same payload"
    assert response.headers["cache-control"] == "private, no-store"
    assert response.headers["content-disposition"].startswith("attachment; filename*=UTF-8''")
    assert client.delete(files + "/" + file["id"], headers=viewer_headers).status_code == 403
    assert client.get(content, headers=headers(3)).status_code == 404
    client.put(project + "/members", headers=headers(1), json={"username": "bob", "role": "viewer"}).raise_for_status()
    assert client.get(content, headers=viewer_headers).content == b"same payload"
    assert client.post(files, headers=viewer_headers, params=params, content=b"forbidden").status_code == 403
    client.delete(project + "/members/2", headers=headers(1)).raise_for_status()
    assert client.get(files, headers=viewer_headers).status_code == 404
    assert client.get(content, headers=viewer_headers).status_code == 404
    client.delete(files + "/" + file["id"], headers=headers(1)).raise_for_status()
    assert client.get(content, headers=headers(1)).status_code == 404
    assert upload().status_code == 409


def test_project_file_failed_upload_is_retryable(setup, monkeypatch, tmp_path):
    client, _ = setup
    project, _ = create_shared_project(client)
    files = project + "/files"
    storage = LocalStorage(tmp_path / "files")
    monkeypatch.setattr(collab_file_service, "get_storage", lambda: storage)
    monkeypatch.setattr(collab_file_service, "MAX_BYTES", 4)
    params = {"name": "retry.txt", "client_request_id": str(uuid4())}
    assert client.post(files, headers=headers(1), params=params, content=b"12345").status_code == 413
    original = storage.save_stream

    def fails_after_write(*args, **kwargs):
        original(*args, **kwargs)
        raise OSError("fixture write error")

    monkeypatch.setattr(storage, "save_stream", fails_after_write)
    assert client.post(files, headers=headers(1), params=params, content=b"retry"[:4]).status_code == 503
    assert client.get(files, headers=headers(1)).json()["items"] == []
    assert not any(path.is_file() for path in storage.root.rglob("*"))
    monkeypatch.setattr(storage, "save_stream", original)
    assert client.post(files, headers=headers(1), params=params, content=b"okay").status_code == 201


def test_collab_turn_pins_file_and_rechecks_access_before_reading(setup, monkeypatch, tmp_path):
    client, _ = setup
    storage = LocalStorage(tmp_path / "files")
    monkeypatch.setattr(collab_file_service, "get_storage", lambda: storage)
    project, thread_id = create_shared_project(client)
    files = project + "/files"

    def upload(content):
        return client.post(files, headers=headers(1), params={"name": "库存.txt", "client_request_id": str(uuid4())},
                           content=content).raise_for_status().json()["id"]

    v1 = upload(b"FIRST-VERSION")
    thread = f"/collab/threads/{thread_id}"
    request = {"text": "核对库存", "file_ids": [v1], "client_request_id": str(uuid4())}
    turn_id = client.post(thread + "/messages", headers=headers(2), json=request).raise_for_status().json()["id"]
    v2 = upload(b"SECOND-VERSION")
    assert client.post(thread + "/messages", headers=headers(2), json={**request, "file_ids": [v2]}).status_code == 409
    assert client.get(thread, headers=headers(1)).json()["turns"][0]["files"][0]["id"] == v1
    context = service._authorized_turn_files(turn_id)
    assert "FIRST-VERSION" in context and "SECOND-VERSION" not in context
    client.delete(project + "/members/2", headers=headers(1)).raise_for_status()
    with pytest.raises(HTTPException) as denied:
        service._authorized_turn_files(turn_id)
    assert denied.value.status_code == 404


def test_repository_jobs_isolate_diff_and_require_reviewed_publication(setup, monkeypatch):
    client, sessions = setup
    monkeypatch.setattr(repositories, "SessionLocal", sessions)
    monkeypatch.setattr(repositories, "enabled", lambda: True)
    monkeypatch.setattr(repositories.github, "publish_configured", lambda: True)
    monkeypatch.setattr(repositories.github, "resolve_base", lambda *_: "a" * 40)
    denied = set()

    def access(_db, _tenant, user, repo, **kwargs):
        if user in denied or repo != "example/project":
            raise HTTPException(403, "GitHub access denied")
        return {"id": 90, "full_name": repo, "default_branch": "main"}, "fixture-token"

    monkeypatch.setattr(repositories.github, "access_repo", access)
    zipped = io.BytesIO()
    with ZipFile(zipped, "w") as archive:
        archive.writestr("project-fixture/main.py", "version = 0\n")
    monkeypatch.setattr(repositories.github, "fetch_archive", lambda *_: zipped.getvalue())

    def changes(spec, files):
        assert files["main.py"][0] == "version = 0\n"
        return [{"path": "main.py", "content": f'version = {spec["instruction"]}\n', "mode": "100644"}]

    monkeypatch.setattr(repositories, "_request_changes", changes)

    def sandbox(_image, _job_id, archive, changes, profile, keep_running):
        keep_running()
        return repositories.sandbox.run_worker({"archive": base64.b64encode(archive).decode(), "changes": changes, "profile": profile})

    monkeypatch.setattr(repositories.sandbox, "run_docker", sandbox)
    published = []

    def publish(job, repo_id, changes, *, check_allowed):
        check_allowed()
        assert repo_id == 90 and changes == [{"path": "main.py", "content": "version = 1\n", "mode": "100644"}]
        published.append(job.patch_digest)
        return "https://github.com/example/project/pull/9"

    monkeypatch.setattr(repositories.github, "create_draft", publish)
    project, thread_id = create_shared_project(client)
    path = f"/collab/threads/{thread_id}/repository-jobs"
    repo = {"repository": "https://github.com/example/project", "branch": "main"}
    assert client.put(project + "/repository", headers=headers(2), json=repo).status_code == 403
    client.put(project + "/repository", headers=headers(1), json=repo).raise_for_status()
    ids = []
    for instruction in ("1", "2", "3"):
        body = {"instruction": instruction, "paths": ["main.py"], "client_request_id": str(uuid4())}
        response = client.post(path, headers=headers(1), json=body).raise_for_status().json()
        assert client.post(path, headers=headers(1), json=body).json()["id"] == response["id"]
        ids.append(response["id"])
    client.post(path + "/" + ids[2] + "/cancel", headers=headers(1)).raise_for_status()
    repositories._claim_and_run()
    repositories._claim_and_run()
    first = client.get(path + "/" + ids[0], headers=headers(2)).raise_for_status().json()
    second = client.get(path + "/" + ids[1], headers=headers(2)).raise_for_status().json()
    assert first["status"] == second["status"] == "ready", [first, second]
    assert "+version = 1" in first["patch"] and "+version = 2" in second["patch"]
    assert first["base_sha"] == second["base_sha"] == "a" * 40 and first["patch_digest"] != second["patch_digest"]
    assert client.get(path + "/" + ids[2], headers=headers(1)).json()["status"] == "cancelled"
    assert client.get(path + "/" + ids[0] + "/patch", headers=headers(2)).content.decode() == first["patch"]
    publication = path + "/" + ids[0] + "/draft-pr"
    assert client.post(publication, headers=headers(1), json={"patch_digest": "0" * 64}).status_code == 409
    assert not published
    approval = {"patch_digest": first["patch_digest"]}
    assert client.post(publication, headers=headers(2), json=approval).status_code == 403
    assert client.post(publication, headers=headers(1), json=approval).raise_for_status().json()["status"] == "published"
    assert client.post(publication, headers=headers(1), json=approval).raise_for_status().json()["status"] == "published"
    assert published == [first["patch_digest"]]
    denied.add(2)
    assert client.get(path, headers=headers(2)).json()["items"] == []
    assert client.get(path + "/" + ids[0] + "/patch", headers=headers(2)).status_code == 403


def test_draft_pr_adapter_checks_base_and_recovers_lost_github_ack(monkeypatch):
    github = repositories.github
    job = SimpleNamespace(repository="owner/repo", id="f" * 32, branch="main", base_sha="a" * 40,
                          created_at=datetime(2026, 12, 2), test_status="passed")
    monkeypatch.setattr(github, "_installation_token", lambda repo, repo_id: "fixture-token")
    state = {"base": "b" * 40, "ref": None, "pr": None, "writes": []}

    def request(method, path, token, **kwargs):
        if method == "POST":
            state["writes"].append(path)
        if path.endswith("/branches/main"):
            return {"commit": {"sha": state["base"]}}
        if path.endswith("/pulls") and method == "GET":
            return [state["pr"]] if state["pr"] else []
        if path.endswith("/git/commits/" + job.base_sha):
            return {"tree": {"sha": "old-tree"}}
        if path.endswith("/git/blobs"):
            return {"sha": "new-blob"}
        if path.endswith("/git/trees"):
            return {"sha": "new-tree"}
        if path.endswith("/git/commits"):
            return {"sha": "new-commit"}
        if "/git/ref/heads/" in path:
            if not state["ref"]:
                raise HTTPException(403, "fixture missing ref")
            return state["ref"]
        if path.endswith("/git/refs"):
            assert kwargs["json"]["ref"] == "refs/heads/codex/collab-" + job.id
            state["ref"] = {"object": {"sha": kwargs["json"]["sha"]}}
            return state["ref"]
        if path.endswith("/pulls") and method == "POST":
            assert kwargs["json"]["draft"] is True and kwargs["json"]["base"] == "main"
            state["pr"] = {"number": 90, "head": {"sha": "new-commit"}}
            raise HTTPException(503, "response was lost")
        raise AssertionError(path)

    monkeypatch.setattr(github, "_request", request)
    changes = [{"content": "pass\n", "mode": "100644", "path": "main.py"}]
    with pytest.raises(HTTPException) as stale:
        github.create_draft(job, 17, changes, check_allowed=lambda: None)
    assert stale.value.status_code == 409 and not state["writes"]
    state["base"] = job.base_sha
    with pytest.raises(HTTPException) as lost:
        github.create_draft(job, 17, changes, check_allowed=lambda: None)
    assert lost.value.status_code == 503
    assert github.create_draft(job, 17, changes, check_allowed=lambda: None) == "https://github.com/owner/repo/pull/90"
    assert state["writes"].count("/repos/owner/repo/git/refs") == 1
    assert state["writes"].count("/repos/owner/repo/pulls") == 1


def test_project_archive_remains_after_source_is_deleted(setup, monkeypatch, tmp_path):
    client, sessions = setup
    project, thread_id = create_shared_project(client)
    thread_path = f"/collab/threads/{thread_id}"
    storage = LocalStorage(tmp_path / "files")
    monkeypatch.setattr(collab_file_service, "get_storage", lambda: storage)
    another = client.post(project + "/threads", headers=headers(1), json={"title": "另一轮"}).json()["id"]
    task_id = client.post(thread_path + "/messages", headers=headers(1), json={
        "text": "生成报告", "client_request_id": str(uuid4()),
    }).raise_for_status().json()["id"]
    storage.save_bytes("results/task.txt", b"persisted archive")
    with sessions.begin() as db:
        db.add(AgentTaskArtifact(id=1, task_id=task_id, tenant_id=1, name="报告.txt", kind="file", mime="text/plain",
                                 size_bytes=17, storage_key="results/task.txt", source_path="task.txt"))
    archive = thread_path + "/artifacts/1/archive"
    assert client.post(f"/collab/threads/{another}/artifacts/1/archive", headers=headers(1)).status_code == 404
    first = client.post(archive, headers=headers(2)).raise_for_status().json()
    second = client.post(archive, headers=headers(1)).raise_for_status().json()
    assert first["id"] == second["id"]
    assert (first["source_thread_id"], first["source_artifact_id"]) == (thread_id, 1)
    storage.delete("results/task.txt")
    with sessions.begin() as db:
        db.delete(db.get(AgentTaskArtifact, 1))
    path = project + "/files/" + first["id"] + "/content"
    assert client.get(path, headers=headers(1)).content == b"persisted archive"
    assert client.post(archive, headers=headers(1)).raise_for_status().json()["id"] == first["id"]


def test_local_team_result_is_shared_once_without_dispatching(setup):
    client, sessions = setup
    project, thread_id = create_shared_project(client)
    thread = f"/collab/threads/{thread_id}"
    url = thread + "/local-team-results"
    body = {"text": "整理采购资料", "result": "本地团队报告", "client_request_id": str(uuid4())}
    first = client.post(url, headers=headers(2), json=body)
    assert first.status_code == 201, first.text
    assert client.post(url, headers=headers(2), json=body).json() == first.json()
    assert client.post(url, headers=headers(2), json={**body, "result": "其他结果"}).status_code == 409
    assert client.post(url, headers=headers(3), json=body).status_code == 404
    [turn] = client.get(thread, headers=headers(1)).json()["turns"]
    assert (turn["source"], turn["status"], turn["result"]) == ("local-team", "completed", body["result"])
    assert not turn["can_stop"] and not turn["can_retry"]
    with sessions() as db:
        assert service._candidate_tasks(db) == []
    client.put(project + "/members", headers=headers(1), json={"username": "bob", "role": "viewer"}).raise_for_status()
    assert client.post(url, headers=headers(2), json=body).status_code == 403
    ordinary = client.post(thread + "/messages", headers=headers(1), json={
        "text": "普通共享任务", "client_request_id": str(uuid4()),
    })
    assert ordinary.status_code == 202, ordinary.text
    with sessions() as db:
        assert service._candidate_tasks(db) == [ordinary.json()["id"]]


def test_concurrent_messages_and_idempotent_replay(setup):
    client, sessions = setup
    _, thread_id = create_shared_project(client)
    thread = f"/collab/threads/{thread_id}"
    requests = [(actor, {"text": f"message-{actor}", "client_request_id": str(uuid4())}) for actor in (1, 2)]

    def send(item):
        actor, body = item
        return client.post(thread + "/messages", headers=headers(actor), json=body).raise_for_status().json()

    with ThreadPoolExecutor(max_workers=3) as executor:
        first, second, duplicate = list(executor.map(send, [*requests, requests[0]]))
    assert first == duplicate
    assert {first["position"], second["position"]} == {0, 1}
    snapshot = client.get(thread, headers=headers(2)).json()
    assert [turn["position"] for turn in snapshot["turns"]] == [0, 1]
    assert {turn["author"] for turn in snapshot["turns"]} == {"alice", "bob"}
    res = client.post(thread + "/messages", headers=headers(1), json={**requests[0][1], "text": "changed"})
    assert res.status_code == 409
    with sessions() as db:
        [head] = service._candidate_tasks(db)
        assert head == snapshot["turns"][0]["id"]
        assert service._claim(db, head) is not None
        assert service._claim(db, head) is None
        assert service._candidate_tasks(db) == []


@pytest.mark.asyncio
async def test_reconnect_and_in_flight_revocation(setup):
    client, sessions = setup
    project, thread_id = create_shared_project(client)
    actor_id = 2

    async def still_connected():
        return False

    with sessions() as db:
        actor = db.get(User, actor_id)
        request = SimpleNamespace(headers={}, is_disconnected=still_connected)
        stream = await collab.thread_events(thread_id, request, db, actor)
    first = await anext(stream.body_iterator)
    assert "event: snapshot" in first
    cursor = first.splitlines()[0].split(": ", 1)[1]
    await stream.body_iterator.aclose()

    # The old cursor does not hide the queued message on reconnect.
    client.post(f"/collab/threads/{thread_id}/messages", headers=headers(1), json={
        "text": "排队时客户端已断开", "client_request_id": str(uuid4()),
    }).raise_for_status()
    with sessions() as db:
        request = SimpleNamespace(headers={"last-event-id": cursor}, is_disconnected=still_connected)
        stream = await collab.thread_events(thread_id, request, db, db.get(User, actor_id))
    assert "排队时客户端已断开" in await anext(stream.body_iterator)
    client.delete(project + "/members/2", headers=headers(1)).raise_for_status()
    assert "event: revoked" in await anext(stream.body_iterator)
    with pytest.raises(StopAsyncIteration):
        await anext(stream.body_iterator)


@pytest.mark.asyncio
async def test_dispatch_timeout_reuses_engine_key_and_restores_context(setup, monkeypatch):
    client, sessions = setup
    _, thread_id = create_shared_project(client)
    thread = f"/collab/threads/{thread_id}"
    for actor, text in [(1, "我提供前文"), (2, "请继续")]:
        client.post(thread + "/messages", headers=headers(actor), json={
            "text": text, "client_request_id": str(uuid4()),
        }).raise_for_status()
    captured = []
    accepted = {}

    def respond(request):
        if request.url.path.endswith("capabilities"):
            return httpx.Response(200, json={"shared_run_idempotency": True})
        if request.method == "GET":
            run = accepted.get(request.url.path.rsplit("/", 1)[-1])
            return httpx.Response(200, json=run) if run else httpx.Response(404)
        payload = json.loads(request.content)
        captured.append(payload)
        if payload.get("session_id"):
            return httpx.Response(404)
        run_id = f"run-collab-{UUID(payload['shared_request_id']).hex}"
        accepted[run_id] = {"id": run_id, "session_id": f"session-{len(captured)}"}
        if len(captured) == 1:
            raise httpx.ReadTimeout("response lost", request=request)
        return httpx.Response(202, json=accepted[run_id])

    monkeypatch.setattr(service, "make_client", lambda target:
                        httpx.AsyncClient(base_url=target.base_url, transport=httpx.MockTransport(respond)))
    monkeypatch.setattr(agent_task_service, "start_watcher", lambda *_: None)
    with sessions() as db:
        first, = service._candidate_tasks(db)
    await service._dispatch(first)
    with sessions.begin() as db:
        assert service._candidate_tasks(db) == []
        db.get(AgentTask, first).collab_dispatch_after = 0
    await service._dispatch(first)
    with sessions() as db:
        assert service._candidate_tasks(db) == []
        agent_task_service.finalize(db, first, status=TASK_STATUS_COMPLETED, result="上一条结论")
        second, = service._candidate_tasks(db)
    await service._dispatch(second)
    assert len(captured) == 3  # one first submission, plus session-expired POST and recovery POST
    assert captured[0]["owner"] == captured[-1]["owner"]
    assert captured[-2]["session_id"] == "session-1"
    assert captured[-2]["shared_request_id"] == captured[-1]["shared_request_id"]
    assert "上一条结论" in captured[-1]["input"]
    assert captured[-1]["context"]["security"]["memory"] == {"recall": False, "capture": False}
    assert "user_id" not in captured[-1]["context"]

def test_queue_cancel_and_idempotent_retry(setup):
    client, sessions = setup
    _, thread_id = create_shared_project(client)
    thread = f"/collab/threads/{thread_id}"
    queued = client.post(thread + "/messages", headers=headers(2), json={
        "text": "queued", "client_request_id": str(uuid4()),
    }).raise_for_status().json()["id"]
    task = thread + f"/turns/{queued}"
    ready = client.get(thread, headers=headers(2)).json()["turns"][0]
    assert ready["queue_position"] == 1 and ready["can_stop"]
    assert client.post(task + "/stop", headers=headers(2)).raise_for_status().json()["status"] == "stopped"
    assert client.post(task + "/stop", headers=headers(2)).raise_for_status().json()["status"] == "stopped"
    with sessions() as db:
        assert service._candidate_tasks(db) == []
    attempts = [
        client.post(task + "/retry", headers=headers(2), json={"client_request_id": str(uuid4())})
        .raise_for_status().json() for _ in range(2)
    ]
    assert attempts[0] == attempts[1] and attempts[0]["id"] != queued
    rows = client.get(thread, headers=headers(2)).json()["turns"]
    assert not rows[0]["can_retry"] and rows[1]["retry_of_id"] == queued


def test_board_conflict_transfer_and_revoke_assignee(setup):
    client, _ = setup
    project, thread_id = create_shared_project(client)
    thread = f"/collab/threads/{thread_id}"
    update = {"expected_version": 0, "board_status": "in_progress", "assignee_id": 1, "due_on": "2027-01-10"}
    assert client.patch(thread + "/card", headers=headers(1), json=update).raise_for_status().json()["card_version"] == 1
    assert client.patch(thread + "/card", headers=headers(2), json=update).status_code == 409
    update.update(expected_version=1, assignee_id=2)
    assert client.patch(thread + "/card", headers=headers(1), json=update).status_code == 422
    update["note"] = "已完成第一段，请继续交付。"
    assert client.patch(thread + "/card", headers=headers(1), json=update).raise_for_status().json()["card_version"] == 2
    history = client.get(thread, headers=headers(2)).json()["handoffs"]
    assert history[0]["from_user"] == "alice" and history[0]["to_user"] == "bob"
    assert history[0]["note"] == update["note"]
    client.put(project + "/members", headers=headers(1), json={
        "username": "bob", "role": "viewer",
    }).raise_for_status()
    assert client.get(thread, headers=headers(2)).json()["thread"]["assignee_id"] is None
    assert client.patch(thread + "/card", headers=headers(2), json=update).status_code == 403

@pytest.mark.asyncio
async def test_shared_watcher_preserves_approval_through_disconnect(setup, monkeypatch):
    client, sessions = setup
    _, thread_id = create_shared_project(client)
    thread = f"/collab/threads/{thread_id}"
    task_id = client.post(thread + "/messages", headers=headers(1), json={
        "text": "await approval", "client_request_id": str(uuid4()),
    }).raise_for_status().json()["id"]
    run_id = "run-collab-" + uuid4().hex
    with sessions() as db:
        agent_task_service.mark_running(db, task_id, run_id=run_id, session_id="session")
        agent_task_service.set_pending_input(db, task_id, {"kind": "approval", "request_id": "approval"})
        task = db.get(AgentTask, task_id)
        target = service.resolve_run_target(db, task)
    available = False

    def engine_reply(request):
        if request.url.path.endswith("/events"):
            return httpx.Response(503)
        if not available:
            return httpx.Response(503)
        return httpx.Response(200, json={"status": "failed", "error": "引擎重启，运行中断"})

    monkeypatch.setattr(agent_task_service, "SessionLocal", sessions)
    monkeypatch.setattr(agent_task_service, "make_client", lambda *args, **kwargs: httpx.AsyncClient(
        base_url=target.base_url, transport=httpx.MockTransport(engine_reply),
    ))
    await agent_task_service._consume_run_events(task_id, target, run_id, lease_lost=asyncio.Event())
    state = client.get(thread, headers=headers(1)).json()["turns"][0]
    assert state["status"] == "running" and state["pending_input"]["request_id"] == "approval"
    available = True
    await agent_task_service._consume_run_events(task_id, target, run_id, lease_lost=asyncio.Event())
    state = client.get(thread, headers=headers(1)).json()["turns"][0]
    assert state["status"] == "failed" and state["pending_input"] is None
    assert state["error"] == "引擎重启，运行中断"
