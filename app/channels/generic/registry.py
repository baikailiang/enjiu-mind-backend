"""通用渠道的注册表。

适配器按 `channel_type` 注册为进程内单例；新增平台只需在启动时注册，
其余链路（路由、幂等、运行、会话、限额）都与平台无关。
"""
from __future__ import annotations

from typing import Optional

from app.channels.generic.base import BaseChannelAdapter

_ADAPTERS: dict[str, BaseChannelAdapter] = {}


class AdapterRegistrationError(ValueError):
    """适配器注册冲突或声明不完整。"""


def register_adapter(
    adapter: BaseChannelAdapter, *, replace: bool = False
) -> BaseChannelAdapter:
    channel_type = str(getattr(adapter, "channel_type", "") or "").strip()
    if not channel_type:
        raise AdapterRegistrationError("适配器必须声明 channel_type")
    if not str(getattr(adapter, "display_name", "") or "").strip():
        raise AdapterRegistrationError(f"适配器 {channel_type} 必须声明 display_name")
    if channel_type in _ADAPTERS and not replace:
        raise AdapterRegistrationError(f"适配器 {channel_type} 已注册")
    _ADAPTERS[channel_type] = adapter
    return adapter


def unregister_adapter(channel_type: str) -> None:
    """注销适配器（测试与热插拔用）。"""
    _ADAPTERS.pop(str(channel_type or "").strip(), None)


def get_adapter(channel_type: str) -> Optional[BaseChannelAdapter]:
    return _ADAPTERS.get(str(channel_type or "").strip())


def registered_adapters() -> list[BaseChannelAdapter]:
    return list(_ADAPTERS.values())


def registered_types() -> list[str]:
    return sorted(_ADAPTERS)
