from __future__ import annotations

import io
import json
import tarfile

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.api.deps import get_current_active_user, get_permission_context, require_org_admin
from app.api.v1.endpoints import expert_market
from app.db.base_class import Base
from app.db.session import get_db
from app.models.expert_market import (
    ExpertMarketEntitlement,
    ExpertMarketInstall,
    ExpertMarketItem,
    ExpertMarketRecommendation,
    ExpertMarketVersion,
    ExpertShareCode,
)
from app.models.user import User
from app.services.expert_package import ExpertPackageError, parse_expert_package
from app.services.permission_service import PermissionContext
from app.services.storage.local import LocalStorage


def make_package(
    bundle: str = "demo-expert",
    version: str = "1.0.0",
    *,
    plugin_patch: dict | None = None,
    extra_files: dict[str, bytes] | None = None,
    agent_md: str = "你是报价审核专家，先核对金额再给出结论。",
    skill_md: str = "读取报价表，逐项核对金额、交期与币种。",
) -> bytes:
    plugin = {
        "format": "enjiu-expert-1",
        "bundle": bundle,
        "version": version,
        "displayName": "报价审核专家",
        "profession": "采购与报价",
        "displayDescription": "核对报价金额、交期和币种。",
        "category": "采购",
        "tags": ["报价", "审核"],
        "quickPrompts": ["核对这两份报价"],
        "agentName": "main",
        "agents": ["main"],
        "skills": [{"id": "check", "name": "报价核对", "tools": ["read_text"]}],
        "permissions": {
            "tools": ["read_text", "create_word_report"],
            "connectors": [],
            "limits": {"timeoutSeconds": 900, "maxToolCalls": 48},
        },
    }
    if plugin_patch:
        plugin.update(plugin_patch)
    files: dict[str, bytes] = {
        "plugin.json": json.dumps(plugin, ensure_ascii=False).encode(),
        "agents/main.md": agent_md.encode(),
        "skills/check/SKILL.md": skill_md.encode(),
        "resources/guide.md": "核对规则：金额、交期、币种。".encode(),
    }
    files.update(extra_files or {})
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name, content in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(content)
            archive.addfile(info, io.BytesIO(content))
    return buffer.getvalue()


def test_expert_package_accepts_actions_only_for_packaged_skills():
    actions = json.dumps([{
        "id": "score", "description": "Score", "input": "number", "output": "number",
        "script": "param($InputData) return ($InputData * 2)",
        "cases": [{"input": 21, "expected": 42}],
    }]).encode()
    package = parse_expert_package(make_package(extra_files={"skills/check/actions.json": actions}))
    assert package.bundle == "demo-expert"

    with pytest.raises(ExpertPackageError, match="脚本动作必须属于专家包中的技能"):
        parse_expert_package(make_package(extra_files={"skills/other/actions.json": actions}))
    with pytest.raises(ExpertPackageError, match="技能动作清单无效"):
        parse_expert_package(make_package(extra_files={"skills/check/actions.json": b"{}"}))


