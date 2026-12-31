import io
import zipfile
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.api.v1.endpoints import auth, connector_market, desktop_auth, expert_market, org, school_market, skill_market
from app.core.security import get_password_hash
from app.db.base_class import Base
from app.db.session import get_db
from app.models.connector_market import ConnectorMarketInstall, ConnectorMarketItem, ConnectorMarketVersion
from app.models.desktop_session import DesktopSession
from app.models.expert_market import ExpertMarketEntitlement, ExpertMarketInstall, ExpertMarketItem, ExpertMarketVersion
from app.models.knowledge import KnowledgeBase
from app.models.school_market import SchoolMarketBundledSkill, SchoolMarketDraft, SchoolMarketRelease, SchoolMarketRole
from app.models.skill_market import SkillMarketInstall, SkillMarketItem, SkillMarketVersion
from app.models.tenant import Grant, OrgUnit, Role, Tenant, TenantMember, UserOrgUnit
from app.models.user import User
from app.services import connector_market_service, expert_market_service, school_connector_runtime, skill_market_service
from app.services.storage.local import LocalStorage

PASSWORD = "School-fixture-123!"
ADMIN = "school-admin"
MEMBER = "school-buyer"
OTHER = "school-teacher"
OUTSIDER = "other-school"


def create_fixture(root: Path, monkeypatch=None, port=None):
    engine = create_engine(f"sqlite:///{root / 'school-market.sqlite'}")
    tables = (
        User, Tenant, TenantMember, OrgUnit, UserOrgUnit, Role, Grant, KnowledgeBase,
        DesktopSession, SchoolMarketBundledSkill, SchoolMarketDraft, SchoolMarketRelease, SchoolMarketRole,
        ExpertMarketItem, ExpertMarketVersion, ExpertMarketInstall, ExpertMarketEntitlement,
        SkillMarketItem, SkillMarketVersion, SkillMarketInstall,
        ConnectorMarketItem, ConnectorMarketVersion, ConnectorMarketInstall,
    )
    Base.metadata.create_all(engine, tables=[table.__table__ for table in tables])
    with Session(engine) as db:
        pw = get_password_hash(PASSWORD)
        for uid, name, tenant, role in [(1, ADMIN, 1, "admin"), (2, MEMBER, 1, "member"),
                                         (3, OTHER, 1, "member"), (4, OUTSIDER, 2, "member")]:
            db.add(User(id=uid, username=name, tenant_id=tenant, hashed_password=pw))
            db.add(TenantMember(user_id=uid, tenant_id=tenant, role=role))
        db.add(Role(id=20, tenant_id=1, code="buyer", name="采购人员", scope="org"))
        db.commit()

    def settings_override():
        with Session(engine) as db:
            yield db

    storage = LocalStorage(root / "packages")

    def set_attr(obj, name, value):
        if monkeypatch:
            monkeypatch.setattr(obj, name, value)
        else:
            setattr(obj, name, value)

    for service in (expert_market_service, skill_market_service, connector_market_service):
        set_attr(service, "get_storage", lambda: storage)
    app = FastAPI()
    app.dependency_overrides[get_db] = settings_override
    for module in (auth, desktop_auth, org, school_market, expert_market, skill_market, connector_market):
        app.include_router(module.router, prefix="/api/v1")

    if port:
        @app.get("/fixture/orders/{version}")
        def fixture_orders(version: str):
            return {"order": f"SCHOOL-ORDER-{version}"}

        def fixture_target(url: str):
            if url not in ("https://school-market-fixture.test/orders/1", "https://school-market-fixture.test/orders/2"):
                raise ValueError("unexpected fixture URL")
            return f"http://127.0.0.1:{port}/fixture/orders/{url[-1]}", "school-market-fixture.test", ""

        set_attr(school_connector_runtime, "_target", fixture_target)
    return app


def credentials(client, username):
    result = client.post("/api/v1/auth/login", data={"username": username, "password": PASSWORD})
    assert result.status_code == 200, result.text
    return {"Authorization": "Bearer " + result.json()["access_token"]}


