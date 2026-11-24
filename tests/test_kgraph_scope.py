"""本体管理接口的范围守卫：组织管理员不许跨组织，平台超管可指定范围。"""
import pytest
from fastapi import HTTPException

from app.api.v1.endpoints.kgraph import _target_tenant
from app.services.permission_service import PermissionContext


def _ctx(*, tenant_id: int = 11, is_superuser: bool = False) -> PermissionContext:
    return PermissionContext(
        user_id=1, tenant_id=tenant_id, is_superuser=is_superuser,
        tenant_role="admin" if not is_superuser else None)


def test_org_admin_can_only_use_own_tenant():
    ctx = _ctx()
    assert _target_tenant(ctx, None) == 11
    assert _target_tenant(ctx, 11) == 11
    with pytest.raises(HTTPException) as exc:
        _target_tenant(ctx, 0)
    assert exc.value.status_code == 403
    with pytest.raises(HTTPException):
        _target_tenant(ctx, 12)


def test_superuser_can_target_platform_or_any_tenant():
    ctx = _ctx(tenant_id=0, is_superuser=True)
    assert _target_tenant(ctx, None) == 0
    assert _target_tenant(ctx, 0) == 0
    assert _target_tenant(ctx, 12) == 12

    attached = _ctx(tenant_id=11, is_superuser=True)
    assert _target_tenant(attached, None) == 11
    assert _target_tenant(attached, 0) == 0
    assert _target_tenant(attached, 12) == 12
