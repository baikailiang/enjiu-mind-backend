"""内置渠道适配器注册。

新增平台时在这里加一行；适配器为进程内单例，重复导入是安全的。
"""
from __future__ import annotations

from app.channels.generic.adapters.wecom_bot import WeComBotAdapter
from app.channels.generic.registry import register_adapter

_BUILTINS = (WeComBotAdapter(),)


def register_builtin_adapters() -> None:
    for adapter in _BUILTINS:
        register_adapter(adapter, replace=True)


register_builtin_adapters()
