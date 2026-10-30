"""最终结果节点的运行时选择器。"""
from __future__ import annotations

from types import SimpleNamespace

from app.services.answer_stream import AnswerStreamSelector


def _event(node_id: str, chunk: str = "", *, event_type: str = "answer"):
    key = "chunk" if event_type == "answer" else "delta"
    return SimpleNamespace(
        type=event_type,
        payload={"node_id": node_id, key: chunk},
    )


def test_auto_binds_first_executed_candidate_and_ignores_other_branch():
    selector = AnswerStreamSelector(
        candidates=[
            {"id": "llm_a", "title": "分支 A"},
            {"id": "llm_b", "title": "分支 B"},
        ]
    )

    accepted = selector.accept(_event("llm_b", "你"))
    assert accepted == ("llm_b", "你", True)
    assert selector.active_node_title == "分支 B"

    # 同一分支后续增量继续接收
    assert selector.accept(_event("llm_b", "好")) == ("llm_b", "好", False)
    # 未命中的分支即使冒出事件也不能混入
    assert selector.accept(_event("llm_a", "忽略")) is None
    assert selector.conflict_node_id == "llm_a"


def test_non_candidate_intermediate_llm_is_filtered():
    selector = AnswerStreamSelector(
        candidates=[{"id": "llm_final", "title": "最终"}]
    )
    assert selector.accept(_event("llm_middle", "中间结果")) is None
    assert selector.active_node_id is None
    assert selector.accept(_event("llm_final", "最终结果")) == (
        "llm_final",
        "最终结果",
        True,
    )


def test_fixed_node_keeps_legacy_behavior():
    selector = AnswerStreamSelector(
        candidates=[
            {"id": "llm_1", "title": "一"},
            {"id": "llm_2", "title": "二"},
        ],
        fixed_node_id="llm_1",
    )
    assert selector.accept(_event("llm_2", "忽略")) is None
    assert selector.accept(_event("llm_1", "保留")) == ("llm_1", "保留", True)


def test_node_delta_uses_delta_field():
    selector = AnswerStreamSelector(
        candidates=[{"id": "llm_1", "title": "最终"}],
        event_type="node.delta",
    )
    assert selector.accept(_event("llm_1", "增量", event_type="node.delta")) == (
        "llm_1",
        "增量",
        True,
    )


def test_no_candidates_does_not_leak_events():
    selector = AnswerStreamSelector()
    assert selector.accept(_event("llm_1", "不应输出")) is None
