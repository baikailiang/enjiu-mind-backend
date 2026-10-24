"""
变量池与变量解析器。

引用语法：{{#node_id.var.path#}}（与 Dify 对齐）。
- 精确引用：整个字符串就是一个引用，如 "{{#llm_1.text#}}" → 解析为原始类型值；
- 内联模板：字符串中混排文本，如 "结果：{{#llm_1.text#}}" → 值转字符串后替换；
- 路径支持深度取值：a.b.c，列表用数字索引 a.items.0.name；
- resolve_config 对 dict/list 递归解析。
"""
import json
import re
from typing import Any, Optional

_REF_TOKEN_RE = re.compile(r"\{\{#([^#{}]+)#\}\}")
_FULL_REF_RE = re.compile(r"^\s*\{\{#([^#{}]+)#\}\}\s*$")


class VariableResolutionError(ValueError):
    """变量解析失败。ref 为解析失败的具体引用（node_id.path），便于诊断定位。"""

    def __init__(self, message: str, ref: str = "") -> None:
        super().__init__(message)
        self.ref = ref


class VariablePool:
    """跨节点变量上下文。键为节点 ID，值为该节点 outputs dict。"""

    def __init__(self) -> None:
        self._store: dict[str, dict[str, Any]] = {}
        self._sources: dict[str, str] = {}  # aggregator 命中来源：输出节点 -> 上游节点ID
        #: 失败但开了容错（continue_on_error）的节点：其引用一律解析为「空值」，
        #: 而不是「变量不存在」——这样下游引用失败节点输出时容错才真正成立（审计 A1）
        self._failed: set[str] = set()

    # ---- 写入 ----
    def set_node_outputs(self, node_id: str, outputs: dict[str, Any]) -> None:
        self._store[node_id] = outputs or {}
        self._failed.discard(node_id)

    def set_failed(self, node_id: str) -> None:
        """标记节点失败（容错放行场景）：其输出引用解析为 None / 空串。"""
        self._store.pop(node_id, None)
        self._failed.add(node_id)

    def set_source(self, node_id: str, source_node_id: str) -> None:
        self._sources[node_id] = source_node_id

    # ---- 读取 ----
    def get_node_outputs(self, node_id: str) -> dict[str, Any]:
        if node_id in self._failed:
            return {}
        return self._store.get(node_id, {})

    def raw(self) -> dict[str, dict[str, Any]]:
        return self._store

    def get_ref(self, ref: str) -> tuple[bool, Any]:
        """解析 'node_id.path.to.value'，返回 (found, value)。"""
        ref = ref.strip()
        if "." not in ref:
            return False, None
        node_id, _, path = ref.partition(".")
        if node_id in self._failed:
            return True, None  # 失败且容错的节点：引用解析为空值
        outputs = self._store.get(node_id)
        if outputs is None:
            return False, None
        return _dig(outputs, path)

    def source_of(self, node_id: str) -> Optional[str]:
        return self._sources.get(node_id)

    # ---- 解析 ----
    def resolve_value(self, value: Any) -> Any:
        """解析单个值：精确引用返回原始类型；内联模板做字符串替换；其余透传。"""
        if isinstance(value, str):
            full = _FULL_REF_RE.match(value)
            if full:
                found, resolved = self.get_ref(full.group(1))
                if not found:
                    # f-string 里 `{{{{` 才输出 `{{`、`}}}}` 才输出 `}}`。少一层转义会把
                    # 引用语法显示成 `{#ref#}` —— 用户照抄这个写法必然是错的（真机验证发现）
                    raise VariableResolutionError(
                        f"变量引用不存在：{{{{#{full.group(1)}#}}}}", ref=full.group(1)
                    )
                return resolved
            return _REF_TOKEN_RE.sub(self._substitute, value)
        return value

    def resolve_config(self, obj: Any) -> Any:
        """递归解析配置结构中的所有变量引用。"""
        if isinstance(obj, str):
            return self.resolve_value(obj)
        if isinstance(obj, dict):
            return {k: self.resolve_config(v) for k, v in obj.items()}
        if isinstance(obj, list):
            return [self.resolve_config(v) for v in obj]
        return obj

    def resolve_template(self, template: str) -> str:
        """把模板中的所有引用替换为字符串（缺失引用报错）。"""
        return _REF_TOKEN_RE.sub(self._substitute, template)

    def _substitute(self, match: re.Match) -> str:
        found, value = self.get_ref(match.group(1))
        if not found:
            raise VariableResolutionError(
                f"变量引用不存在：{{{{#{match.group(1)}#}}}}", ref=match.group(1)
            )
        return _to_text(value)

    def snapshot(self) -> dict[str, dict[str, Any]]:
        return self._store


def _dig(data: Any, path: str) -> tuple[bool, Any]:
    """按 'a.b.0.c' 深度取值。"""
    if not path:
        return True, data
    cur = data
    for part in path.split("."):
        if isinstance(cur, dict):
            if part in cur:
                cur = cur[part]
            else:
                return False, None
        elif isinstance(cur, (list, tuple)):
            try:
                idx = int(part)
                cur = cur[idx]
            except (ValueError, IndexError):
                return False, None
        else:
            return False, None
    return True, cur


def _to_text(value: Any) -> str:
    """内联模板中的值转文本：容器走 JSON，其余 str()。"""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, (dict, list, tuple)):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)
