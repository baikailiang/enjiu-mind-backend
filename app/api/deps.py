"""
API 公共依赖。
"""
import time
from typing import Annotated, Optional

from fastapi import Depends, Header, HTTPException, status
from fastapi.security import OAuth2PasswordBearer
from sqlalchemy.orm import Session

from app.core.security import decode_access_token
from app.db.session import get_db
from app.models.user import User
from app.models.desktop_session import DesktopSession
from app.services import permission_service, user_service
from app.services.permission_service import PermissionContext

# tokenUrl 指向登录接口，供 Swagger UI 的 "Authorize" 使用
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/api/v1/auth/login")


def get_current_user(
    db: Annotated[Session, Depends(get_db)],
    token: Annotated[str, Depends(oauth2_scheme)],
) -> User:
    """
    从 JWT 中解析当前登录用户。
    """
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="无法验证凭据",
        headers={"WWW-Authenticate": "Bearer"},
    )

    payload = decode_access_token(token)
    if not payload or payload.get("type") != "access":
        raise credentials_exception

    sub = payload.get("sub")
    if not sub:
        raise credentials_exception

    try:
        user_id = int(sub)
    except (TypeError, ValueError):
        raise credentials_exception

    if "desktop_session" in payload:
        session = db.get(DesktopSession, payload["desktop_session"])
        if (not session or session.user_id != user_id or session.code_digest is not None or
                session.revoked_at is not None or session.expires_at <= int(time.time())):
            raise credentials_exception

    user = user_service.get_by_id(db, user_id)
    if not user:
        raise credentials_exception
    return user


def get_current_active_user(
    current_user: Annotated[User, Depends(get_current_user)],
) -> User:
    if not current_user.is_active:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="用户已停用")
    return current_user


def get_permission_context(
    current_user: Annotated[User, Depends(get_current_active_user)],
    db: Annotated[Session, Depends(get_db)],
    x_tenant_id: Annotated[Optional[str], Header(alias="X-Tenant-Id")] = None,
) -> PermissionContext:
    """解析当前用户的钥匙包（租户 + 组织 + 本人）。

    X-Tenant-Id 只是提示值：仅当用户记录里还没有租户归属时参考，权威值
    始终以数据库为准（前端头可被伪造，不能作为隔离边界）。解析内部全兜底，
    任何异常回落默认租户 + 空组织，不会把请求打成 500。
    """
    hint = None
    if x_tenant_id:
        try:
            hint = int(x_tenant_id)
        except (TypeError, ValueError):
            hint = None
    return permission_service.resolve_permission_context(db, current_user, tenant_hint=hint)


PermissionDep = Annotated[PermissionContext, Depends(get_permission_context)]


def require_org_admin(ctx: PermissionDep) -> PermissionContext:
    """组织管理类端点的统一守卫：平台超管 **或** 本组织的 owner / admin。

    这是 SaaS 协作模型的落点：组织管理员在自己组织内管成员、组织架构、
    角色和审计，不必事事找平台超管；跨组织操作（建组织、调归属、设超管）
    仍然只有平台超管能做 —— 那些端点继续用 get_current_superuser。

    注意各端点自身的**范围过滤**仍要按 ctx.tenant_id 收口：这个守卫只回答
    「你是不是管理员」，不回答「这个目标归不归你管」。
    """
    if ctx.tenant_role in ("owner", "admin"):
        return ctx
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="需要组织管理员权限",
    )


OrgAdminDep = Annotated[PermissionContext, Depends(require_org_admin)]
