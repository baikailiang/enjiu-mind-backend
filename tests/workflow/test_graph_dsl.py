"""阶段2：图 DSL 解析 / 校验 / 环检测测试。"""
import pytest

from app.core.workflow_engine import WorkflowDSLError, node_output_schema, parse_graph, topological_order, upstream_variables
from tests.workflow.conftest import make_dsl, make_edge, make_node


def test_parse_linear_graph():
    dsl = make_dsl(
        [
            make_node("start_1", "start", {"variables": [{"name": "q", "type": "string", "required": True}]}),
            make_node("end_1", "end"),
        ],
        [make_edge("start_1", "end_1")],
    )
    graph = parse_graph(dsl)
    assert graph.start_id == "start_1"
    assert graph.end_ids == ["end_1"]
    assert graph.next_nodes("start_1") == ["end_1"]
    assert graph.to_dict()["nodes"][0]["id"] == "start_1"


def test_missing_nodes():
    with pytest.raises(WorkflowDSLError, match="nodes"):
        parse_graph({"version": "1.0", "nodes": [], "edges": []})


def test_duplicate_node_id():
    with pytest.raises(WorkflowDSLError, match="重复"):
        parse_graph(make_dsl([make_node("a", "start"), make_node("a", "end")], []))


def test_edge_to_unknown_node():
    dsl = make_dsl([make_node("s", "start")], [make_edge("s", "ghost")])
    with pytest.raises(WorkflowDSLError, match="不存在"):
        parse_graph(dsl)


def test_two_start_nodes():
    dsl = make_dsl([make_node("s1", "start"), make_node("s2", "start")], [])
    with pytest.raises(WorkflowDSLError, match="开始节点"):
        parse_graph(dsl)


def test_no_start_node():
    dsl = make_dsl([make_node("e", "end")], [])
    with pytest.raises(WorkflowDSLError, match="开始节点"):
        parse_graph(dsl)


def test_self_loop_detected():
    dsl = make_dsl(
        [make_node("s", "start"), make_node("c", "code", {"code": "x"}), make_node("e", "end")],
        [make_edge("s", "c"), make_edge("c", "c"), make_edge("c", "e")],
    )
    with pytest.raises(WorkflowDSLError, match="循环依赖"):
        parse_graph(dsl)


def test_three_node_cycle_detected():
    dsl = make_dsl(
        [make_node("s", "start"), make_node("a", "code", {"code": "x"}), make_node("b", "code", {"code": "x"}), make_node("e", "end")],
        [make_edge("s", "a"), make_edge("a", "b"), make_edge("b", "a"), make_edge("a", "e")],
    )
    with pytest.raises(WorkflowDSLError, match="循环依赖"):
        parse_graph(dsl)


def test_diamond_no_cycle():
    dsl = make_dsl(
        [
            make_node("s", "start"),
            make_node("a", "code", {"code": "x"}),
            make_node("b", "code", {"code": "x"}),
            make_node("e", "end"),
        ],
        [make_edge("s", "a"), make_edge("s", "b"), make_edge("a", "e"), make_edge("b", "e")],
    )
    graph = parse_graph(dsl)
    assert topological_order(graph)[0] == "s"


def test_start_cannot_be_target_and_end_cannot_be_source():
    dsl = make_dsl([make_node("s", "start"), make_node("e", "end")], [make_edge("e", "s")])
    with pytest.raises(WorkflowDSLError, match="开始节点"):
        parse_graph(dsl)
    dsl2 = make_dsl([make_node("s", "start"), make_node("e", "end")], [make_edge("s", "e"), make_edge("e", "e")])
    with pytest.raises(WorkflowDSLError, match="结束节点"):
        parse_graph(dsl2)


def test_handle_only_allowed_on_if_else():
    dsl = make_dsl(
        [make_node("s", "start"), make_node("c", "code", {"code": "x"})],
        [make_edge("s", "c", handle="case-x")],
    )
    with pytest.raises(WorkflowDSLError, match="条件分支"):
        parse_graph(dsl)


def test_if_else_handle_must_match_config():
    cases = [{"id": "c1", "conditions": [{"left": 1, "operator": "eq", "right": 1}]}]
    ok = make_dsl(
        [make_node("s", "start"), make_node("b", "if_else", {"cases": cases}), make_node("e", "end")],
        [make_edge("s", "b"), make_edge("b", "e", handle="case-c1"), make_edge("b", "e", handle="else", edge_id="e2")],
    )
    parse_graph(ok)

    bad = make_dsl(
        [make_node("s", "start"), make_node("b", "if_else", {"cases": cases}), make_node("e", "end")],
        [make_edge("s", "b"), make_edge("b", "e", handle="case-nope")],
    )
    with pytest.raises(WorkflowDSLError, match="分支"):
        parse_graph(bad)


def test_unknown_node_type():
    with pytest.raises(WorkflowDSLError, match="不支持"):
        parse_graph(make_dsl([make_node("s", "quantum")], []))


def test_node_config_validation():
    with pytest.raises(WorkflowDSLError, match="模型"):
        parse_graph(make_dsl([make_node("s", "start"), make_node("l", "llm", {"model": ""})], [make_edge("s", "l")]))
    with pytest.raises(WorkflowDSLError, match="代码"):
        parse_graph(make_dsl([make_node("s", "start"), make_node("c", "code", {"code": " "})], [make_edge("s", "c")]))
    with pytest.raises(WorkflowDSLError, match="URL"):
        parse_graph(make_dsl([make_node("s", "start"), make_node("h", "http_request", {"url": "ftp://x"})], [make_edge("s", "h")]))


