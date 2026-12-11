"""模型角色授权所需的「角色目录」——与外部学校系统的唯一接口。

本功能不创建、不管理角色，只消费一份角色清单：

    list_roles(tenant_id) -> [{ref, name}]

`ref` 是外部系统的稳定标识（改名不变），`name` 用于展示。将来学校系统接入时，
替换 `list_roles` 的实现即可，授权表、接口与界面都不需要改。

当前占位实现返回空列表：界面显示“角色数据尚未接入”，不造演示数据。
"""
from dataclasses import dataclass


@dataclass(frozen=True)
class DirectoryRole:
    ref: str
    name: str


def list_roles(tenant_id: int) -> list[DirectoryRole]:
    """外部角色目录（占位）。接入学校系统后替换这里。"""
    return []


def find_role(tenant_id: int, role_ref: str) -> DirectoryRole | None:
    """按 ref 在目录里找角色；目录重复时以第一条为准。"""
    seen: set[str] = set()
    for role in list_roles(tenant_id):
        ref = str(role.ref or "").strip()
        if not ref or ref in seen:
            continue
        seen.add(ref)
        if ref == role_ref:
            return DirectoryRole(ref=ref, name=str(role.name or ""))
    return None
