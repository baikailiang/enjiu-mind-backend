"""沙箱输入文件的共享类型。

单独放一个不依赖执行器的模块，避免 `sandbox_service` 与
`asset_materializer` 互相导入（执行器包的初始化顺序会让后者变成循环导入）。
"""
from dataclasses import dataclass


@dataclass(frozen=True)
class SandboxInputFile:
    """准备写入 `/workspace/inputs/` 的用户上传文件。

    只携带字节与展示元数据；沙箱内路径由 `sandbox_service._write_entries` 统一拼接。
    """

    name: str
    data: bytes
    asset_id: int = 0
    kind: str = ""
    content_type: str = ""
