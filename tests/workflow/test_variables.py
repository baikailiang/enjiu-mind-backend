"""阶段2：变量池与解析器测试。"""
import pytest

from app.core.workflow_engine.variables import VariablePool, VariableResolutionError


def test_set_and_get_ref():
    pool = VariablePool()
    pool.set_node_outputs("llm_1", {"text": "你好", "usage": {"total_tokens": 5}})
    assert pool.get_ref("llm_1.text") == (True, "你好")
    assert pool.get_ref("llm_1.usage.total_tokens") == (True, 5)
    assert pool.get_ref("llm_1.missing") == (False, None)
    assert pool.get_ref("ghost.text") == (False, None)


def test_deep_path_with_list_index():
    pool = VariablePool()
    pool.set_node_outputs("http_1", {"json": {"items": [{"name": "a"}, {"name": "b"}]}})
    found, value = pool.get_ref("http_1.json.items.1.name")
    assert found and value == "b"
    assert pool.get_ref("http_1.json.items.9.name") == (False, None)


def test_exact_ref_preserves_type():
    pool = VariablePool()
    pool.set_node_outputs("code_1", {"count": 42, "payload": {"a": [1, 2]}})
    assert pool.resolve_value("{{#code_1.count#}}") == 42
    assert pool.resolve_value("{{#code_1.payload#}}") == {"a": [1, 2]}


def test_inline_substitution():
    pool = VariablePool()
    pool.set_node_outputs("start_1", {"q": "退款", "n": 3, "flag": True})
    assert pool.resolve_value("问题：{{#start_1.q#}}，数量：{{#start_1.n#}}") == "问题：退款，数量：3"
    assert pool.resolve_value("flag={{#start_1.flag#}}") == "flag=true"


def test_inline_substitution_serializes_containers():
    pool = VariablePool()
    pool.set_node_outputs("code_1", {"items": ["a", "b"]})
    assert pool.resolve_value("列表：{{#code_1.items#}}") == "列表：[\"a\", \"b\"]"


def test_missing_ref_raises():
    pool = VariablePool()
    with pytest.raises(VariableResolutionError, match="不存在"):
        pool.resolve_value("{{#ghost.x#}}")


def test_resolve_config_recursive():
    pool = VariablePool()
    pool.set_node_outputs("start_1", {"q": "hi", "n": 1})
    config = {
        "url": "http://x/{{#start_1.q#}}",
        "params": {"page": "{{#start_1.n#}}"},
        "body": {"deep": ["{{#start_1.q#}}", 5]},
        "plain": "no-ref",
        "num": 7,
    }
    resolved = pool.resolve_config(config)
    assert resolved["url"] == "http://x/hi"
    assert resolved["params"]["page"] == 1  # 精确引用保留类型
    assert resolved["body"]["deep"][0] == "hi"
    assert resolved["plain"] == "no-ref"
    assert resolved["num"] == 7


def test_resolve_template():
    pool = VariablePool()
    pool.set_node_outputs("start_1", {"q": "abc"})
    assert pool.resolve_template("A{{#start_1.q#}}B") == "AabcB"


def test_source_tracking():
    pool = VariablePool()
    pool.set_source("agg_1", "code_a")
    assert pool.source_of("agg_1") == "code_a"
    assert pool.source_of("agg_2") is None


def test_null_output_is_found():
    pool = VariablePool()
    pool.set_node_outputs("code_1", {"v": None})
    found, value = pool.get_ref("code_1.v")
    assert found and value is None
