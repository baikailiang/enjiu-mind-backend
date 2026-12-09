from __future__ import annotations

import hashlib
import io
import json
import zipfile

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.api.deps import get_current_active_user, get_permission_context, require_org_admin
from app.api.v1.endpoints import skill_market
from app.db.base_class import Base
from app.db.session import get_db
from app.models.skill_market import SkillMarketInstall, SkillMarketItem, SkillMarketVersion
from app.models.user import User
from app.services.permission_service import PermissionContext
from app.services.skill_market_service import MAX_FILE, MAX_PACKAGE, SkillMarketError, _parse_package
from app.services.storage.local import LocalStorage


def skill_md(
    slug: str = "demo-skill",
    version: str = "1.0.0",
    *,
    description: str = "核对合同条款与金额。",
    allowed_tools: str = "read_text web_search",
) -> str:
    return (
        "---\n"
        f"name: {slug}\n"
        f"description: {description}\n"
        f"version: {version}\n"
        f"allowed-tools: {allowed_tools}\n"
        "---\n\n"
        f"# {slug}\n\n"
        "1. 读取合同正文；\n"
        "2. 逐条核对金额、交期与违约责任。\n"
    )


def symlink_entry(name: str) -> tuple[zipfile.ZipInfo, bytes]:
    info = zipfile.ZipInfo(name)
    info.external_attr = 0o120777 << 16
    return info, b"../../outside"


def make_package(
    slug: str = "demo-skill",
    version: str = "1.0.0",
    *,
    skill_text: str | None = None,
    omit_skill_md: bool = False,
    extra_files: dict[str, bytes] | None = None,
    extra_entries: list[tuple[zipfile.ZipInfo, bytes]] | None = None,
) -> bytes:
    files: dict[str, bytes] = {
        "resources/guide.md": "核对规则：金额、交期、违约条款。".encode(),
    }
    if not omit_skill_md:
        files["SKILL.md"] = (skill_text if skill_text is not None else skill_md(slug, version)).encode()
    files.update(extra_files or {})
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in files.items():
            archive.writestr(name, content)
        for info, content in extra_entries or []:
            archive.writestr(info, content)
    return buffer.getvalue()


@pytest.fixture
def fixture(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'skill-market.sqlite'}")
    Base.metadata.create_all(engine, tables=[
        User.__table__,
        SkillMarketItem.__table__,
        SkillMarketVersion.__table__,
        SkillMarketInstall.__table__,
    ])
    session = sessionmaker(bind=engine)
    with session() as db:
        db.add_all([
            User(id=1, username="admin", tenant_id=1, hashed_password="unused"),
            User(id=2, username="member", tenant_id=1, hashed_password="unused"),
            User(id=3, username="other", tenant_id=2, hashed_password="unused"),
            User(id=4, username="root", tenant_id=1, is_superuser=True, hashed_password="unused"),
        ])
        db.commit()

    storage = LocalStorage(tmp_path / "storage")
    monkeypatch.setattr("app.services.skill_market_service.get_storage", lambda: storage)

    def database():
        with session() as db:
            yield db

    def context(request: Request):
        return PermissionContext(
            user_id=int(request.headers.get("x-test-user", "1")),
            tenant_id=int(request.headers.get("x-test-tenant", "1")),
            is_superuser=request.headers.get("x-test-superuser") == "1",
            tenant_role="admin",
        )

    def admin(request: Request):
        return context(request)

    app = FastAPI()
    app.include_router(skill_market.router)
    app.dependency_overrides[get_db] = database
    app.dependency_overrides[get_permission_context] = context
    app.dependency_overrides[get_current_active_user] = lambda: User(id=1, hashed_password="unused")
    app.dependency_overrides[require_org_admin] = admin
    with TestClient(app, base_url="http://test/skill-market/") as client:
        yield client, session
    engine.dispose()


def publish(
    client,
    data: bytes | None = None,
    headers: dict | None = None,
    superuser: bool = False,
    **form,
):
    merged = dict(headers or {})
    if superuser:
        merged.setdefault("x-test-superuser", "1")
    return client.post(
        "publish",
        data=form,
        headers=merged,
        files={"package": ("skill.zip", data or make_package(), "application/zip")},
    )


def report(client, slug: str = "demo-skill", *, version: str = "1.0.0", device_id: str = "dev-1",
           uninstall: bool = False, headers: dict | None = None):
    return client.post(
        f"items/{slug}/install-report",
        json={"version": version, "device_id": device_id, "uninstall": uninstall},
        headers=headers or {},
    )


