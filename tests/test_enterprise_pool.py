"""学校端发布上传企业端公共池、公共池同步与市场合并测试。"""
from __future__ import annotations

import hashlib
import io
import json
import tarfile
import zipfile
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.deps import get_current_active_user, get_db
from app.api.v1.endpoints import school_market as school_market_router
from app.core.config import settings
from app.db.base_class import Base
from app.models.connector_market import ConnectorMarketItem
from app.models.expert_market import ExpertMarketItem, ExpertMarketVersion
from app.models.skill_market import SkillMarketItem
from app.models.tenant import Tenant, TenantMember
from app.models.user import User
from app.services import (
    connector_market_service,
    enterprise_pool_client,
    expert_market_service,
    school_market as school_market_service,
    school_pool_sync,
    skill_market_service,
)
from app.services.permission_service import PermissionContext
from app.services.storage.local import LocalStorage


def _expert_package(bundle="school-demo", version="1.0.0", name="公共池专家") -> bytes:
    plugin = {
        "format": "enjiu-expert-1",
        "bundle": bundle,
        "version": version,
        "displayName": name,
        "displayDescription": "来自学校上传的专家",
        "profession": "教研",
        "agentName": "main",
        "agents": ["main"],
        "skills": [],
        "permissions": {"tools": [], "connectors": [], "limits": {}},
    }
    files = {
        "plugin.json": json.dumps(plugin, ensure_ascii=False).encode(),
        "agents/main.md": "你是公共池专家。".encode(),
    }
    target = io.BytesIO()
    with tarfile.open(fileobj=target, mode="w:gz") as archive:
        for path, content in files.items():
            info = tarfile.TarInfo(path)
            info.size = len(content)
            archive.addfile(info, io.BytesIO(content))
    return target.getvalue()


def _skill_package(name="公共池技能") -> bytes:
    target = io.BytesIO()
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(
            "SKILL.md",
            f"---\nslug: origin-skill\nname: {name}\ndescription: 来自学校上传的技能\nversion: 1.0.0\n---\n执行技能说明。\n",
        )
    return target.getvalue()


def _connector_package(name="公共池连接器") -> bytes:
    plugin = {
        "name": "origin-connector",
        "version": "1.0.0",
        "description": "来自学校上传的连接器",
        "extensions": {"ai.enjiu": {"displayName": name, "allowedTools": ["query"]}},
    }
    mcp = {"mcpServers": {"demo": {"url": "https://example.com/mcp"}}}
    target = io.BytesIO()
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("plugin.json", json.dumps(plugin, ensure_ascii=False))
        archive.writestr("mcp.json", json.dumps(mcp))
    return target.getvalue()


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
            Tenant(id=1, name="青禾学校", is_default=True),
            User(id=1, username="admin", hashed_password="x", is_active=True, tenant_id=1),
            TenantMember(tenant_id=1, user_id=1, role="owner"),
        ])
        db.commit()
    storage = LocalStorage(tmp_path / "storage")
    for module in (school_pool_sync, school_market_service, expert_market_service, skill_market_service, connector_market_service):
        monkeypatch.setattr(module, "get_storage", lambda: storage)
    monkeypatch.setattr(settings, "ENTERPRISE_API_BASE_URL", "https://enterprise.example.test")
    monkeypatch.setattr(settings, "ENTERPRISE_TENANT_CODE", "school-test")
    monkeypatch.setattr(settings, "ENTERPRISE_TENANT_SECRET", "secret")
    monkeypatch.setattr(settings, "ENTERPRISE_POOL_SYNC_TTL_SECONDS", 60)

    app = FastAPI()
    app.include_router(school_market_router.router, prefix="/api/v1")

    def override_db():
        with Session() as db:
            yield db

    def override_user():
        with Session() as db:
            return db.get(User, 1)

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_current_active_user] = override_user
    with TestClient(app) as client:
        yield SimpleNamespace(client=client, session=Session, storage=storage)
    engine.dispose()


def test_upload_only_published_items_and_record_status(env, monkeypatch):
    client = env.client
    created = client.post("/api/v1/school-market/items", json={
        "kind": "expert",
        "name": "上传测试专家",
        "config": {"name": "上传测试专家", "description": "说明", "instructions": "你是上传测试专家。"},
    })
    assert created.status_code == 201, created.text
    item = created.json()
    slug = item["slug"]
    revision = item["revision"]
    assert item["enterprise_status"] == "not_uploaded"
    assert client.post(f"/api/v1/school-market/items/{slug}/upload-enterprise").status_code == 409

    published = client.post(f"/api/v1/school-market/items/{slug}/publish", json={"revision": revision})
    assert published.status_code == 200, published.text
    version = published.json()["version"]
    assert version.startswith("1.0.")

    captured = {}

    def fake_upload(**kwargs):
        captured.update(kwargs)
        return {"id": "pool-" + "a" * 32, "version": version, "created": True}

    monkeypatch.setattr(enterprise_pool_client, "upload_capability", fake_upload)
    uploaded = client.post(f"/api/v1/school-market/items/{slug}/upload-enterprise")
    assert uploaded.status_code == 200, uploaded.text
    body = uploaded.json()
    assert body["enterprise_status"] == "uploaded"
    assert body["enterprise_version"] == version
    assert body["enterprise_pool_id"] == "pool-" + "a" * 32
    assert captured["kind"] == "expert"
    assert captured["version"] == version
    assert captured["origin_slug"] == slug
    assert captured["package"]
    assert "credential" not in json.dumps(captured["metadata"])

    edited = client.put(f"/api/v1/school-market/items/{slug}", json={
        "name": "上传测试专家", "description": "说明 2", "instructions": "你是上传测试专家。",
        "revision": published.json()["revision"],
    })
    assert edited.status_code == 200
    assert client.post(f"/api/v1/school-market/items/{slug}/upload-enterprise").status_code == 409
    republished = client.post(f"/api/v1/school-market/items/{slug}/publish", json={"revision": edited.json()["revision"]})
    assert republished.status_code == 200
    assert republished.json()["enterprise_status"] == "outdated"


