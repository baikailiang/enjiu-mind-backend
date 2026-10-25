"""通用渠道基座。

新增平台时在这里导入并注册适配器，业务层（service / 路由）不需要改动。
"""
from app.channels.generic.base import (
    BaseChannelAdapter,
    ChannelCapabilities,
    InboundMedia,
    InboundMessage,
)
from app.channels.generic.registry import (
    AdapterRegistrationError,
    get_adapter,
    register_adapter,
    registered_adapters,
    registered_types,
    unregister_adapter,
)

# 导入即注册内置适配器（企业微信机器人等）。放在最后，避免子模块循环导入。
from app.channels.generic import adapters as _adapters  # noqa: F401,E402

__all__ = [
    "AdapterRegistrationError",
    "BaseChannelAdapter",
    "ChannelCapabilities",
    "InboundMedia",
    "InboundMessage",
    "get_adapter",
    "register_adapter",
    "registered_adapters",
    "registered_types",
    "unregister_adapter",
]