def test_market_skill_validates_actions_manifest():
    actions = json.dumps([{
        "id": "score", "description": "Score", "input": "number", "output": "number",
        "script": "param($InputData) return ($InputData * 2)",
        "cases": [{"input": 21, "expected": 42}],
    }]).encode()
    package = _parse_package(make_package(extra_files={"actions.json": actions}))
    assert package.files["actions.json"] == actions

    with pytest.raises(SkillMarketError, match="技能动作清单无效"):
        _parse_package(make_package(extra_files={"actions.json": b'[{"id":"score"}]'}))


def test_publish_list_detail_download_and_config(fixture):
    client, _ = fixture
    payload = make_package()
    response = publish(client, payload, changelog="首个版本", category="法务")
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["created"] is True
    assert body["repeated"] is False
    item = body["item"]
    assert item["slug"] == "demo-skill"
    assert item["visibility"] == "tenant"
    assert item["status"] == "published"
    assert item["latest_version"] == "1.0.0"
    assert item["category"] == "法务"
    version = body["version"]
    assert version["semver"] == "1.0.0"
    assert version["allowed_tools"] == ["read_text", "web_search"]
    assert version["sha256"] == hashlib.sha256(payload).hexdigest()
    assert version["fingerprint"]
    assert version["file_count"] == 2
    assert version["prompt_chars"] > 0
    assert version["published_at"]

    listed = client.get("", params={"q": "合同"}).json()
    assert listed["total"] == 1
    assert listed["items"][0]["slug"] == "demo-skill"
    assert listed["items"][0]["tags"] == []
    assert client.get("", params={"sort": "name"}).json()["total"] == 1
    assert client.get("", params={"sort": "installs"}).json()["total"] == 1

    detail = client.get("items/demo-skill").json()
    assert [row["semver"] for row in detail["versions"]] == ["1.0.0"]
    assert detail["versions"][0]["allowed_tools"] == ["read_text", "web_search"]

    download = client.get("bundles/demo-skill/download", params={"version": "1.0.0"})
    assert download.status_code == 200
    assert download.content == payload
    assert download.headers["content-type"].startswith("application/zip")
    assert client.get("bundles/demo-skill/download").content == payload

    config = client.get("config").json()
    assert config == {
        "catalog": {"max_description": 200, "max_total": 12000},
        "disabled": [],
        "approval_rules": {},
    }


def test_duplicate_version_is_idempotent(fixture):
    client, _ = fixture
    assert publish(client).status_code == 201
    repeated = publish(client)
    assert repeated.status_code == 201, repeated.text
    assert repeated.json()["repeated"] is True
    assert repeated.json()["created"] is False

    changed = publish(client, make_package(skill_text=skill_md() + "\n额外的一段不同内容。"))
    assert changed.status_code == 409, changed.text

    next_version = publish(client, make_package(version="1.1.0"))
    assert next_version.status_code == 201, next_version.text
    assert next_version.json()["item"]["latest_version"] == "1.1.0"
    detail = client.get("items/demo-skill").json()
    assert [row["semver"] for row in detail["versions"]] == ["1.1.0", "1.0.0"]


def test_cross_tenant_isolation_and_public_visibility(fixture):
    client, _ = fixture
    assert publish(client).status_code == 201
    other = {"x-test-user": "3", "x-test-tenant": "2"}
    assert client.get("", headers=other).json()["total"] == 0
    assert client.get("items/demo-skill", headers=other).status_code == 404
    assert client.get("bundles/demo-skill/download", headers=other).status_code == 404
    assert report(client, "demo-skill", headers=other).status_code == 404

    denied = publish(client, make_package(slug="public-skill"), visibility="public")
    assert denied.status_code == 403, denied.text
    allowed = publish(client, make_package(slug="public-skill"), visibility="public", superuser=True)
    assert allowed.status_code == 201, allowed.text
    assert allowed.json()["item"]["visibility"] == "public"
    assert client.get("items/public-skill", headers=other).status_code == 200
    assert client.get("bundles/public-skill/download", headers=other).status_code == 200
    assert [row["slug"] for row in client.get("", headers=other).json()["items"]] == ["public-skill"]
    assert client.get("items/demo-skill", headers=other).status_code == 404