def test_sync_pool_items_visible_to_all_and_dedupe_own_source(env, monkeypatch):
    pool_expert = "pool-" + "1" * 32
    pool_skill = "pool-" + "2" * 32
    pool_connector = "pool-" + "3" * 32
    packages = {
        pool_expert: _expert_package(),
        pool_skill: _skill_package(),
        pool_connector: _connector_package(),
    }
    items = {
        pool_expert: {
            "id": pool_expert, "kind": "expert", "name": "公共池专家",
            "description": "来自学校上传", "category": "教研", "tags": ["公共池"],
            "sourceSchoolCode": "other-school", "sourceSchoolName": "另一所学校",
            "originSlug": "school-other", "latestVersion": "1.0.0",
            "versions": [{
                "version": "1.0.0", "sha256": hashlib.sha256(packages[pool_expert]).hexdigest(),
                "size": len(packages[pool_expert]), "metadata": {}, "uploadedAt": "2026-12-18 10:00",
            }],
        },
        pool_skill: {
            "id": pool_skill, "kind": "skill", "name": "公共池技能",
            "description": "来自学校上传", "category": "教学", "tags": [],
            "sourceSchoolCode": "other-school", "sourceSchoolName": "另一所学校",
            "originSlug": "school-other-skill", "latestVersion": "1.0.0",
            "versions": [{
                "version": "1.0.0", "sha256": hashlib.sha256(packages[pool_skill]).hexdigest(),
                "size": len(packages[pool_skill]), "metadata": {}, "uploadedAt": "2026-12-18 10:00",
            }],
        },
        pool_connector: {
            "id": pool_connector, "kind": "connector", "name": "公共池连接器",
            "description": "来自学校上传", "category": "数据", "tags": [],
            "sourceSchoolCode": "other-school", "sourceSchoolName": "另一所学校",
            "originSlug": "school-other-connector", "latestVersion": "1.0.0",
            "versions": [{
                "version": "1.0.0", "sha256": hashlib.sha256(packages[pool_connector]).hexdigest(),
                "size": len(packages[pool_connector]), "metadata": {}, "uploadedAt": "2026-12-18 10:00",
            }],
        },
    }
    monkeypatch.setattr(enterprise_pool_client, "get_pool_item", lambda pool_id: items[pool_id])
    monkeypatch.setattr(enterprise_pool_client, "download_pool_package", lambda pool_id, version: packages[pool_id])

    with env.session() as db:
        school_pool_sync.sync_pool_item(db, items[pool_expert])
        school_pool_sync.sync_pool_item(db, items[pool_skill])
        school_pool_sync.sync_pool_item(db, items[pool_connector])

    ctx = PermissionContext(user_id=1, tenant_id=1, org_scopes=frozenset(), tenant_role="admin")
    with env.session() as db:
        experts = expert_market_service.list_items(db, ctx)
        skills = skill_market_service.list_items(db, ctx)
        connectors = connector_market_service.list_items(db, ctx)
        assert any(item["bundle"] == pool_expert and item["source"] == "pool"
                   and item["source_school_name"] == "另一所学校" for item in experts["items"])
        assert any(item["slug"] == pool_skill and item["source"] == "pool" for item in skills["items"])
        assert any(item["slug"] == pool_connector and item["source"] == "pool" for item in connectors["items"])

        expert_row = db.scalar(select(ExpertMarketItem).where(ExpertMarketItem.bundle == pool_expert))
        assert expert_row is not None and expert_row.tenant_id is None and expert_row.origin_kind == "pool"
        expert_version = db.scalar(select(ExpertMarketVersion).where(
            ExpertMarketVersion.item_id == expert_row.id, ExpertMarketVersion.semver == "1.0.0"
        ))
        assert expert_version is not None
        handle = env.storage.open(expert_version.storage_key)
        try:
            normalized = handle.read()
        finally:
            handle.close()
        with tarfile.open(fileobj=io.BytesIO(normalized), mode="r:gz") as archive:
            plugin_handle = archive.extractfile("plugin.json")
            assert plugin_handle is not None
            plugin = plugin_handle.read()
        assert json.loads(plugin)["bundle"] == pool_expert

        download_version, download_handle = expert_market_service.download(db, ctx, pool_expert, "1.0.0")
        try:
            assert download_version.sha256 == hashlib.sha256(download_handle.read()).hexdigest()
        finally:
            download_handle.close()

        monkeypatch.setattr(settings, "ENTERPRISE_TENANT_CODE", "other-school")
        deduped = expert_market_service.list_items(db, ctx)
        assert all(item["bundle"] != pool_expert for item in deduped["items"])
        monkeypatch.setattr(settings, "ENTERPRISE_TENANT_CODE", "school-test")
        restored = expert_market_service.list_items(db, ctx)
        assert any(item["bundle"] == pool_expert for item in restored["items"])

    with env.session() as db:
        assert db.scalar(select(SkillMarketItem).where(SkillMarketItem.slug == pool_skill)) is not None
        assert db.scalar(select(ConnectorMarketItem).where(ConnectorMarketItem.slug == pool_connector)) is not None