def skill_package(marker):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        archive.writestr("SKILL.md", f"---\nname: test-skill\ndescription: School skill {marker}\n---\nUse {marker}.\n")
    return out.getvalue()


@pytest.mark.parametrize("kind", ["expert", "skill", "connector"])
def test_school_market_changes_reach_real_member_accounts(tmp_path, monkeypatch, kind):
    app = create_fixture(tmp_path, monkeypatch)
    if kind == "connector":
        monkeypatch.setattr(school_connector_runtime, "_read", lambda url, *args, **kwargs: ({"order": url[-1]}, None))
    with TestClient(app) as client:
        admin, buyer, teacher, foreign = [credentials(client, user) for user in (ADMIN, MEMBER, OTHER, OUTSIDER)]
        prefix = "/api/v1/school-market"
        market = f"/api/v1/{kind}-market"
        assert client.post(prefix + "/items", headers=buyer, json={"kind": kind, "name": "Forbidden"}).status_code == 403
        created = client.post(prefix + "/items", headers=admin, json={"kind": kind, "name": "School capability"})
        assert created.status_code == 201, created.text
        item = created.json()
        slug = item["slug"]
        path = prefix + "/items/" + slug
        assert client.get(market, headers=buyer).json()["total"] == 0

        def edit(marker, revision):
            if kind == "skill":
                result = client.put(path + "/package", headers=admin, data={"revision": revision},
                                    files={"file": ("test.zip", skill_package(marker), "application/zip")})
            else:
                result = client.put(path, headers=admin, json={
                    "revision": revision, "name": "School capability", "instructions": f"Use MARKER-{marker}.",
                    "mode": "http", "url": f"https://school-market-fixture.test/orders/{marker}",
                })
            assert result.status_code == 200, result.text
            return result.json()

        def publish(revision):
            result = client.post(path + "/publish", headers=admin, json={"revision": revision})
            assert result.status_code == 200, result.text
            return result.json()["version"]

        item = edit("1", item["revision"])
        first = publish(item["revision"])
        assert client.get(market, headers=buyer).json()["total"] == 0
        assert client.put(prefix + "/audiences/roles/20/members/2", headers=admin, json={"enabled": True}).status_code == 204
        assert client.put(path + "/roles/20", headers=admin, json={"enabled": True}).status_code == 200
        assert client.get(market, headers=buyer).json()["total"] == 1
        item_url = market + "/items/" + slug
        archive = market + "/bundles/" + slug + "/download"
        access = prefix + f"/access/{kind}/" + slug
        for denied in (teacher, foreign):
            assert client.get(market, headers=denied).json()["total"] == 0
            assert client.get(item_url, headers=denied).status_code in (403, 404)
            assert client.get(archive, headers=denied).status_code in (403, 404)
        original = client.get(archive, headers=buyer)
        assert original.status_code == 200, original.text
        new = edit("2", item["revision"])
        assert client.get(access, headers=buyer).json()["version"] == first
        second = publish(new["revision"])
        assert second != first
        assert publish(new["revision"]) == second
        assert client.get(access, headers=buyer).json()["version"] == second
        assert client.get(archive, headers=buyer).content != original.content
        if kind == "connector":
            call = prefix + "/connectors/" + slug + "/call"
            payload = {"version": second, "tool": "query", "arguments": {}}
            assert client.post(call, headers=buyer, json=payload).json() == {"result": {"order": "2"}}
            assert client.post(call, headers=teacher, json=payload).status_code == 403
        assert client.put(path + "/roles/20", headers=admin, json={"enabled": False}).status_code == 200
        assert client.get(access, headers=buyer).status_code == 403
        assert client.get(archive, headers=buyer).status_code == 403
        assert client.put(path + "/roles/20", headers=admin, json={"enabled": True}).status_code == 200
        assert client.get(access, headers=buyer).status_code == 200
        assert client.post(path + "/disable", headers=admin).status_code == 200
        assert client.get(market, headers=buyer).json()["total"] == 0
        assert client.get(access, headers=buyer).status_code == 403
        assert client.get(archive, headers=buyer).status_code == 403
        assert publish(new["revision"]) == second
        assert client.get(access, headers=buyer).status_code == 200