@pytest.fixture
def fixture(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'expert.sqlite'}")
    Base.metadata.create_all(engine, tables=[
        User.__table__,
        ExpertMarketItem.__table__,
        ExpertMarketVersion.__table__,
        ExpertMarketEntitlement.__table__,
        ExpertMarketInstall.__table__,
        ExpertShareCode.__table__,
        ExpertMarketRecommendation.__table__,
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
    monkeypatch.setattr("app.services.expert_market_service.get_storage", lambda: storage)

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
    app.include_router(expert_market.router)
    app.dependency_overrides[get_db] = database
    app.dependency_overrides[get_permission_context] = context
    app.dependency_overrides[get_current_active_user] = lambda: User(id=1, hashed_password="unused")
    app.dependency_overrides[require_org_admin] = admin
    with TestClient(app, base_url="http://test/expert-market/") as client:
        yield client, session
    engine.dispose()


def publish(client, data: bytes | None = None, headers: dict | None = None, superuser: bool = True, **form):
    merged = dict(headers or {})
    if superuser:
        merged.setdefault("x-test-superuser", "1")
    return client.post(
        "publish",
        data=form,
        headers=merged,
        files={"package": ("expert.tar.gz", data or make_package(), "application/gzip")},
    )


def test_publish_list_download_and_install_report(fixture):
    client, session = fixture
    payload = make_package()
    response = publish(client, payload, changelog="首个版本")
    assert response.status_code == 201, response.text
    body = response.json()
    bundle = body["item"]["bundle"]
    assert body["version"]["semver"] == "1.0.0"
    assert body["version"]["fingerprint"]
    assert body["item"]["latest_version"] == "1.0.0"

    listed = client.get("", params={"q": "报价"}).json()
    assert listed["total"] == 1
    assert listed["items"][0]["bundle"] == bundle
    assert listed["items"][0]["access_kind"] == "free"

    detail = client.get(f"items/{bundle}").json()
    assert detail["versions"][0]["permissions"]["tools"] == ["read_text", "create_word_report"]
    assert detail["access"]["allowed"] is True

    download = client.get(f"bundles/{bundle}/download", params={"version": "1.0.0"})
    assert download.status_code == 200
    assert download.content == payload

    report = client.post(
        f"items/{bundle}/install-report",
        json={"version": "1.0.0", "device_id": "dev-1"},
    ).json()
    assert report["status"] == "installed"
    assert client.get(f"items/{bundle}").json()["install_count"] == 1
    client.post(f"items/{bundle}/install-report",
                json={"version": "1.0.0", "device_id": "dev-1", "uninstall": True})
    assert client.get(f"items/{bundle}").json()["install_count"] == 0


def test_duplicate_version_and_republish(fixture):
    client, _ = fixture
    assert publish(client).status_code == 201
    repeated = publish(client)
    assert repeated.status_code == 201
    assert repeated.json()["repeated"] is True
    changed = publish(client, make_package(agent_md="另一份不同的提示词内容"))
    assert changed.status_code == 409
    next_version = publish(client, make_package(version="1.1.0"))
    assert next_version.status_code == 201
    assert client.get("items/demo-expert").json()["latest_version"] == "1.1.0"


def test_paid_requires_entitlement(fixture):
    client, session = fixture
    response = publish(client, make_package(), access_kind="subscription")
    assert response.status_code == 201, response.text
    item_id = response.json()["item"]["id"]
    gate = client.post("items/demo-expert/authorize").json()
    assert gate["allowed"] is False
    assert "订阅" in gate["reason"]
    # 安装仍然允许
    assert client.get("bundles/demo-expert/download").status_code == 200

    with session() as db:
        db.add(ExpertMarketEntitlement(tenant_id=1, item_id=item_id, kind="subscription"))
        db.commit()
    assert client.post("items/demo-expert/authorize").json()["allowed"] is True


def test_tenant_isolation_and_disable(fixture):
    client, _ = fixture
    assert publish(client).status_code == 201
    other = {"x-test-user": "3", "x-test-tenant": "2"}
    assert client.get("", headers=other).json()["total"] == 0
    assert client.get("items/demo-expert", headers=other).status_code == 404

    assert client.post("items/demo-expert/disable").status_code == 200
    assert client.get("").json()["total"] == 0
    assert client.get("items/demo-expert").status_code == 404
    assert client.get("bundles/demo-expert/download").status_code == 404


def test_delisted_expert_authorize_requires_installed_device(fixture):
    client, _ = fixture
    assert publish(client).status_code == 201
    assert client.post("items/demo-expert/disable").status_code == 200
    member = {"x-test-user": "2", "x-test-tenant": "1"}

    denied = client.post("items/demo-expert/authorize", json={}, headers=member).json()
    assert denied["allowed"] is False
    assert "已下架" in denied["reason"]

    installed = client.post(
        "items/demo-expert/install-report",
        json={"version": "1.0.0", "device_id": "dev-1"},
        headers=member,
    )
    assert installed.json()["status"] == "installed"
    assert client.post(
        "items/demo-expert/authorize", json={"device_id": "dev-1"}, headers=member
    ).json()["allowed"] is True
    assert client.post(
        "items/demo-expert/authorize", json={"device_id": "dev-2"}, headers=member
    ).json()["allowed"] is False
    # 不传设备时按用户级判断，任意设备安装过即可
    assert client.post(
        "items/demo-expert/authorize", json={}, headers=member
    ).json()["allowed"] is True

    assert client.post(
        "items/demo-expert/install-report",
        json={"version": "1.0.0", "device_id": "dev-1", "uninstall": True},
        headers=member,
    ).json()["status"] == "uninstalled"
    assert client.post(
        "items/demo-expert/authorize", json={"device_id": "dev-1"}, headers=member
    ).json()["allowed"] is False

    other = {"x-test-user": "3", "x-test-tenant": "2"}
    assert client.post(
        "items/demo-expert/authorize", json={}, headers=other
    ).status_code == 404


def test_public_visibility_requires_superuser(fixture):
    client, _ = fixture
    denied = publish(client, make_package(bundle="public-expert"), visibility="public", superuser=False)
    assert denied.status_code == 403
    allowed = publish(
        client, make_package(bundle="public-expert"), visibility="public",
        headers={"x-test-superuser": "1"},
    )
    assert allowed.status_code == 201
    other = {"x-test-user": "3", "x-test-tenant": "2"}
    bundles = [row["bundle"] for row in client.get("", headers=other).json()["items"]]
    assert bundles == ["public-expert"]


@pytest.mark.parametrize(
    "kwargs",
    [
        pytest.param({"plugin_patch": {"expertType": "team", "teamInfo": {"leadAgent": "main"}}}, id="team"),
        pytest.param({"extra_files": {"scripts/run.py": b"print(1)"}}, id="script"),
        pytest.param({"extra_files": {"../evil.md": b"x"}}, id="traversal"),
        pytest.param({"plugin_patch": {"agentName": "other", "agents": ["other"]}}, id="missing-agent"),
        pytest.param({"agent_md": "x" * 60_001}, id="prompt-too-long"),
        pytest.param({"plugin_patch": {"bundle": "Bad_Bundle"}}, id="bad-bundle"),
    ],
)
def test_rejects_invalid_packages(fixture, kwargs):
    client, _ = fixture
    response = publish(client, make_package(**kwargs))
    assert response.status_code == 400, response.text

def test_publish_requires_review_then_approve(fixture):
    client, _ = fixture
    pending = publish(client, make_package(), superuser=False)
    assert pending.status_code == 201, pending.text
    body = pending.json()
    assert body["item"]["status"] == "draft"
    assert body["version"]["status"] == "pending"
    assert client.get("").json()["total"] == 0
    assert client.get("items/demo-expert").status_code == 404

    reviews = client.get("reviews").json()
    assert reviews["total"] == 1
    version_id = reviews["items"][0]["version"]["id"]
    approved = client.post(f"versions/{version_id}/approve", json={"note": "资料完整"})
    assert approved.status_code == 200, approved.text
    assert client.get("").json()["total"] == 1

    rejected = publish(client, make_package(version="1.1.0"), superuser=False)
    rejected_id = rejected.json()["version"]["id"]
    assert client.post(f"versions/{rejected_id}/reject", json={"note": "版本说明不足"}).status_code == 200
    detail = client.get("items/demo-expert").json()
    assert [row["semver"] for row in detail["versions"]] == ["1.0.0"]


def test_share_code_install_intent_and_limits(fixture):
    client, _ = fixture
    assert publish(client).status_code == 201
    created = client.post("share-codes", json={"bundle": "demo-expert", "max_uses": 1}).json()
    assert created["code"]
    assert created["link"].startswith("enjiu://expert/install?code=")
    resolved = client.get(f"share-codes/{created['code']}")
    assert resolved.status_code == 200
    assert resolved.json()["item"]["bundle"] == "demo-expert"
    assert resolved.json()["version"]["semver"] == "1.0.0"
    assert client.get(f"share-codes/{created['code']}").status_code == 410
    other = {"x-test-user": "3", "x-test-tenant": "2"}
    assert client.get(f"share-codes/{created['code']}", headers=other).status_code == 410


def test_recommendations_and_entitlements_admin(fixture):
    client, _ = fixture
    assert publish(client, make_package(bundle="demo-expert"), access_kind="subscription").status_code == 201
    assert publish(client, make_package(bundle="second-expert")).status_code == 201

    saved = client.post("recommendations", json={
        "bundle": "second-expert", "scenario": "采购", "priority": 9, "note": "采购场景首选",
    })
    assert saved.status_code == 200, saved.text
    recommended = client.get("recommendations", params={"scenario": "采购"}).json()["items"]
    assert [row["bundle"] for row in recommended] == ["second-expert"]
    assert recommended[0]["reason"] == "采购场景首选"

    denied = client.post("items/demo-expert/authorize").json()
    assert denied["allowed"] is False
    granted = client.post("items/demo-expert/entitlements", json={"kind": "subscription"})
    assert granted.status_code == 200, granted.text
    assert client.post("items/demo-expert/authorize").json()["allowed"] is True
    listing = client.get("items/demo-expert/entitlements").json()["items"]
    assert len(listing) == 1
    assert client.delete(f"entitlements/{listing[0]['id']}").status_code == 200
    assert client.post("items/demo-expert/authorize").json()["allowed"] is False

    assert client.delete(f"recommendations/{saved.json()['id']}").status_code == 200