@pytest.mark.parametrize(
    "kwargs",
    [
        pytest.param({"omit_skill_md": True}, id="missing-skill-md"),
        pytest.param({"extra_files": {"../evil.md": b"x"}}, id="traversal"),
        pytest.param({"extra_files": {"/etc/passwd": b"x"}}, id="absolute"),
        pytest.param({"extra_files": {"C:/evil.md": b"x"}}, id="drive"),
        pytest.param({"extra_entries": [symlink_entry("resources/link.md")]}, id="symlink"),
        pytest.param(
            {"extra_files": {f"resources/r{i}.txt": b"x" for i in range(205)}},
            id="too-many-files",
        ),
        pytest.param(
            {"extra_files": {"resources/big.bin": b"0" * (MAX_FILE + 1)}},
            id="file-too-large",
        ),
        pytest.param({"skill_text": "没有 frontmatter 的技能"}, id="bad-manifest"),
        pytest.param({"skill_text": skill_md(allowed_tools="x")[:0]}, id="empty-skill-md"),
    ],
)
def test_rejects_invalid_packages(fixture, kwargs):
    client, _ = fixture
    response = publish(client, make_package(**kwargs))
    assert response.status_code == 400, response.text


def test_rejects_bad_zip_and_oversized_upload(fixture, monkeypatch):
    client, _ = fixture
    assert publish(client, b"not-a-zip").status_code == 400

    # 端点层：上传体积闸门（把上限调小，避免真的构造 24 MiB multipart）
    monkeypatch.setattr(skill_market, "MAX_PACKAGE", 128)
    oversized = publish(client, b"0" * 129)
    assert oversized.status_code == 413, oversized.text

    # 服务层：真实 24 MiB 上限
    from app.services import skill_market_service as svc
    from app.services.skill_market_service import SkillMarketError

    with pytest.raises(SkillMarketError) as excinfo:
        svc._parse_package(b"0" * (MAX_PACKAGE + 1))
    assert excinfo.value.status == 413


def test_install_report_counts_and_uninstall(fixture):
    client, _ = fixture
    assert publish(client).status_code == 201

    assert report(client).json() == {"slug": "demo-skill", "status": "installed", "version": "1.0.0"}
    assert report(client).json()["status"] == "installed"
    assert client.get("items/demo-skill").json()["install_count"] == 1

    first_uninstall = report(client, "demo-skill", uninstall=True).json()
    assert first_uninstall["status"] == "uninstalled"
    assert report(client, "demo-skill", uninstall=True).json()["status"] == "uninstalled"
    assert client.get("items/demo-skill").json()["install_count"] == 0

    assert report(client, "demo-skill", device_id="dev-1").json()["status"] == "installed"
    assert report(client, "demo-skill", device_id="dev-2").json()["status"] == "installed"
    assert client.get("items/demo-skill").json()["install_count"] == 2

    member = {"x-test-user": "2"}
    assert report(client, "demo-skill", device_id="dev-2", headers=member).status_code == 200
    assert client.get("items/demo-skill", headers=member).json()["install_count"] == 3
    listed = client.get("", params={"sort": "installs"}).json()["items"]
    assert listed[0]["install_count"] == 3


def test_config_is_static(fixture):
    client, _ = fixture
    first = client.get("config").json()
    second = client.get("config", headers={"x-test-user": "3", "x-test-tenant": "2"}).json()
    assert first == second
    assert first["catalog"]["max_description"] == 200
    assert first["catalog"]["max_total"] == 12000
    assert first["disabled"] == []
    assert first["approval_rules"] == {}


def test_publish_accepts_explicit_slug_and_version(fixture):
    client, _ = fixture
    chinese = make_package(
        skill_text=(
            "---\n"
            "name: 报价核对\n"
            "description: 核对报价与交期\n"
            "allowed-tools: read_text\n"
            "---\n\n核对报价。\n"
        )
    )
    assert publish(client, chinese).status_code == 400

    created = publish(client, chinese, slug="quote-check", version="1.0.0")
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["item"]["slug"] == "quote-check"
    assert body["item"]["name"] == "报价核对"
    assert body["version"]["semver"] == "1.0.0"

    next_version = publish(client, chinese, slug="quote-check", version="1.0.1")
    assert next_version.status_code == 201, next_version.text
    assert next_version.json()["created"] is False
    assert next_version.json()["item"]["latest_version"] == "1.0.1"
    assert [row["semver"] for row in client.get("items/quote-check").json()["versions"]] == [
        "1.0.1",
        "1.0.0",
    ]

    assert publish(client, chinese, slug="Bad Slug", version="1.0.0").status_code == 400
    assert publish(client, chinese, slug="quote-check", version="1").status_code == 400