def test_restored_skill_import_and_version_switch_keep_the_same_market_entry(tmp_path, monkeypatch):
    with TestClient(create_fixture(tmp_path, monkeypatch)) as client:
        admin, buyer, foreign = [credentials(client, user) for user in (ADMIN, MEMBER, OUTSIDER)]
        base = "/api/v1/school-market"
        wrapped = io.BytesIO()
        with zipfile.ZipFile(wrapped, "w") as bundle:
            bundle.writestr("test-skill/SKILL.md", "---\nname: test-skill\nversion: v1\ndescription: wrapped\n---\nOriginal skill.\n")
            bundle.writestr("test-skill/resources/sample.txt", "fixture")
        assert client.post(base + "/skills/import", headers=admin, files={"file": ("bad.zip", b"invalid")}).status_code == 400
        assert client.get(base + "/items?kind=skill", headers=admin).json() == []
        created = client.post(base + "/skills/import", headers=admin, files={"file": ("wrapped.zip", wrapped.getvalue())})
        assert created.status_code == 201, created.text
        first_draft = created.json()
        path = base + "/items/" + first_draft["slug"]
        assert client.get(path, headers=foreign).status_code == 403
        assert client.get(path, headers=admin).json()["file_count"] == 2
        assert client.get("/api/v1/skill-market", headers=buyer).json()["total"] == 0
        assert client.put(base + "/audiences/roles/20/members/2", headers=admin, json={"enabled": True}).status_code == 204
        assert client.put(path + "/roles/20", headers=admin, json={"enabled": True}).status_code == 200
        first = client.post(path + "/publish", headers=admin, json={"revision": first_draft["revision"]}).json()
        duplicate = client.post(base + "/skills/import", headers=admin, files={"file": ("wrapped.zip", wrapped.getvalue())})
        assert duplicate.status_code == 409
        staged = client.post(base + "/skills/import", headers=admin, data={"slug": first["slug"]},
                             files={"file": ("update.zip", skill_package(2))}).json()
        assert staged["version"] == first["version"]
        second = client.post(path + "/publish", headers=admin, json={"revision": staged["revision"]}).json()
        assert first["version"] != second["version"]
        assert [item["version"] for item in client.get(path + "/versions", headers=admin).json()] == [second["version"], first["version"]]
        selected = client.post(path + f"/versions/{first['version']}/activate", headers=admin, json={"revision": second["revision"]})
        assert selected.status_code == 200, selected.text
        assert selected.json()["version"] == first["version"]
        market = client.get("/api/v1/skill-market", headers=buyer).json()["items"]
        assert [(item["slug"], item["latest_version"]) for item in market] == [(first["slug"], first["version"])]


def test_school_mcp_publishes_only_discovered_tools(tmp_path, monkeypatch):
    monkeypatch.setattr(school_connector_runtime, "discover", lambda _: ["read_order"])
    with TestClient(create_fixture(tmp_path, monkeypatch)) as client:
        admin, buyer = [credentials(client, username) for username in (ADMIN, MEMBER)]
        base = "/api/v1/school-market"
        draft = client.post(base + "/items", headers=admin, json={"kind": "connector", "name": "订单查询"}).json()
        slug = draft["slug"]
        route = base + "/items/" + slug

        def edit(tools, revision):
            resp = client.put(route, headers=admin, json={
                "revision": revision, "name": "订单查询", "mode": "mcp",
                "url": "https://school-market-fixture.test/mcp", "tools": tools,
            })
            assert resp.status_code == 200, resp.text
            return resp.json()["revision"]

        revision = edit(["write_order"], draft["revision"])
        assert client.post(route + "/publish", headers=admin, json={"revision": revision}).status_code == 409
        revision = edit(["read_order"], revision)
        release = client.post(route + "/publish", headers=admin, json={"revision": revision})
        assert release.status_code == 200, release.text
        assert client.put(base + "/audiences/roles/20/members/2", headers=admin, json={"enabled": True}).status_code == 204
        assert client.put(route + "/roles/20", headers=admin, json={"enabled": True}).status_code == 200
        package = client.get("/api/v1/connector-market/bundles/" + slug + "/download", headers=buyer)
        assert package.status_code == 200
        import json
        with zipfile.ZipFile(io.BytesIO(package.content)) as archive:
            manifest = json.loads(archive.read("plugin.json"))
            assert manifest["name"] == slug
            assert manifest["extensions"]["ai.enjiu"]["allowedTools"] == ["read_order"]