def test_capability_tool_node_validation():
    """能力调用节点按 source 校验；无 source 的旧 REST 配置仍然兼容。"""
    def parse_tool(data):
        return parse_graph(make_dsl(
            [make_node("s", "start"), make_node("t", "tool_call", data), make_node("e", "end")],
            [make_edge("s", "t"), make_edge("t", "e")],
        ))

    with pytest.raises(WorkflowDSLError, match="MCP 服务器"):
        parse_tool({"source": "mcp", "tool_id": 1})
    with pytest.raises(WorkflowDSLError, match="MCP 工具"):
        parse_tool({"source": "mcp", "server_id": 1})
    with pytest.raises(WorkflowDSLError, match="技能包"):
        parse_tool({"source": "skill"})
    with pytest.raises(WorkflowDSLError, match="来源"):
        parse_tool({"source": "http"})
    with pytest.raises(WorkflowDSLError, match="URL"):
        parse_tool({})

    mcp = parse_tool({"source": "mcp", "server_id": 16, "tool_id": 103}).node("t")
    mcp_names = [v["name"] for v in node_output_schema(mcp)]
    assert mcp_names == ["text", "structured", "raw", "source", "name"]
    skill = parse_tool({"source": "skill", "skill_id": 32}).node("t")
    assert [v["name"] for v in node_output_schema(skill)] == mcp_names
    legacy = parse_tool({"url": "https://example.com/api"}).node("t")
    assert [v["name"] for v in node_output_schema(legacy)] == ["status_code", "data", "body", "headers"]

    with pytest.raises(WorkflowDSLError, match="脚本"):
        parse_tool({"source": "skill", "skill_id": 32, "execution_mode": "script"})
    with pytest.raises(WorkflowDSLError, match="执行方式"):
        parse_tool({"source": "skill", "skill_id": 32, "execution_mode": "shell"})
    parse_tool({
        "source": "skill", "skill_id": 32, "execution_mode": "script",
        "script_path": "scripts/main.py",
    })


def test_node_output_schema():
    start = make_node("s", "start", {"variables": [{"name": "q", "type": "string"}]})
    assert node_output_schema(parse_graph(make_dsl([start, make_node("e", "end")], [make_edge("s", "e")])).node("s"))[0]["name"] == "q"
    llm = parse_graph(make_dsl([make_node("s", "start"), make_node("l", "llm", {"model": "gpt"}), make_node("e", "end")], [make_edge("s", "l"), make_edge("l", "e")]))
    names = [v["name"] for v in node_output_schema(llm.node("l"))]
    assert "text" in names and "usage" in names
    code = parse_graph(make_dsl([make_node("s", "start"), make_node("c", "code", {"code": "x", "outputs": [{"name": "v", "type": "number"}]}), make_node("e", "end")], [make_edge("s", "c"), make_edge("c", "e")]))
    assert node_output_schema(code.node("c"))[0]["name"] == "v"


def test_extractor_schema_expands_fields():
    """提取器输出按 fields 平铺（旧实现返回字面量 "*"，插出的引用运行时必挂）。"""
    dsl = parse_graph(make_dsl(
        [
            make_node("s", "start"),
            make_node("p", "parameter_extractor", {
                "input": "{{#s.q#}}",
                "fields": [
                    {"name": "order_id", "type": "string"},
                    {"name": "amount", "type": "number"},
                ],
            }),
            make_node("e", "end"),
        ],
        [make_edge("s", "p"), make_edge("p", "e")],
    ))
    names = [v["name"] for v in node_output_schema(dsl.node("p"))]
    assert names == ["order_id", "amount"]
    assert "*" not in names


def test_upstream_variables_visibility():
    dsl = make_dsl(
        [
            make_node("s", "start", {"variables": [{"name": "q", "type": "string"}]}),
            make_node("a", "code", {"code": "x"}),
            make_node("b", "code", {"code": "x"}),
            make_node("t", "template", {"template": "hi"}),
            make_node("e", "end"),
        ],
        [make_edge("s", "a"), make_edge("a", "t"), make_edge("s", "b"), make_edge("b", "e"), make_edge("t", "e")],
    )
    graph = parse_graph(dsl)
    upstream = {item["node_id"] for item in upstream_variables(graph, "e")}
    assert upstream == {"s", "a", "b", "t"}
    upstream_t = {item["node_id"] for item in upstream_variables(graph, "t")}
    assert upstream_t == {"s", "a"}


# ---------------- 开始节点触发方式（trigger）----------------

def _start_trigger_dsl() -> dict:
    """开始节点处于「还没选触发方式」状态（trigger=null）的线性图。"""
    return make_dsl(
        [make_node("s", "start", {"trigger": None, "variables": []}), make_node("e", "end")],
        [make_edge("s", "e")],
    )


def test_start_trigger_not_selected_blocked_on_full_validation():
    """trigger=null（新建工作流的初始态）：发布/运行的完整校验要拦下。"""
    with pytest.raises(WorkflowDSLError, match="尚未选择触发方式"):
        parse_graph(_start_trigger_dsl())


def test_start_trigger_none_allowed_for_draft():
    """保存草稿（require_node_config=False）放行未选触发方式的开始节点。"""
    graph = parse_graph(_start_trigger_dsl(), require_node_config=False)
    assert graph.start_id == "s"


def test_start_trigger_missing_defaults_to_user_input():
    """老工作流没有 trigger 字段：按「用户输入」处理，完整校验照常通过。"""
    dsl = make_dsl(
        [make_node("s", "start", {"variables": [{"name": "q", "type": "string", "required": True}]}), make_node("e", "end")],
        [make_edge("s", "e")],
    )
    graph = parse_graph(dsl)
    assert graph.start_id == "s"
