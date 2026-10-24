"""
参数提取节点的字段 Schema 校验（单一来源）。

为什么要单独一个模块：保存/发布阶段的 DSL 校验（`dsl.py::_validate_node_config`）
与运行时（`executors/extractor.py`）必须用**同一份规则**，否则会出现
「发布放行、运行时才炸」的错位 —— 例如字段类型写成 `integer`、两个字段同名，
发布接口返回 version=1，用户以为配好了，直到跑起来才报一句莫名其妙的
「值 'A123' 无法转换为 number」。

`dsl.py` 不能直接 import 执行器（执行器的 base 又 import dsl，会成环），
所以把规则放在这个不依赖任何引擎模块的中间层。
"""
import re
from typing import Any

#: 字段取值类型（与前端 ExtractorPanel 的下拉选项一致）
FIELD_TYPES: tuple[str, ...] = ("string", "number", "boolean", "array")

#: 数组字段的元素类型。any = 不约束（历史行为），其余逐元素强转
ITEM_TYPES: tuple[str, ...] = ("any", "string", "number", "boolean", "object")

#: 字段名同时是输出变量名，必须能被 {{#node.name#}} 引用：英文标识符、最长 64
NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")


class ExtractorConfigError(ValueError):
    """字段 Schema 不合法。消息直接面向用户（中文、可执行）。"""


def validate_extractor_config(data: dict[str, Any]) -> list[dict[str, Any]]:
    """校验并归一化 `fields`，返回可直接参与提示词拼装/类型强转的字段列表。

    归一化包含：name 去空白、type 缺省补 string、item_type 缺省补 any
    （非数组字段的 item_type 一律置空，避免脏配置残留在 DSL 里）。
    """
    raw = data.get("fields")
    if not isinstance(raw, list) or not raw:
        raise ExtractorConfigError("未配置提取字段（至少需要一个字段）")

    fields: list[dict[str, Any]] = []
    seen: dict[str, int] = {}
    for index, item in enumerate(raw, start=1):
        if not isinstance(item, dict):
            raise ExtractorConfigError(f"第 {index} 个字段不是对象（收到 {type(item).__name__}）")
        name = str(item.get("name") or "").strip()
        if not name:
            raise ExtractorConfigError(f"第 {index} 个字段缺少名称")
        if not NAME_RE.match(name):
            raise ExtractorConfigError(
                f"字段名 {name!r} 非法（需以字母或下划线开头，只含字母/数字/下划线，最长 64 字符）"
            )
        if name in seen:
            # 同名 = 同一个输出变量被写两次，后写的覆盖前写的；模型侧也会因为
            # 提示词里出现两条同名声明而给出其中一个类型，最终强转失败。
            # 这种错误只有当场说清楚才排得动，运行时再报就太远了。
            raise ExtractorConfigError(
                f"字段名 {name!r} 重复（第 {seen[name]} 个与第 {index} 个同名）；"
                "输出变量会互相覆盖，请改成不同的名字"
            )
        seen[name] = index

        ftype = str(item.get("type") or "string").strip().lower()
        if ftype not in FIELD_TYPES:
            raise ExtractorConfigError(
                f"字段 {name} 的类型 {ftype!r} 不受支持（可选：{'/'.join(FIELD_TYPES)}）"
            )

        item_type = ""
        if ftype == "array":
            item_type = str(item.get("item_type") or "any").strip().lower() or "any"
            if item_type not in ITEM_TYPES:
                raise ExtractorConfigError(
                    f"字段 {name} 的数组元素类型 {item_type!r} 不受支持（可选：{'/'.join(ITEM_TYPES)}）"
                )
        elif item.get("item_type"):
            raise ExtractorConfigError(f"字段 {name} 不是数组类型，不能设置元素类型")

        fields.append({**item, "name": name, "type": ftype, "item_type": item_type})
    return fields
