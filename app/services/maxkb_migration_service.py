"""MaxKB 应用快照 → enjiu-mind 工作流草稿。

只做格式转换，不访问 MaxKB，也不解析模型/知识库资源：
- 模型和知识库在目标项目里由用户在编辑器里手动选择；
- 转换结果按草稿保存，允许 LLM 的 model 为空、知识检索的 kb_id 为 0；
- 发布前仍走现有工作流校验，不会绕过项目原有规则。
"""
from __future__ import annotations

import copy
import hashlib
import re
from dataclasses import dataclass, field
from typing import Any

from app.core.workflow_engine import parse_graph
from app.core.workflow_engine.dsl import WorkflowDSLError

SYSTEM_GLOBALS = {
    "time", "history_context", "chat_id", "chat_user_id",
    "chat_user_type", "chat_user_group", "chat_user",
}
OPERATORS = {
    "eq", "ne", "num_eq", "num_ne", "gt", "gte", "lt", "lte",
    "contains", "not_contains", "startswith", "endswith",
    "empty", "not_empty", "null", "not_null", "true", "false", "in", "not_in",
}
# MaxKB 的条件运算符命名与 enjiu-mind 不一致；统一在这里做别名归一。
OPERATOR_ALIASES = {
    "contain": "contains",
    "contains": "contains",
    "not_contain": "not_contains",
    "not_contains": "not_contains",
    "is_null": "null",
    "is_not_null": "not_null",
    "is_empty": "empty",
    "is_not_empty": "not_empty",
    "equal": "eq",
    "equals": "eq",
    "not_equal": "ne",
    "greater": "gt",
    "greater_equal": "gte",
    "less": "lt",
    "less_equal": "lte",
}
# 能作为最终输出的节点类型 -> 该节点上承载答案的字段名。
FINAL_FIELDS = {
    "ai-chat-node": "text",
    "question-node": "text",
    "reply-node": "answer",
    "tool-lib-node": "result",
    "tool-node": "result",
    "application-node": "result",
    "loop-node": "results",
}
_PARAM_TYPES = {
    "string": "string",
    "int": "number",
    "integer": "number",
    "float": "number",
    "number": "number",
    "bool": "boolean",
    "boolean": "boolean",
    "array": "array",
    "list": "array",
}
_NAME_RE = re.compile(r"^[A-Za-z_]\w{0,63}$")
REF_RE = re.compile(r"\{\{\s*([^{}]+?)\s*\}\}")
FUNC_RE = re.compile(r"def\s+([A-Za-z_]\w*)\s*\(([^)]*)\)")
MAX_TOP_K = 20


def _safe_icon(value: Any) -> str:
    """MaxKB 的 icon 常是 './favicon.ico' 之类路径，不能当字符图标入库。"""
    icon = str(value or "").strip()
    if (
        not icon
        or icon.startswith(".")
        or icon.startswith("/")
        or icon.startswith("http")
        or "://" in icon
    ):
        return "🧩"
    return icon[:32]


@dataclass
class MigrationIssue:
    level: str
    code: str
    message: str
    node_id: str = ""

    def as_dict(self) -> dict[str, str]:
        return {
            "level": self.level,
            "code": self.code,
            "message": self.message,
            "node_id": self.node_id,
        }


@dataclass
class MigrationResult:
    name: str
    description: str
    icon: str
    graph_dsl: dict[str, Any]
    issues: list[MigrationIssue] = field(default_factory=list)
    summary: dict[str, Any] = field(default_factory=dict)

    @property
    def errors(self) -> list[MigrationIssue]:
        return [item for item in self.issues if item.level == "error"]

    @property
    def warnings(self) -> list[MigrationIssue]:
        return [item for item in self.issues if item.level == "warning"]

    def add(self, level: str, code: str, message: str, node_id: str = "") -> None:
        self.issues.append(MigrationIssue(level, code, message, node_id))


