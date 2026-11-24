"""文档智能体代理的纯函数：证据编号替换与来源 payload。"""
from __future__ import annotations

from app.api.v1.endpoints import agent_chat


def test_rewrite_citations_maps_evidence_ids_to_numbers():
    evidence = [
        {"evidence_id": "E3"},
        {"evidence_id": "E7"},
    ]
    answer = "课程设置见 [E3]，培养目标见 [E7]，未知引用 [E9] 去掉。"
    rewritten = agent_chat._rewrite_citations(answer, evidence)
    assert "[1]" in rewritten
    assert "[2]" in rewritten
    assert "[E9]" not in rewritten
    assert "[E3]" not in rewritten


def test_answer_delta_separates_text_after_tool_result():
    """工具调用前后的两段回答要隔开，否则 "# 标题" 会粘在上一句后面。"""
    parts: list[str] = []
    tail, pending = agent_chat._append_answer_delta(
        parts, "", "我先获取文档的简要总览。", separator=False
    )
    tail, pending = agent_chat._append_answer_delta(
        parts, tail, "# 文档概览\n\n正文", separator=True
    )
    assert "".join(parts) == "我先获取文档的简要总览。\n\n# 文档概览\n\n正文"
    assert pending is False


def test_answer_delta_keeps_normal_stream_chunks_unchanged():
    parts: list[str] = []
    tail = ""
    for piece in ["# 文档", "概览", "\n\n正文"]:
        tail, _ = agent_chat._append_answer_delta(
            parts, tail, piece, separator=False
        )
    assert "".join(parts) == "# 文档概览\n\n正文"


def test_answer_delta_does_not_double_newline():
    parts = ["上一段\n"]
    tail, _ = agent_chat._append_answer_delta(
        parts, "\n", "# 下一段", separator=True
    )
    assert "".join(parts) == "上一段\n# 下一段"


def test_rewrite_citations_by_id_drops_unknown_ids():
    rewritten = agent_chat._rewrite_citations_by_id(
        "见 [E1][E2]，未知 [E9]", {"E1": 1, "E2": 2}
    )
    assert rewritten == "见 [1][2]，未知 "


def test_split_partial_citation_keeps_incomplete_marker():
    ready, tail = agent_chat._split_partial_citation("答案 [E")
    assert ready == "答案 " and tail == "[E"

    ready, tail = agent_chat._split_partial_citation("答案 [E1")
    assert ready == "答案 " and tail == "[E1"

    ready, tail = agent_chat._split_partial_citation("答案 [E1] 后续")
    assert ready == "答案 [E1] 后续" and tail == ""


def test_split_partial_citation_rejoins_across_stream_chunks():
    carry = ""
    emitted: list[str] = []
    for piece in ["见 [E", "1][E", "2] 结论"]:
        carry += piece
        ready, carry = agent_chat._split_partial_citation(carry)
        if ready:
            emitted.append(agent_chat._rewrite_citations_by_id(ready, {"E1": 1, "E2": 2}))
    if carry:
        emitted.append(agent_chat._rewrite_citations_by_id(carry, {"E1": 1, "E2": 2}))
    assert "".join(emitted) == "见 [1][2] 结论"


def test_source_payload_keeps_citation_metadata():
    payload = agent_chat._source_payload(
        {
            "chunk_id": "task:3",
            "doc_id": "task",
            "doc_name": "方案.docx",
            "doc_type": "text",
            "score": 0.75,
            "snippet": "正文",
            "chunk_index": 3,
            "section": "课程设置",
            "snippet_truncated": True,
            "total_chars": 3000,
            "table_rows": 8,
        }
    )
    assert payload["chunk_index"] == 3
    assert payload["snippet_truncated"] is True
    assert payload["table_rows"] == 8
    assert payload["score"] == 0.75
