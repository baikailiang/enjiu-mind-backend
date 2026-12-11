"""当前请求的组织上下文。

原先定义在工作流服务里（`workflow_service.TenantContext` + `workflows.get_tenant_context`）。
工作流功能移除后，长期记忆模块仍需要「当前组织 + 组织内角色」这份上下文，
迁到这里作为唯一出处。
"""
from typing import Annotated

from fastapi import Depends, HTTPException, status
from sqlalchemy.orm import Session

from app.api.deps import PermissionDep, get_db
from app.models.tenant import Tenant


class TenantContext:
    """当前请求的组织上下文。

    `tenant` 是主系统组织（`app.models.tenant.Tenant`），`tenant_id` 即 `Tenant.id`；
    `role` 是用户在 `tenant_members` 里的组织内角色（owner / admin / member）。
    """

    def __init__(self, tenant: Tenant, role: str) -> None:
        self.tenant = tenant
        self.role = role

    @property
    def tenant_id(self) -> int:
        return int(self.tenant.id)

    @property
    def code(self) -> str:
        """组织没有独立编码，用 `t-{id}` 占位。"""
        return f"t-{self.tenant.id}"


def get_tenant_context(
    db: Annotated[Session, Depends(get_db)],
    perm: PermissionDep,
) -> TenantContext:
    """解析当前组织上下文。

    权威值来自 `get_permission_context`（`users.tenant_id` + `tenant_members`）；
    请求头 `X-Tenant-Id` 只是提示值，防伪造。角色取组织内角色（owner / admin / member）。
    """
    tenant = db.get(Tenant, perm.tenant_id)
    if tenant is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="组织不存在")
    return TenantContext(tenant, perm.tenant_role or "member")