class MaxKBMigration:
    def __init__(self, snapshot: dict[str, Any], options: dict[str, Any] | None = None) -> None:
        app = snapshot.get("data") if isinstance(snapshot.get("data"), dict) else snapshot
        if not isinstance(app, dict):
            raise ValueError("快照必须是 MaxKB 应用对象")
        self.app = app
        workflow = app.get("work_flow") or app.get("workflow") or {}
        if not isinstance(workflow, dict) or not isinstance(workflow.get("nodes"), list):
            raise ValueError("快照缺少 work_flow.nodes")
        self.nodes: list[dict[str, Any]] = [item for item in workflow.get("nodes") or [] if isinstance(item, dict)]
        self.edges: list[dict[str, Any]] = [item for item in workflow.get("edges") or [] if isinstance(item, dict)]
        self.options = options or {}
        self.node_by_id = {str(item.get("id")): item for item in self.nodes if item.get("id") is not None}
        self.step_to_id: dict[str, str] = {}
        for item in self.nodes:
            step = str((item.get("properties") or {}).get("stepName") or "").strip()
            node_id = str(item.get("id") or "")
            if step and node_id and step not in self.step_to_id:
                self.step_to_id[step] = node_id
        self.start_id = next(
            (str(item.get("id")) for item in self.nodes if item.get("type") == "start-node"),
            "start-node",
        )
        # 主图开始节点固定不变；循环子图会临时替换 start_id，但全局/API 变量仍指向主图开始节点。
        self.main_start_id = self.start_id
        self._all_ids = {str(item.get("id")) for item in self.nodes if item.get("id") is not None}
        self._all_ids |= {str(item.get("id")) for item in self.edges if item.get("id") is not None}
        self._history_warned: set[str] = set()
        # 循环子图里引用循环外节点时，(步骤名, 字段) -> 子图开始节点上的变量名。
        self._outer_map: dict[tuple[str, str], str] = {}
        self._outer_heads: set[str] = set()
        self.tool_overrides = self.options.get("tool_overrides") or {}
        self.result = MigrationResult(name="", description="", icon="", graph_dsl={})
        self.start_vars = self._start_vars()

    @staticmethod
    def _node_data(node: dict[str, Any]) -> dict[str, Any]:
        value = (node.get("properties") or {}).get("node_data")
        return value if isinstance(value, dict) else {}

    def _start_vars(self) -> list[dict[str, Any]]:
        start = self.node_by_id.get(self.start_id) or {}
        props = start.get("properties") or {}
        config = props.get("config") or {}
        fields = config.get("fields") or props.get("fields") or []
        globals_ = config.get("globalFields") or props.get("globalFields") or []

        base = self.node_by_id.get("base-node") or {}
        base_props = base.get("properties") or {}
        base_config = base_props.get("config") or {}
        base_data = base_props.get("node_data") or base_config.get("node_data") or {}
        api_fields = (
            base_props.get("api_input_field_list")
            or base_config.get("api_input_field_list")
            or []
        )
        file_enabled = bool(base_data.get("file_upload_enable"))
        file_setting = base_data.get("file_upload_setting") or {}

        include = set(self.options.get("include_globals") or [])
        variables: list[dict[str, Any]] = []
        seen: set[str] = set()

        def add(
            name: str,
            label: str,
            is_global: bool,
            *,
            type_: str = "string",
            required: bool = False,
            default: Any = None,
        ) -> None:
            name = str(name or "").strip()
            if not name or (is_global and name in SYSTEM_GLOBALS):
                return
            if is_global and include and name not in include:
                return
            existing = next((item for item in variables if item["name"] == name), None)
            if existing is not None:
                # 同一变量可能同时出现在 start fields / globals / API fields：
                # 保留已有顺序，只补齐更强的类型/必填/默认值信息。
                if type_ != "string" and existing.get("type") == "string":
                    existing["type"] = type_
                if required:
                    existing["required"] = True
                if default not in (None, "") and "default" not in existing:
                    existing["default"] = default
                if label and not existing.get("description"):
                    existing["description"] = str(label)[:128]
                return
            seen.add(name)
            item = {
                "name": name,
                "type": type_ if type_ in ("string", "document", "image", "number", "object") else "string",
                "required": bool(required),
                "description": str(label or name)[:128],
            }
            if default not in (None, ""):
                item["default"] = default
            variables.append(item)

        for item in fields:
            if isinstance(item, dict):
                add(item.get("value"), item.get("label", ""), False)
        for item in globals_:
            if isinstance(item, dict):
                add(item.get("value"), item.get("label", ""), True)

        # base-node 上的用户输入/对话输入字段不一定出现在开始节点，但会被节点引用。
        def _label_of(value: Any) -> str:
            return str(value.get("label") or "") if isinstance(value, dict) else str(value or "")

        base_inputs = [
            *(base_props.get("user_input_field_list") or []),
            *(base_props.get("chat_input_field_list") or []),
        ]
        for item in base_inputs:
            if not isinstance(item, dict):
                continue
            name = str(item.get("field") or item.get("value") or "").strip()
            if not name:
                continue
            type_ = "string"
            if name.endswith(("_array", "_list")):
                type_ = "object"
            add(
                name,
                _label_of(item.get("label")) or name,
                False,
                type_=type_,
                required=bool(item.get("required")),
            )

        # MaxKB 的文件上传是 base-node 级配置；enjiu-mind 用显式 document/image 输入承载。
        if file_enabled:
            if file_setting.get("document"):
                add("document", "文档", False, type_="document")
            if file_setting.get("image"):
                add("image", "图片", False, type_="image")
            if file_setting.get("audio"):
                self.result.add(
                    "warning", "AUDIO_UNSUPPORTED",
                    "MaxKB 应用启用了音频上传；enjiu-mind 暂不支持音频输入，已跳过该能力",
                    "base-node",
                )
            if file_setting.get("video") or file_setting.get("other"):
                self.result.add(
                    "warning", "FILE_TYPE_UNSUPPORTED",
                    "MaxKB 应用启用了视频/其他文件；enjiu-mind 暂不支持，仅保留文档/图片输入",
                    "base-node",
                )

        # MaxKB 的 API 入参（api_input_field_list）在运行时按全局变量引用；
        # 迁到开始节点后才能被公开 API 的 inputs 接收。
        for item in api_fields:
            if not isinstance(item, dict):
                continue
            variable = str(item.get("variable") or "").strip()
            label = str(item.get("desc") or item.get("name") or variable).strip()
            add(
                variable,
                label,
                False,
                type_="string",
                required=bool(item.get("is_required")),
                default=item.get("default_value"),
            )

        if not any(item["name"] == "question" for item in variables):
            add("question", "用户问题", False)
        return variables

    def start_expr(self, name: str) -> str:
        return f"{{{{#{self.main_start_id}.{name}#}}}}"

    def source_ref(self, value: Any) -> str:
        if isinstance(value, (list, tuple)) and len(value) >= 2:
            scope, name = str(value[0]), str(value[1])
            if scope in {"global", "base-node"} and name in {
                item["name"] for item in self.start_vars
            }:
                return self.start_expr(name)
            return self.start_expr(name) if scope == "global" else f"{{{{#{scope}.{name}#}}}}"
        if isinstance(value, str):
            return self.rewrite_text(value, "")
        return str(value or "")

    def source_type(self, node_id: str) -> str:
        return str((self.node_by_id.get(node_id) or {}).get("type") or "")

    def _title(self, node_id: str) -> str:
        node = self.node_by_id.get(node_id) or {}
        return str((node.get("properties") or {}).get("stepName") or node_id)[:64]

    def map_field(self, node_id: str, field_name: str) -> str:
        node_type = self.source_type(node_id)
        if node_type == "document-extract-node":
            return {"content": "text", "document_list": "text"}.get(field_name, field_name)
        if node_type == "search-knowledge-node":
            return {"data": "context"}.get(field_name, field_name)
        if node_type in ("ai-chat-node", "question-node"):
            return {"answer": "text", "directly_return": "text"}.get(field_name, field_name)
        if node_type == "reply-node":
            return {"directly_return": "answer"}.get(field_name, field_name)
        if node_type in ("tool-lib-node", "tool-node", "application-node"):
            return {"directly_return": "result"}.get(field_name, field_name)
        if node_type == "loop-node":
            return {"directly_return": "results"}.get(field_name, field_name)
        return field_name

    def rewrite_text(self, value: Any, node_id: str) -> str:
        if not isinstance(value, str):
            return "" if value is None else str(value)

        def repl(match: re.Match[str]) -> str:
            inner = match.group(1).strip()
            if "#" in inner or "." not in inner:
                return match.group(0)
            head, field_name = inner.rsplit(".", 1)
            head, field_name = head.strip(), field_name.strip()
            if head in {"global", "base-node"}:
                if field_name in {item["name"] for item in self.start_vars}:
                    return self.start_expr(field_name)
                if field_name == "history_context":
                    # 会话历史由 LLM 节点自动带入，迁移后不再以变量形式注入。
                    if node_id not in self._history_warned:
                        self._history_warned.add(node_id)
                        self.result.add(
                            "warning", "HISTORY_CONTEXT_DROPPED",
                            f"节点「{self._title(node_id)}」引用的 history_context 已移除；"
                            "enjiu-mind 由 LLM 节点自动带入最近对话历史",
                            node_id,
                        )
                    return ""
                self.result.add(
                    "warning", "UNMAPPED_GLOBAL",
                    f"节点「{self._title(node_id)}」引用的全局变量 {field_name!r} 未进入开始节点，请在编辑器里补充",
                    node_id,
                )
                return match.group(0)
            target = self.start_id if head in {"开始", "start"} else self.step_to_id.get(head)
            if not target and head in self._outer_heads:
                mapped = self._outer_map.get((head, field_name))
                if mapped:
                    return f"{{{{#{self.start_id}.{mapped}#}}}}"
            if not target:
                self.result.add(
                    "warning", "UNMAPPED_VARIABLE_NODE",
                    f"节点「{self._title(node_id)}」的变量引用 {inner!r} 无法解析，请在编辑器里修正",
                    node_id,
                )
                return match.group(0)
            return f"{{{{#{target}.{self.map_field(target, field_name)}#}}}}"

        return REF_RE.sub(repl, value)

    def convert(self) -> MigrationResult:
        target_nodes: list[dict[str, Any]] = []
        target_edges: list[dict[str, Any]] = []
        final_nodes: list[tuple[str, float, float, str]] = []
        skipped: set[str] = set()

        for node in self.nodes:
            node_id = str(node.get("id") or "")
            node_type = str(node.get("type") or "")
            if node_type == "base-node":
                skipped.add(node_id)
                continue
            try:
                converted = self._convert_node(node)
            except Exception as exc:  # noqa: BLE001
                self.result.add("error", "NODE_CONVERT_FAILED", str(exc), node_id)
                skipped.add(node_id)
                continue
            if converted is None:
                skipped.add(node_id)
                continue
            target_nodes.append(converted)
            if (
                self._node_data(node).get("is_result") is True
                and node_type in FINAL_FIELDS
            ):
                final_nodes.append((
                    node_id,
                    float(node.get("x") or 0),
                    float(node.get("y") or 0),
                    str((node.get("properties") or {}).get("stepName") or node_id),
                ))

        if not final_nodes:
            # MaxKB 允许不勾选 is_result；此时把最末端可输出节点兜底为最终输出。
            fallback = self._fallback_final(skipped)
            if fallback is not None:
                node_id, x, y, title = fallback
                final_nodes.append(fallback)
                self.result.add(
                    "warning", "FALLBACK_FINAL",
                    f"工作流没有标记最终输出的节点，已把末端节点「{title}」作为最终输出，请在编辑器里确认",
                    node_id,
                )

        for edge in self.edges:
            converted = self._convert_edge(edge, skipped)
            if converted:
                target_edges.append(converted)

        for node_id, x, y, title in final_nodes:
            node_type = self.source_type(node_id)
            field_name = FINAL_FIELDS.get(node_type, "text")
            end_id = self._unique_id(f"end_{node_id}")
            target_nodes.append({
                "id": end_id,
                "type": "end",
                "title": f"结束 - {title}"[:128],
                "position": {"x": x + 240, "y": y},
                "data": {"outputs": [{"name": "answer", "value": f"{{{{#{node_id}.{field_name}#}}}}"}]},
            })
            target_edges.append({
                "id": self._unique_id(f"edge_{end_id}"),
                "source": node_id,
                "target": end_id,
                "sourceHandle": None,
            })
        if not final_nodes:
            if not [item for item in target_nodes if item["type"] not in ("start", "end")]:
                self.result.add(
                    "error", "EMPTY_WORKFLOW",
                    "该应用只有开始/基本信息节点，没有可迁移的工作流节点",
                )
            else:
                self.result.add("error", "NO_FINAL_NODE", "没有可迁移的输出节点，迁移后没有最终输出")

        workflow = {"version": "1.0", "nodes": target_nodes, "edges": target_edges, "features": {}}
        try:
            parse_graph(workflow, require_node_config=False)
        except WorkflowDSLError as exc:
            self.result.add("error", "GRAPH_INVALID", str(exc))

        name = str(self.app.get("name") or "MaxKB 迁移工作流")[:128]
        result = MigrationResult(
            name=name,
            description=str(self.app.get("desc") or self.app.get("description") or "")[:512],
            icon=_safe_icon(self.app.get("icon")),
            graph_dsl=workflow,
            issues=self.result.issues,
            summary=self._summary(workflow, final_nodes),
        )
        self.result = result
        return result

    def _summary(self, workflow: dict[str, Any], final_nodes: list[tuple]) -> dict[str, Any]:
        counts: dict[str, int] = {}
        for node in workflow.get("nodes") or []:
            node_type = str(node.get("type") or "")
            counts[node_type] = counts.get(node_type, 0) + 1
        return {
            "source_app_id": str(self.app.get("id") or ""),
            "source_name": str(self.app.get("name") or ""),
            "node_count": len(workflow.get("nodes") or []),
            "edge_count": len(workflow.get("edges") or []),
            "node_types": counts,
            "final_node_count": len(final_nodes),
            "needs_model": counts.get("llm", 0),
            "needs_kb": counts.get("knowledge_retrieval", 0),
        }

    def _convert_node(self, node: dict[str, Any]) -> dict[str, Any] | None:
        node_type = str(node.get("type") or "")
        node_id = str(node.get("id") or "")
        props = node.get("properties") or {}
        data = self._node_data(node)
        base = {
            "id": node_id,
            "title": str(props.get("stepName") or node_id)[:128],
            "position": {"x": float(node.get("x") or 0), "y": float(node.get("y") or 0)},
        }
        if node_type == "start-node":
            return {**base, "type": "start", "data": {"trigger": "user_input", "variables": self.start_vars}}
        if node_type in ("tool-lib-node", "tool-node"):
            return {**base, "type": "code", "data": self._tool(node_id, data)}
        if node_type == "document-extract-node":
            return {**base, "type": "document_extractor", "data": self._document(node_id, data)}
        if node_type == "reply-node":
            return {**base, "type": "answer", "data": {"answer": self._reply(node_id, data)}}
        if node_type == "search-knowledge-node":
            return {**base, "type": "knowledge_retrieval", "data": self._knowledge(node_id, data)}
        if node_type in ("ai-chat-node", "question-node"):
            return {**base, "type": "llm", "data": self._llm(node_id, data)}
        if node_type == "condition-node":
            return {**base, "type": "if_else", "data": self._condition(node_id, data)}
        if node_type == "variable-aggregation-node":
            return {**base, "type": "code", "data": self._aggregation(node_id, data)}
        if node_type == "parameter-extraction-node":
            return {**base, "type": "parameter_extractor", "data": self._extractor(node_id, data)}
        if node_type == "loop-node":
            return {**base, "type": "iteration", "data": self._loop(node_id, data)}
        if node_type == "application-node":
            return {**base, "type": "code", "data": self._application(node_id, data)}
        self.result.add("error", "UNSUPPORTED_NODE", f"暂不支持 MaxKB 节点类型：{node_type}", node_id)
        return None

    def _fallback_final(self, skipped: set[str]) -> tuple[str, float, float, str] | None:
        """没有 is_result 时，取拓扑末端的可输出节点。"""
        has_out = {
            str(edge.get("sourceNodeId") or edge.get("source") or "")
            for edge in self.edges
        }
        candidates: list[tuple[str, float, float, str]] = []
        for node in self.nodes:
            node_id = str(node.get("id") or "")
            node_type = str(node.get("type") or "")
            if node_id in skipped or node_id in has_out or node_type not in FINAL_FIELDS:
                continue
            candidates.append((
                node_id,
                float(node.get("x") or 0),
                float(node.get("y") or 0),
                str((node.get("properties") or {}).get("stepName") or node_id),
            ))
        return candidates[-1] if candidates else None

    def _reply(self, node_id: str, data: dict[str, Any]) -> str:
        content = self.rewrite_text(data.get("content") or data.get("answer") or "", node_id)
        if content:
            return content
        # reply_type=referencing：不写模板，直接引用某个节点的输出。
        fields = data.get("fields") or []
        if isinstance(fields, (list, tuple)) and len(fields) >= 2:
            target = str(fields[0])
            if target in self.node_by_id:
                return f"{{{{#{target}.{self.map_field(target, str(fields[1]))}#}}}}"
        return ""

    def _tool(self, node_id: str, data: dict[str, Any]) -> dict[str, Any]:
        code = str(data.get("code") or "")
        match = FUNC_RE.search(code)
        inputs = {
            str(item.get("name")): item.get("value")
            for item in data.get("input_field_list") or []
            if isinstance(item, dict) and item.get("name")
        }
        if not code.strip() or not match:
            # MaxKB 的应用快照不总是内嵌自定义工具代码；仍然生成一个可编辑的
            # 占位代码节点，让草稿能落库，用户再在编辑器里补代码。
            self.result.add(
                "warning", "TOOL_CODE_MISSING",
                f"节点「{self._title(node_id)}」没有工具代码，已生成占位节点，请在编辑器里粘贴工具代码",
                node_id,
            )
            return {
                "language": "python3",
                "code": "def main(variables):\n    # TODO: 粘贴 MaxKB 工具代码\n    return {'result': ''}\n",
                "variables": [
                    {"name": name, "value": self.source_ref(value)}
                    for name, value in inputs.items()
                ],
                "outputs": [{"name": "result", "type": "string"}],
                "timeout": 60,
            }
        if re.search(r"^def\s+main\s*\(", code, re.MULTILINE):
            # 已经是 enjiu-mind 代码节点约定（main(variables)）时直接沿用。
            return {
                "language": "python3",
                "code": code.rstrip() + "\n",
                "variables": [
                    {"name": name, "value": self.source_ref(value)}
                    for name, value in inputs.items()
                ],
                "outputs": [{"name": "result", "type": "string"}],
                "timeout": 60,
            }
        func_name, arg_text = match.group(1), match.group(2)
        args = [
            part.strip().split("=", 1)[0].strip().lstrip("*")
            for part in arg_text.split(",")
            if part.strip()
        ]
        override = self.tool_overrides.get(node_id) or self.tool_overrides.get(str(data.get("name") or "")) or {}
        if isinstance(override, dict):
            inputs.update(override.get("args") or {})
        for name in args:
            if name not in inputs:
                self.result.add(
                    "warning", "TOOL_ARG_MISSING",
                    f"节点「{self._title(node_id)}」的工具函数参数 {name!r} 没有对应输入，请在编辑器里补充",
                    node_id,
                )
        for name in inputs:
            if name not in args:
                self.result.add(
                    "warning", "TOOL_INPUT_UNUSED",
                    f"节点「{self._title(node_id)}」的工具输入 {name!r} 未被函数使用",
                    node_id,
                )
        call_args = ", ".join(f"variables.get({name!r})" for name in args)
        wrapper = f"\n\ndef main(variables):\n    return {{'result': {func_name}({call_args})}}\n"
        return {
            "language": "python3",
            "code": code.rstrip() + wrapper,
            "variables": [{"name": name, "value": self.source_ref(inputs.get(name, ""))} for name in args],
            "outputs": [{"name": "result", "type": "string"}],
            "timeout": 60,
        }

    def _aggregation(self, node_id: str, data: dict[str, Any]) -> dict[str, Any]:
        """变量聚合：每组一个输出字段，下游按 {{#node.field#}} 引用。"""
        groups = [item for item in data.get("group_list") or [] if isinstance(item, dict)]
        variables: list[dict[str, Any]] = []
        outputs: list[dict[str, str]] = []
        lines: list[str] = []
        used: set[str] = set()
        for index, group in enumerate(groups, start=1):
            name = str(group.get("field") or group.get("label") or f"group_{index}").strip()
            if not name or name in used:
                name = f"group_{index}"
            used.add(name)
            refs = [
                self.source_ref(item.get("variable"))
                for item in group.get("variable_list") or []
                if isinstance(item, dict)
            ]
            if len(refs) > 1:
                self.result.add(
                    "warning", "AGGREGATION_FIRST_VALUE",
                    f"节点「{self._title(node_id)}」的分组 {name!r} 有多个变量，已使用第一个",
                    node_id,
                )
            variables.append({"name": name, "value": refs[0] if refs else ""})
            outputs.append({"name": name, "type": "string"})
            lines.append(f"        {name!r}: variables.get({name!r}),")
        if not variables:
            self.result.add(
                "warning", "AGGREGATION_EMPTY",
                f"节点「{self._title(node_id)}」没有可聚合的变量，已生成空占位",
                node_id,
            )
        code = "def main(variables):\n    return {\n" + "\n".join(lines) + "\n    }\n"
        return {
            "language": "python3",
            "code": code,
            "variables": variables,
            "outputs": outputs or [{"name": "result", "type": "string"}],
            "timeout": 60,
        }

    def _extractor(self, node_id: str, data: dict[str, Any]) -> dict[str, Any]:
        fields: list[dict[str, Any]] = []
        used: set[str] = set()
        for index, item in enumerate(data.get("variable_list") or [], start=1):
            if not isinstance(item, dict):
                continue
            name = str(item.get("field") or item.get("label") or f"field_{index}").strip()
            if not _NAME_RE.match(name) or name in used:
                fallback = f"field_{index}"
                self.result.add(
                    "warning", "EXTRACT_FIELD_RENAMED",
                    f"节点「{self._title(node_id)}」的提取字段 {name!r} 不能直接用作变量名，已改名为 {fallback}",
                    node_id,
                )
                name = fallback
            used.add(name)
            fields.append({
                "name": name,
                "type": _PARAM_TYPES.get(str(item.get("parameter_type") or "string").lower(), "string"),
                "description": str(item.get("desc") or item.get("label") or name)[:200],
                "required": False,
            })
        if not fields:
            raise ValueError("参数提取节点没有可用字段")
        input_ref = data.get("input_variable")
        if isinstance(input_ref, (list, tuple)) and len(input_ref) >= 2:
            input_value = self.source_ref([input_ref[0], self.map_field(str(input_ref[0]), str(input_ref[1]))])
        else:
            input_value = self.start_expr("question")
            self.result.add(
                "warning", "QUERY_FALLBACK",
                f"节点「{self._title(node_id)}」没有输入引用，已回退到 question",
                node_id,
            )
        params = data.get("model_params_setting") or {}
        result: dict[str, Any] = {
            "input": input_value,
            "fields": fields,
            "provider": "",
            "model": "",
            "model_type": "llm",
            "timeout": 300,
        }
        max_tokens = params.get("max_tokens")
        if max_tokens is not None:
            result["max_tokens"] = int(max_tokens)
        return result

    def _application(self, node_id: str, data: dict[str, Any]) -> dict[str, Any]:
        """应用调用节点：enjiu-mind 没有同类节点，生成透传占位并提示手动替换。"""
        question = data.get("question_reference_address")
        if isinstance(question, (list, tuple)) and len(question) >= 2:
            value = self.source_ref([question[0], self.map_field(str(question[0]), str(question[1]))])
        else:
            value = self.start_expr("question")
        self.result.add(
            "warning", "APP_CALL_PLACEHOLDER",
            f"节点「{self._title(node_id)}」原为调用 MaxKB 应用 {data.get('application_id') or ''}，"
            "enjiu-mind 没有应用调用节点，已生成把问题原样返回的占位，请手动替换为等价能力",
            node_id,
        )
        return {
            "language": "python3",
            "code": "def main(variables):\n    return {'result': variables.get('question')}\n",
            "variables": [{"name": "question", "value": value}],
            "outputs": [{"name": "result", "type": "string"}],
            "timeout": 120,
        }

    def _scoped(self, nodes: list[dict[str, Any]], edges: list[dict[str, Any]], start_id: str) -> "MaxKBMigration":
        """复制一份转换器处理循环子图：共享结果与开始变量，只替换本层节点表。"""
        clone = copy.copy(self)
        clone.nodes = [item for item in nodes if isinstance(item, dict)]
        clone.edges = [item for item in edges if isinstance(item, dict)]
        clone.node_by_id = {
            str(item.get("id")): item for item in clone.nodes if item.get("id") is not None
        }
        clone.step_to_id = {}
        for item in clone.nodes:
            step = str((item.get("properties") or {}).get("stepName") or "").strip()
            node_id = str(item.get("id") or "")
            if step and node_id and step not in clone.step_to_id:
                clone.step_to_id[step] = node_id
        clone.step_to_id.setdefault("循环开始", start_id)
        clone.step_to_id.setdefault("loop-start-node", start_id)
        clone.start_id = start_id
        clone._history_warned = set()
        clone._outer_map = {}
        clone._outer_heads = set()
        return clone

    def _loop(self, node_id: str, data: dict[str, Any]) -> dict[str, Any]:
        body = data.get("loop_body") or {}
        body_nodes = [
            item for item in body.get("nodes") or []
            if isinstance(item, dict) and item.get("type") != "loop-start-node"
        ]
        body_edges = []
        for item in body.get("edges") or []:
            if not isinstance(item, dict):
                continue
            edge = dict(item)
            # 循环体自己的开始节点在 enjiu-mind 里叫 iteration 子图 start，需要改指向。
            for key in ("sourceNodeId", "targetNodeId", "source", "target"):
                if str(edge.get(key) or "") == "loop-start-node":
                    edge[key] = node_id + "_start"
            body_edges.append(edge)
        start_id = node_id + "_start"
        end_id = self._unique_id(f"{node_id}_end")
        scope = self._scoped(body_nodes, body_edges, start_id)

        # 循环体常引用循环外节点（例如循环前的变量聚合）；子图不共享父级变量池，
        # 这里把外部引用收集成迭代节点的 context，按值传入每一项子图。
        refs: list[tuple[str, str]] = []

        def _scan(value: Any) -> None:
            if isinstance(value, dict):
                for item in value.values():
                    _scan(item)
            elif isinstance(value, (list, tuple)):
                for item in value:
                    _scan(item)
            elif isinstance(value, str):
                for match in REF_RE.finditer(value):
                    inner = match.group(1).strip()
                    if "#" in inner or "." not in inner:
                        continue
                    head, field_name = inner.rsplit(".", 1)
                    refs.append((head.strip(), field_name.strip()))

        for item in body_nodes:
            _scan(self._node_data(item))
        local_heads = set(scope.step_to_id) | {"开始", "start", "global", "base-node"}
        context: dict[str, str] = {}
        outer_map: dict[tuple[str, str], str] = {}
        for head, field_name in refs:
            if head in local_heads:
                continue
            outer_id = self.step_to_id.get(head)
            if not outer_id or (head, field_name) in outer_map:
                continue
            name = f"ctx_{len(outer_map) + 1}"
            outer_map[(head, field_name)] = name
            context[name] = (
                f"{{{{#{outer_id}.{self.map_field(outer_id, field_name)}#}}}}"
            )
            scope._outer_heads.add(head)
        if outer_map:
            scope._outer_map = outer_map
            self.result.add(
                "warning", "LOOP_OUTER_CONTEXT",
                f"循环节点「{self._title(node_id)}」的循环体引用了循环外的 "
                f"{len({head for head, _ in outer_map})} 个节点，已作为循环上下文按值传入",
                node_id,
            )

        converted_nodes: list[dict[str, Any]] = []
        skipped: set[str] = set()
        inner_finals: list[tuple[str, str]] = []
        last_output: tuple[str, str] | None = None
        converted_ids: list[str] = []
        for item in body_nodes:
            inner_id = str(item.get("id") or "")
            inner_type = str(item.get("type") or "")
            try:
                converted = scope._convert_node(item)
            except Exception as exc:  # noqa: BLE001
                self.result.add(
                    "error", "NODE_CONVERT_FAILED",
                    f"循环体节点转换失败：{exc}", inner_id,
                )
                skipped.add(inner_id)
                continue
            if converted is None:
                skipped.add(inner_id)
                continue
            converted_nodes.append(converted)
            converted_ids.append(inner_id)
            if inner_type in FINAL_FIELDS:
                last_output = (inner_id, FINAL_FIELDS[inner_type])
                if scope._node_data(item).get("is_result") is True:
                    inner_finals.append(last_output)
        converted_edges = [
            edge for edge in (scope._convert_edge(item, skipped) for item in body_edges) if edge
        ]

        # 子图输出优先取「末端节点」（真正的最后一步），其次取标记了 is_result 的节点。
        has_out = {str(edge.get("source") or "") for edge in converted_edges}
        terminals = [
            (inner_id, FINAL_FIELDS[scope.source_type(inner_id)])
            for inner_id in converted_ids
            if inner_id not in has_out and scope.source_type(inner_id) in FINAL_FIELDS
        ]
        finals = terminals or inner_finals
        if not finals and last_output is not None:
            finals.append(last_output)
        for inner_id, _field in finals:
            converted_edges.append({
                "id": self._unique_id(f"{inner_id}->{end_id}"),
                "source": inner_id,
                "target": end_id,
                "sourceHandle": None,
            })

        outputs: list[dict[str, str]] = []
        used: set[str] = set()
        for inner_id, field_name in finals:
            name = "answer" if field_name in ("text", "answer", "results") else "result"
            if name in used:
                name = f"{name}_{len(used) + 1}"
            used.add(name)
            outputs.append({"name": name, "value": f"{{{{#{inner_id}.{field_name}#}}}}"})

        if not converted_nodes:
            self.result.add(
                "error", "LOOP_BODY_EMPTY",
                f"循环节点「{self._title(node_id)}」的循环体没有可迁移节点", node_id,
            )

        start_node = {
            "id": start_id,
            "type": "start",
            "title": "循环开始",
            "position": {"x": float(((body_nodes[0] or {}).get("x")) or 0) - 240,
                         "y": float(((body_nodes[0] or {}).get("y")) or 0)},
            "data": {
                "trigger": "user_input",
                "variables": [
                    {"name": "index", "type": "number"},
                    {"name": "item", "type": "object"},
                    *({"name": name, "type": "object"} for name in context),
                ],
            },
        }
        end_node = {
            "id": end_id,
            "type": "end",
            "title": "循环结束",
            "position": {"x": float(((body_nodes[-1] or {}).get("x") if body_nodes else 0) or 0) + 240,
                         "y": float(((body_nodes[-1] or {}).get("y") if body_nodes else 0) or 0)},
            "data": {"outputs": outputs or [{"name": "answer", "value": ""}]},
        }

        loop_type = str(data.get("loop_type") or "ARRAY").upper()
        array = data.get("array")
        if loop_type == "ARRAY" and isinstance(array, (list, tuple)) and len(array) >= 2:
            items = self.source_ref([array[0], self.map_field(str(array[0]), str(array[1]))])
        else:
            self.result.add(
                "warning", "LOOP_TYPE_UNSUPPORTED",
                f"循环节点「{self._title(node_id)}」的类型 {loop_type} 暂不自动转换，已回退为 question 上的空循环，请在编辑器里修正",
                node_id,
            )
            items = self.start_expr("question")

        loop_data: dict[str, Any] = {
            "items": items,
            "subgraph": {
                "version": "1.0",
                "nodes": [start_node, *converted_nodes, end_node],
                "edges": converted_edges,
                "features": {},
            },
            "concurrency": 1,
            "timeout": 300,
            "error_policy": "terminate",
        }
        if context:
            loop_data["context"] = context
        return loop_data

    def _document(self, node_id: str, data: dict[str, Any]) -> dict[str, Any]:
        docs = data.get("document_list") or []
        if isinstance(docs, (list, tuple)) and len(docs) >= 2:
            url = self.source_ref([docs[0], docs[1]])
        elif isinstance(docs, str):
            url = self.rewrite_text(docs, node_id)
        else:
            self.result.add("error", "DOCUMENT_SOURCE_MISSING", "文档节点没有 document_list", node_id)
            url = ""
        if isinstance(docs, (list, tuple)) and len(docs) > 2:
            self.result.add(
                "warning", "MULTI_DOCUMENT",
                f"节点「{self._title(node_id)}」引用了多个文档来源，已使用第一个",
                node_id,
            )
        return {"url": url, "max_chars": 100000, "download_timeout": 30, "parse_timeout": 300}

    def _knowledge(self, node_id: str, data: dict[str, Any]) -> dict[str, Any]:
        names = [
            str(item.get("name") or "")
            for item in data.get("knowledge_list") or []
            if isinstance(item, dict)
        ]
        if len(names) > 1:
            self.result.add(
                "warning", "MULTI_KB",
                f"节点「{self._title(node_id)}」只支持一个知识库，已使用第一个",
                node_id,
            )
        setting = data.get("knowledge_setting") or {}
        top_k = int(setting.get("top_n") or 5)
        if top_k > MAX_TOP_K:
            self.result.add(
                "warning", "TOP_K_CLAMPED",
                f"节点「{self._title(node_id)}」的 top_n={top_k} 已截断到 {MAX_TOP_K}",
                node_id,
            )
            top_k = MAX_TOP_K
        query_ref = data.get("question_reference_address")
        if isinstance(query_ref, (list, tuple)) and len(query_ref) >= 2:
            query = self.source_ref([query_ref[0], self.map_field(str(query_ref[0]), str(query_ref[1]))])
        else:
            query = self.start_expr("question")
            self.result.add(
                "warning", "QUERY_FALLBACK",
                f"节点「{self._title(node_id)}」没有问题引用，已回退到 question",
                node_id,
            )
        return {
            "kb_id": 0,
            "query": query,
            "top_k": max(1, top_k),
            "score_threshold": float(setting.get("similarity") or 0),
            "max_chars": int(setting.get("max_paragraph_char_number") or 10000),
        }

    def _llm(self, node_id: str, data: dict[str, Any]) -> dict[str, Any]:
        params = data.get("model_params_setting") or {}
        result: dict[str, Any] = {
            "provider": "",
            "model": "",
            "model_type": "llm",
            "system_prompt": self.rewrite_text(data.get("system") or "", node_id),
            "prompt": self.rewrite_text(data.get("prompt") or "", node_id),
            "temperature": params.get("temperature", data.get("temperature", 0.7)),
            "stream": True,
            "is_result": data.get("is_result") is True,
            "timeout": 120,
        }
        max_tokens = params.get("max_tokens", data.get("max_tokens"))
        if max_tokens is not None:
            result["max_tokens"] = int(max_tokens)
        # MaxKB 的 model_setting 控制是否展示思考过程；enjiu 默认展示，这里只承接“关闭”。
        model_setting = data.get("model_setting") or {}
        if isinstance(model_setting, dict) and model_setting.get("reasoning_content_enable") is False:
            result["show_reasoning"] = False
        return result

    def _condition(self, node_id: str, data: dict[str, Any]) -> dict[str, Any]:
        branches = data.get("branch") or data.get("branches") or []
        cases: list[dict[str, Any]] = []
        for branch in branches:
            if not isinstance(branch, dict) or str(branch.get("type") or "").upper() == "ELSE":
                continue
            conditions = branch.get("condition_list") or branch.get("conditions") or branch.get("conditionList") or []
            converted = []
            for cond in conditions:
                if not isinstance(cond, dict):
                    continue
                left = cond.get("field", cond.get("left"))
                left = (
                    self.source_ref([left[0], self.map_field(str(left[0]), str(left[1]))])
                    if isinstance(left, (list, tuple)) and len(left) >= 2
                    else self.rewrite_text(left or "", node_id)
                )
                op_raw = str(cond.get("compare") or cond.get("operator") or "eq").strip()
                op = OPERATOR_ALIASES.get(op_raw.lower(), op_raw.lower())
                if op not in OPERATORS:
                    self.result.add("error", "UNSUPPORTED_OPERATOR", f"不支持的条件运算符：{op_raw!r}", node_id)
                right = cond.get("value", cond.get("right", ""))
                right = (
                    self.source_ref([right[0], right[1]])
                    if isinstance(right, (list, tuple)) and len(right) >= 2
                    else self.rewrite_text(right, node_id)
                )
                converted.append({"left": left, "operator": op, "right": right})
            logical = str(branch.get("condition") or "and").strip().lower()
            cases.append({
                "id": str(branch.get("id") or f"case_{len(cases) + 1}"),
                "title": str(branch.get("type") or f"条件 {len(cases) + 1}")[:64],
                "logical": "or" if logical == "or" else "and",
                "conditions": converted,
            })
        if not cases:
            self.result.add("error", "CONDITION_EMPTY", "条件节点没有可转换的分支", node_id)
        return {"cases": cases}

    def _else_ids(self, source_id: str) -> set[str]:
        node = self.node_by_id.get(source_id) or {}
        branches = self._node_data(node).get("branch") or self._node_data(node).get("branches") or []
        return {
            str(item.get("id"))
            for item in branches
            if isinstance(item, dict) and str(item.get("type") or "").upper() == "ELSE"
        }

    def _handle(self, edge: dict[str, Any], source_id: str) -> str | None:
        else_ids = self._else_ids(source_id)
        raw = edge.get("sourceHandle", edge.get("source_handle"))
        if raw not in (None, ""):
            value = str(raw)
            if value.startswith("case-"):
                value = value[5:]
            return "else" if value == "else" or value in else_ids else f"case-{value}"
        anchor = str(edge.get("sourceAnchorId") or edge.get("source_anchor_id") or "")
        if anchor.startswith(f"{source_id}_"):
            anchor = anchor[len(f"{source_id}_"):]
        if anchor.endswith("_right"):
            anchor = anchor[:-len("_right")]
        if not anchor:
            return None
        return "else" if anchor == "else" or anchor in else_ids else f"case-{anchor}"

    def _convert_edge(self, edge: dict[str, Any], skipped: set[str]) -> dict[str, Any] | None:
        source = str(edge.get("sourceNodeId") or edge.get("source") or "")
        target = str(edge.get("targetNodeId") or edge.get("target") or "")
        if not source or not target or source in skipped or target in skipped:
            return None
        source_type = self.source_type(source)
        handle = self._handle(edge, source) if source_type == "condition-node" else None
        if source_type == "condition-node" and not handle:
            self.result.add("error", "BRANCH_HANDLE_MISSING", "条件节点出边无法识别分支", source)
        edge_id = str(edge.get("id") or "")
        if not re.match(r"^[A-Za-z0-9_-]{1,64}$", edge_id):
            edge_id = self._unique_id(f"edge_{source}_{target}")
        return {"id": edge_id, "source": source, "target": target, "sourceHandle": handle}

    def _unique_id(self, raw: str) -> str:
        candidate = re.sub(r"[^A-Za-z0-9_-]", "_", raw)[:64] or "node"
        used = self._all_ids
        if candidate not in used:
            used.add(candidate)
            return candidate
        suffix = hashlib.md5(raw.encode("utf-8")).hexdigest()[:8]
        unique = f"{candidate[:55]}_{suffix}"[:64]
        used.add(unique)
        return unique


def preview_maxkb_snapshot(
    snapshot: dict[str, Any], options: dict[str, Any] | None = None
) -> MigrationResult:
    return MaxKBMigration(snapshot, options).convert()