def _tar_gz(files: dict[str, bytes]) -> bytes:
    import tarfile
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:gz") as archive:
        for name, value in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(value)
            archive.addfile(info, io.BytesIO(value))
    return out.getvalue()


def _skill_zip(files: dict[str, bytes]) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        for name, value in files.items():
            archive.writestr(name, value)
    return out.getvalue()


def test_school_expert_import_bundled_skills_and_publish(tmp_path, monkeypatch):
    import json
    import tarfile

    with TestClient(create_fixture(tmp_path, monkeypatch)) as client:
        admin, buyer = [credentials(client, username) for username in (ADMIN, MEMBER)]
        base = "/api/v1/school-market"
        actions = [{
            "id": "calc", "language": "javascript", "description": "Calculate JSON",
            "input": "number", "output": "number", "script": "function run(input){ return input; }",
            "cases": [{"input": 1, "expected": 1}],
        }]
        plugin = {
            "format": "enjiu-expert-1", "bundle": "imported-expert", "version": "1.0.0",
            "displayName": "Imported Expert", "profession": "", "displayDescription": "Imported desc",
            "category": "", "tags": [], "quickPrompts": [], "defaultInitPrompt": "",
            "agentName": "main", "agents": ["main"], "skillRefs": [],
            "skills": [{"id": "alpha-skill", "name": "Alpha Skill", "version": "1", "tools": ["read_text"]}],
            "permissions": {"tools": ["read_text"], "connectors": [], "limits": {"timeoutSeconds": 900, "maxToolCalls": 48}},
        }
        package = _tar_gz({
            "plugin.json": json.dumps(plugin, ensure_ascii=False).encode(),
            "agents/main.md": b"Use the bundled skill.",
            "skills/alpha-skill/SKILL.md": b"---\nname: Alpha Skill\n---\nAlpha instructions.",
            "skills/alpha-skill/actions.json": json.dumps(actions).encode(),
            "skills/alpha-skill/resources/guide.md": b"guide",
            "resources/template.docx": b"template-bytes",
        })
        imported = client.post(base + "/experts/import", headers=admin,
                               files={"file": ("imported.tar.gz", package, "application/gzip")})
        assert imported.status_code == 201, imported.text
        draft = imported.json()
        slug = draft["slug"]
        path = base + "/items/" + slug
        assert draft["name"] == "Imported Expert"
        assert "Use the bundled skill" in draft["config"]["instructions"]

        listed = client.get(path + "/bundled-skills", headers=admin)
        assert listed.status_code == 200, listed.text
        [alpha] = listed.json()
        assert alpha["skill_id"] == "alpha-skill" and alpha["actions_count"] == 1
        assert alpha["resources_count"] == 1 and alpha["status"] == "unpublished"
        detail = client.get(path + "/bundled-skills/alpha-skill", headers=admin).json()
        assert "Alpha instructions" in detail["skill_md"]
        assert detail["actions"][0]["id"] == "calc" and detail["actions"][0]["language"] == "javascript"
        assert detail["resources"] == ["guide.md"]
        assert detail["format_valid"] is True and detail["execution_verified"] is False

        beta = _skill_zip({
            "SKILL.md": b"---\nslug: beta-skill\nname: Beta Skill\nversion: 1.0.0\n---\nBeta instructions.",
            "resources/note.txt": b"note",
        })
        uploaded = client.post(path + "/bundled-skills", headers=admin,
                               data={"revision": draft["revision"]},
                               files={"file": ("beta.zip", beta, "application/zip")})
        assert uploaded.status_code == 201, uploaded.text
        revision = uploaded.json()["revision"]
        assert revision == draft["revision"] + 1
        repeated = client.post(path + "/bundled-skills", headers=admin,
                               data={"revision": revision},
                               files={"file": ("beta.zip", beta, "application/zip")})
        assert repeated.status_code == 201 and repeated.json()["repeated"] is True
        assert repeated.json()["revision"] == revision
        changed_beta = _skill_zip({"SKILL.md": b"---\nslug: beta-skill\nname: Beta Skill\nversion: 1.0.0\n---\nChanged."})
        duplicate = client.post(path + "/bundled-skills", headers=admin,
                                data={"revision": revision},
                                files={"file": ("beta.zip", changed_beta, "application/zip")})
        assert duplicate.status_code == 409

        replaced = _skill_zip({
            "SKILL.md": b"---\nname: Alpha Renamed\n---\nAlpha replaced.",
            "actions.json": json.dumps(actions).encode(),
            "resources/guide.md": b"new guide",
        })
        replaced_resp = client.put(path + "/bundled-skills/alpha-skill", headers=admin,
                                   data={"revision": revision},
                                   files={"file": ("alpha.zip", replaced, "application/zip")})
        assert replaced_resp.status_code == 200, replaced_resp.text
        revision = replaced_resp.json()["revision"]
        assert revision == draft["revision"] + 2
        removed = client.delete(path + "/bundled-skills/beta-skill?revision=" + str(revision), headers=admin)
        assert removed.status_code == 200, removed.text
        revision = removed.json()["revision"]
        assert [item["skill_id"] for item in client.get(path + "/bundled-skills", headers=admin).json()] == ["alpha-skill"]

        client.put(path, headers=admin, json={
            "revision": revision, "name": "Imported Expert", "instructions": "Use the bundled skill.",
            "skill": "", "knowledge_base_id": None, "mode": "mcp", "url": "", "tools": [],
            "credential": None, "clear_credential": False, "query_parameter": "", "test_query": "",
        })
        revision = client.get(path, headers=admin).json()["revision"]
        client.put(base + "/audiences/roles/20/members/2", headers=admin, json={"enabled": True})
        client.put(path + "/roles/20", headers=admin, json={"enabled": True})
        published = client.post(path + "/publish", headers=admin, json={"revision": revision})
        assert published.status_code == 200, published.text
        version = published.json()["version"]
        listed = client.get(path + "/bundled-skills", headers=admin).json()
        assert [item["status"] for item in listed] == ["published"]
        downloaded = client.get("/api/v1/expert-market/bundles/" + slug + "/download?version=" + version,
                                headers=buyer)
        assert downloaded.status_code == 200, downloaded.text
        with tarfile.open(fileobj=io.BytesIO(downloaded.content), mode="r:gz") as archive:
            names = set(archive.getnames())
            assert "skills/alpha-skill/SKILL.md" in names
            assert "skills/alpha-skill/actions.json" in names
            assert "skills/alpha-skill/resources/guide.md" in names
            assert "resources/template.docx" in names
            plugin_out = json.loads(archive.extractfile("plugin.json").read())
            assert [item["id"] for item in plugin_out["skills"]] == ["alpha-skill"]
            assert "read_text" in plugin_out["permissions"]["tools"]

        changed_again = client.put(path + "/bundled-skills/alpha-skill", headers=admin,
                                   data={"revision": revision},
                                   files={"file": ("alpha.zip", _skill_zip({
                                       "SKILL.md": b"---\nname: Alpha v2\n---\nAlpha v2.",
                                   }), "application/zip")})
        assert changed_again.status_code == 200
        changed_revision = changed_again.json()["revision"]
        listed = client.get(path + "/bundled-skills", headers=admin).json()
        assert listed[0]["status"] == "changed"
        old = client.get("/api/v1/expert-market/bundles/" + slug + "/download?version=" + version, headers=buyer)
        assert old.status_code == 200 and old.content == downloaded.content
        republished = client.post(path + "/publish", headers=admin, json={"revision": changed_revision})
        assert republished.status_code == 200, republished.text
        assert republished.json()["version"] != version

