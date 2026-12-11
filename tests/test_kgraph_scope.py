"""本体管理接口的范围守卫：只能操作本组织（公共词表已下线）。"""
import pytest
from fastapi import HTTPException

from app.api.v1.endpoints.kgraph import _target_tenant
from app.services.permission_service import PermissionContext


def _ctx(*, tenant_id: int = 11) -> PermissionContext:
    return PermissionContext(user_id=1, tenant_id=tenant_id, tenant_role="admin")


def test_org_admin_can_only_use_own_tenant():
    ctx = _ctx()
    assert _target_tenant(ctx, None) == 11
    assert _target_tenant(ctx, 11) == 11
    with pytest.raises(HTTPException) as exc:
        _target_tenant(ctx, 0)
    assert exc.value.status_code == 403
    with pytest.raises(HTTPException):
        _target_tenant(ctx, 12)
