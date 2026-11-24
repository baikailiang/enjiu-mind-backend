"""插件市场：索引读取、权限收敛与安装记录。"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.config import settings
from app.db.base_class import Base
from app.models.tenant import Tenant
from app.services import agent_engine_registry, plugin_market_service as svc
from app.services.permission_service import PermissionContext

INDEX = {
    "format": 1,
    "title": {"zh": "团队插件"},
    "metadata": {"categories": {"office": {"title": {"zh": "办公"}}}},
    "plugins": [
        {
            "name": "dsh-office",
            "title": {"zh": "Office 助手"},
            "description": "Word / Excel 处理",
            "author": "team",
            "metadata": {"category": "office"},
            "versions": [
                {"version": "1.2.0", "publishTimestamp": 1792000000,
                 "source": {"type": "npm"}, "engines": {"dsh": ">=0.2.0"}},
                {"version": "1.3.0-rc.1", "publishTimestamp": 1793000000,
                 "source": {"type": "npm"}},
            ],
        },
        {
            "name": "dsh-git",
            "title": {"zh": "Git 助手"},
            "description": "仓库操作",
            "versions": [
                {"version": "0.3.0", "publishTimestamp": 1791000000,
                 "source": {"type": "git", "url": "https://git.example.com/team/bar.git",
                            "commit": "a" * 40}},
            ],
        },
    ],
}


@pytest.fixture()
def index_file(tmp_path: Path, monkeypatch) -> Path:
    path = tmp_path / "index.json"
    path.write_text(json.dumps(INDEX, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(settings, "PLUGIN_INDEX_PATH", str(path))
    monkeypatch.setattr(settings, "PLUGIN_MARKET_ENABLED", True)
    svc.reset_index_cache()
    yield path
    svc.reset_index_cache()


@pytest.fixture()
def db():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    import app.models.base as _models_base  # noqa: F401

    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(bind=engine, autocommit=False, autoflush=False,
                           expire_on_commit=False)
    session = Session()
    session.add(Tenant(id=1, name="租户一"))
    session.add(Tenant(id=2, name="租户二"))
    session.commit()
    try:
        yield session
    finally:
        session.close()


def _ctx(tenant_id: int = 1, *, role: str | None = "admin",
         superuser: bool = False, user_id: int = 7) -> PermissionContext:
    return PermissionContext(user_id=user_id, tenant_id=tenant_id,
                             is_superuser=superuser, tenant_role=role)


def _engine(db, tenant_id: int, url: str, token: str = "t") -> int:
    row = agent_engine_registry.upsert_instance(
        db, tenant_id=tenant_id, base_url=url, token=token,
        purpose="task", name=f"engine-{tenant_id}",
    )
    return row.id


def test_catalog_search_and_detail(index_file):
    catalog = svc.search_catalog("office")
    assert [item["name"] for item in catalog["plugins"]] == ["dsh-office"]
    card = catalog["plugins"][0]
    assert card["category_title"] == "办公"
    assert card["latest_version"] == "1.2.0"  # 非预发布优先

    assert svc.get_plugin("dsh-git")["versions"][0]["source"]["type"] == "git"
    with pytest.raises(svc.PluginMarketError) as e:
        svc.get_plugin("missing")
    assert e.value.code == "not_found"


def test_shared_engine_requires_superuser(index_file, db):
    instance = _engine(db, 1, "http://shared:9000")
    _engine(db, 2, "http://shared:9000/")

    with pytest.raises(svc.PluginMarketError) as e:
        svc.resolve_install_target(db, _ctx(1), instance)
    assert e.value.code == "shared_engine"

    _, _, scope = svc.resolve_install_target(db, _ctx(1, superuser=True), instance)
    assert scope == "shared"


def test_exclusive_engine_allows_org_admin_only(index_file, db):
    instance = _engine(db, 1, "http://tenant-1:9000")

    _, target, scope = svc.resolve_install_target(db, _ctx(1), instance)
    assert target.base_url == "http://tenant-1:9000"
    assert scope == "tenant"

    with pytest.raises(svc.PluginMarketError) as e:
        svc.resolve_install_target(db, _ctx(1, role="member"), instance)
    assert e.value.code == "not_admin"

    with pytest.raises(svc.PluginMarketError) as e:
        svc.resolve_install_target(db, _ctx(2), instance)
    assert e.value.code == "other_tenant"


def test_global_engine_requires_superuser(index_file, db, monkeypatch):
    monkeypatch.setattr(settings, "AGENT_TASK_ENGINE_URL", "http://global:9000")
    monkeypatch.setattr(settings, "AGENT_TASK_ENGINE_TOKEN", "global-token")

    with pytest.raises(svc.PluginMarketError) as e:
        svc.resolve_install_target(db, _ctx(1), None)
    assert e.value.code == "global_engine"

    _, target, scope = svc.resolve_install_target(db, _ctx(1, superuser=True), None)
    assert target.base_url == "http://global:9000"
    assert scope == "global"


def test_start_install_records_source_and_dispatches(index_file, db, monkeypatch):
    instance = _engine(db, 1, "http://tenant-1:9000")
    from app.tasks import plugin_tasks

    monkeypatch.setattr(
        plugin_tasks.run_plugin_job, "delay",
        lambda record_id: SimpleNamespace(id=f"celery-{record_id}"),
    )

    record = svc.start_install(db, _ctx(1), plugin_name="dsh-office",
                               version="1.2.0", engine_instance_id=instance)
    assert record.status == "pending"
    assert record.source_type == "npm"
    assert record.source_ref == "dsh-office@1.2.0"
    assert record.task_id == f"celery-{record.id}"

    # 同一插件未完成时拒绝重复提交
    with pytest.raises(svc.PluginMarketError) as e:
        svc.start_install(db, _ctx(1), plugin_name="dsh-office",
                          version="1.2.0", engine_instance_id=instance)
    assert e.value.code == "busy"


def test_uninstall_requires_active_record(index_file, db, monkeypatch):
    instance = _engine(db, 1, "http://tenant-1:9000")

    with pytest.raises(svc.PluginMarketError) as e:
        svc.start_uninstall(db, _ctx(1), plugin_name="dsh-office",
                            engine_instance_id=instance)
    assert e.value.code == "not_installed"

    from app.tasks import plugin_tasks

    monkeypatch.setattr(
        plugin_tasks.run_plugin_job, "delay",
        lambda record_id: SimpleNamespace(id=f"celery-{record_id}"),
    )
    record = svc.start_install(db, _ctx(1), plugin_name="dsh-git",
                               version="0.3.0", engine_instance_id=instance)
    record.status = "active"
    db.commit()

    removal = svc.start_uninstall(db, _ctx(1), plugin_name="dsh-git",
                                  engine_instance_id=instance)
    assert removal.kind == "uninstall"
    assert removal.version == "0.3.0"
    assert removal.source_type == "git"
