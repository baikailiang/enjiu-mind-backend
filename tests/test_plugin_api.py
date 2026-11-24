"""插件市场 HTTP 接口：路由挂载、权限依赖与目录读取。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.deps import get_permission_context
from app.core.config import settings
from app.db.base_class import Base
from app.db.session import get_db
from app.main import app
from app.services import plugin_market_service as svc
from app.services.permission_service import PermissionContext

INDEX = {
    "format": 1,
    "title": {"zh": "测试目录", "en": "Test"},
    "plugins": [
        {
            "name": "dsh-demo",
            "title": {"zh": "演示插件", "en": "Demo"},
            "description": "demo",
            "versions": [
                {"version": "1.0.0", "publishTimestamp": 1,
                 "source": {"type": "npm"}}
            ],
        }
    ],
}


@pytest.fixture()
def client(tmp_path: Path, monkeypatch):
    path = tmp_path / "index.json"
    path.write_text(json.dumps(INDEX, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(settings, "PLUGIN_INDEX_PATH", str(path))
    monkeypatch.setattr(settings, "PLUGIN_MARKET_ENABLED", True)
    svc.reset_index_cache()

    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    import app.models.base as _models_base  # noqa: F401

    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(bind=engine, autocommit=False, autoflush=False,
                           expire_on_commit=False)
    session = Session()

    def _override_db():
        yield session

    def _override_ctx():
        return PermissionContext(user_id=1, tenant_id=1, tenant_role="admin")

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_permission_context] = _override_ctx
    test_client = TestClient(app)  # 不进入 lifespan：只测路由与依赖
    try:
        yield test_client
    finally:
        test_client.close()
        app.dependency_overrides.clear()
        session.close()
        svc.reset_index_cache()


def test_catalog_route(client):
    response = client.get("/api/v1/plugins/catalog")
    assert response.status_code == 200
    payload = response.json()
    assert payload["plugins"][0]["name"] == "dsh-demo"
    assert payload["plugins"][0]["latest_version"] == "1.0.0"


def test_engines_route_without_engine(client):
    payload = client.get("/api/v1/plugins/engines").json()
    assert payload["engines"] == []


def test_install_without_engine_is_forbidden_for_org_admin(client):
    response = client.post("/api/v1/plugins/dsh-demo/install",
                           json={"version": "1.0.0"})
    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "global_engine"
