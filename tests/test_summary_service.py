"""知识概览与按需产物（知识总结 / 知识图解 / 思维导图）测试。

LLM 与模型中心全部打桩，不发真实网络请求。

契约要点：
- `summary_service.parse_summary_json` 返回**知识概览字符串**（知识点已下线）
- `summarize_document` 返回 `(outcome, 概览文本)` 二元组
- 三种按需产物由 `artifact_service` 负责，缓存在 `result_json.artifacts[kind]`
"""
import json
from types import SimpleNamespace

import pytest

from app.core.config import settings
from app.services import artifact_service, summary_service


# ═══════════════════════════ 知识概览：解析与清洗 ═══════════════════════════


@pytest.mark.parametrize(
    "text,expected",
    [
        ('{"overview": "课程共三章。", "knowledge_points": []}', "课程共三章。"),
        # 旧字段名仍兼容
        ('{"summary": "旧摘要", "key_points": ["K"]}', "旧摘要"),
        # Markdown 代码块包裹
        ('```json\n{"overview": "摘要"}\n```', "摘要"),
        # 前后带解释文字
        ('好的：{"overview": "S"} 以上。', "S"),
        # 只有知识点没有 overview：概览为空
        ('{"knowledge_points": [{"topic": "T"}]}', ""),
    ],
)
def test_parse_summary_json_tolerates_noise(text, expected):
    assert summary_service.parse_summary_json(text) == expected


def test_parse_summary_json_raises_on_garbage():
    with pytest.raises(ValueError):
        summary_service.parse_summary_json("完全不是 JSON")


def test_clean_summary_truncates():
    raw = json.dumps({"overview": "长" * 5000}, ensure_ascii=False)
    overview = summary_service.parse_summary_json(raw)
    assert len(overview) <= summary_service.MAX_SUMMARY_CHARS + 1
    assert overview.endswith("…")


def test_summary_service_no_longer_exposes_knowledge_points():
    """知识点抽取逻辑应已完全下线：模块里不该再留相关符号。"""
    for gone in (
        "KnowledgePoint",
        "_clean_knowledge_points",
        "_normalize_details",
        "MAX_KEY_POINT_CHARS",
    ):
        assert not hasattr(summary_service, gone), f"{gone} 应已删除"


def test_system_prompt_carries_overview_rules_only():
    prompt = summary_service._SYSTEM_PROMPT
    assert '"overview"' in prompt
    assert "知识概览" in prompt
    assert "腾讯乐享" in prompt          # 标杆范例
    assert "反面例子" in prompt
    assert "简体中文" in prompt
    assert "绝不编造数字" in prompt
    # 知识点相关约束必须已经清掉
    assert "知识点" not in prompt
    assert "knowledge_points" not in prompt


def test_summary_temperature_is_conservative():
    assert 0.2 <= summary_service.SUMMARY_TEMPERATURE <= 0.3


# ═══════════════════════════ summarize_document ════════════════════════════


def _stub_llm(monkeypatch, reply_or_exc):
    """打桩模型解析与同步调用；record 收集实际送出的 messages。"""
    from app.core.workflow_engine.executors.llm import LlmConfig

    record: dict = {}

    monkeypatch.setattr(
        "app.services.rag_chat_service.resolve_chat_llm",
        lambda db: LlmConfig("zhipu", "glm-4", "https://x", "k"),
    )

    def fake_chat(messages, *, api_base, api_key, model):
        record["messages"] = messages
        if isinstance(reply_or_exc, Exception):
            raise reply_or_exc
        return reply_or_exc

    monkeypatch.setattr(summary_service, "chat_text", fake_chat)
    return record


_OK_REPLY = json.dumps({"overview": "本课程讲解数据结构基础。"}, ensure_ascii=False)


def test_summarize_document_success(monkeypatch):
    record = _stub_llm(monkeypatch, _OK_REPLY)
    outcome, overview = summary_service.summarize_document(
        None, task_id="t1", filename="数据结构.pdf", markdown="# 数据结构\n二叉树…"
    )
    assert outcome.status == summary_service.SUMMARY_STATUS_BUILT
    assert overview == "本课程讲解数据结构基础。"
    assert outcome.summary == overview
    assert outcome.model == "glm-4"
    # result_json 摘要里不再有 key_point_count
    assert "key_point_count" not in outcome.to_result()
    body = record["messages"][-1]["content"]
    assert "数据结构.pdf" in body and "二叉树" in body


def test_summarize_document_truncates_long_input(monkeypatch):
    record = _stub_llm(monkeypatch, _OK_REPLY)
    monkeypatch.setattr(settings, "SUMMARY_MAX_INPUT_CHARS", 100)
    summary_service.summarize_document(
        None, task_id="t2", filename="f.mp4", markdown="字" * 5000
    )
    body = record["messages"][-1]["content"]
    assert "字" * 100 in body
    assert "字" * 120 not in body


def test_summarize_document_retries_then_fails(monkeypatch):
    _stub_llm(monkeypatch, RuntimeError("模型 429"))
    monkeypatch.setattr(summary_service.time, "sleep", lambda s: None)
    outcome, overview = summary_service.summarize_document(
        None, task_id="t3", filename="f.pdf", markdown="正文"
    )
    assert outcome.status == summary_service.SUMMARY_STATUS_FAILED
    assert "429" in outcome.error
    assert overview == ""


def test_summarize_document_bad_json_retries_with_repair_hint(monkeypatch):
    replies = iter(["不是 JSON", _OK_REPLY])
    record = _stub_llm(monkeypatch, None)
    monkeypatch.setattr(
        summary_service, "chat_text",
        lambda messages, **kw: (record.update(messages=messages), next(replies))[1],
    )
    monkeypatch.setattr(settings, "SUMMARY_MAX_RETRIES", 1)
    monkeypatch.setattr(summary_service.time, "sleep", lambda s: None)
    outcome, _ = summary_service.summarize_document(
        None, task_id="t4", filename="f.pdf", markdown="正文"
    )
    assert outcome.status == summary_service.SUMMARY_STATUS_BUILT
    assert [m["role"] for m in record["messages"]] == ["system", "user", "assistant", "user"]
    assert "JSON" in record["messages"][-1]["content"]


def test_summarize_document_empty_overview_retries(monkeypatch):
    replies = iter([json.dumps({"overview": ""}), _OK_REPLY])
    _stub_llm(monkeypatch, None)
    monkeypatch.setattr(summary_service, "chat_text", lambda messages, **kw: next(replies))
    monkeypatch.setattr(settings, "SUMMARY_MAX_RETRIES", 1)
    monkeypatch.setattr(summary_service.time, "sleep", lambda s: None)
    outcome, overview = summary_service.summarize_document(
        None, task_id="t5", filename="f.pdf", markdown="正文"
    )
    assert outcome.status == summary_service.SUMMARY_STATUS_BUILT
    assert overview == "本课程讲解数据结构基础。"


def test_summarize_document_skips_when_disabled(monkeypatch):
    monkeypatch.setattr(settings, "SUMMARY_ENABLED", False)
    outcome, _ = summary_service.summarize_document(
        None, task_id="t6", filename="f.pdf", markdown="正文"
    )
    assert outcome.status == summary_service.SUMMARY_STATUS_SKIPPED


def test_summarize_document_skips_without_llm(monkeypatch):
    def no_model(db):
        raise RuntimeError("模型中心里没有可用的大语言模型")

    monkeypatch.setattr("app.services.rag_chat_service.resolve_chat_llm", no_model)
    outcome, overview = summary_service.summarize_document(
        None, task_id="t7", filename="f.pdf", markdown="正文"
    )
    assert outcome.status == summary_service.SUMMARY_STATUS_SKIPPED
    assert "模型中心" in outcome.error
    assert overview == ""


def test_summarize_document_skips_empty_markdown():
    outcome, _ = summary_service.summarize_document(
        None, task_id="t8", filename="f.pdf", markdown="   "
    )
    assert outcome.status == summary_service.SUMMARY_STATUS_SKIPPED


# ═══════════════════════════ 按需产物的输出清洗 ════════════════════════════


def test_strip_fence_removes_mermaid_fence():
    assert artifact_service._strip_fence("```mermaid\nflowchart TD\nA-->B\n```") == \
        "flowchart TD\nA-->B"


def test_clean_diagram_keeps_flowchart_head():
    body = artifact_service._clean_diagram(
        '```mermaid\nflowchart TD\n  A["身份认证绕过"] --> B["接管后台"]\n```')
    assert body.startswith("flowchart TD")
    assert "身份认证绕过" in body


def test_clean_diagram_drops_leading_prose():
    """模型爱在源码前面写一句「以下是…」，渲染器会因此报错。"""
    body = artifact_service._clean_diagram(
        "以下是知识图解：\nflowchart LR\nA-->B")
    assert body.startswith("flowchart LR")
    assert "以下是" not in body


def test_clean_diagram_prepends_head_when_missing():
    body = artifact_service._clean_diagram("A-->B")
    assert body.startswith("flowchart TD")


def test_clean_mindmap_prepends_head_and_normalises_tabs():
    body = artifact_service._clean_mindmap("root((主题))\n\t分支")
    assert body.startswith("mindmap")
    assert "\t" not in body


def test_clean_mindmap_drops_leading_prose():
    body = artifact_service._clean_mindmap("好的，这是思维导图：\nmindmap\n  root((主题))")
    assert body.startswith("mindmap")
    assert "好的" not in body


def test_clean_markdown_drops_opening_filler():
    body = artifact_service._clean_markdown("好的，以下是知识总结：\n\n知识总结：漏洞分析\n一、基本信息")
    assert body.startswith("知识总结：漏洞分析")


def test_clean_markdown_keeps_normal_first_line():
    """首行本来就是标题时不能被当成开场白砍掉。"""
    body = artifact_service._clean_markdown("知识总结：漏洞分析\n一、基本信息")
    assert body.startswith("知识总结：漏洞分析")


def test_cleaners_cap_length():
    long_text = "字" * (artifact_service.MAX_ARTIFACT_CHARS + 500)
    for kind, cleaner in artifact_service._CLEANERS.items():
        assert len(cleaner(long_text)) <= artifact_service.MAX_ARTIFACT_CHARS + 1


# ═══════════════════════════ 缓存读写（只生成一次） ═════════════════════════


def _task(result_json=None):
    return SimpleNamespace(result_json=result_json)


def test_read_cached_requires_built_and_content():
    """失败/空记录不算缓存，否则点一次失败就再也生成不出来。"""
    failed = json.dumps({"artifacts": {
        "diagram": {"status": "failed", "error": "超时"}}}, ensure_ascii=False)
    assert artifact_service.read_cached(_task(failed), "diagram") is None

    empty = json.dumps({"artifacts": {
        "diagram": {"status": "built", "content": ""}}}, ensure_ascii=False)
    assert artifact_service.read_cached(_task(empty), "diagram") is None

    ok = json.dumps({"artifacts": {
        "diagram": {"status": "built", "content": "flowchart TD\nA-->B"}}},
        ensure_ascii=False)
    cached = artifact_service.read_cached(_task(ok), "diagram")
    assert cached is not None and "flowchart" in cached["content"]


def test_read_artifacts_tolerates_dirty_data():
    for dirty in (None, "", "not-json", '{"a":1}', '{"artifacts":"x"}'):
        assert artifact_service.read_artifacts(_task(dirty)) == {}


def test_store_artifact_preserves_sibling_keys():
    """写产物不能把 result_json 里原有的 chunk_count / models 冲掉。"""
    task = _task(json.dumps(
        {"chunk_count": 128, "models": [{"purpose": "embedding", "model": "bge-m3"}]},
        ensure_ascii=False))
    artifact_service.store_artifact(task, artifact_service.ArtifactOutcome(
        kind="mindmap", status="built", content="mindmap\n  root((主题))",
        model="glm-4", generated_at="2026-09-24T15:00:00"))
    data = json.loads(task.result_json)
    assert data["chunk_count"] == 128
    assert data["models"][0]["model"] == "bge-m3"
    assert data["artifacts"]["mindmap"]["status"] == "built"
    assert artifact_service.read_cached(task, "mindmap") is not None


def test_store_artifact_keeps_other_kinds():
    task = _task(None)
    artifact_service.store_artifact(task, artifact_service.ArtifactOutcome(
        kind="summary", status="built", content="知识总结：X"))
    artifact_service.store_artifact(task, artifact_service.ArtifactOutcome(
        kind="diagram", status="built", content="flowchart TD\nA-->B"))
    artifacts = artifact_service.read_artifacts(task)
    assert set(artifacts) == {"summary", "diagram"}


# ═══════════════════════════ generate_artifact ═════════════════════════════


def test_generate_artifact_rejects_unknown_kind():
    outcome = artifact_service.generate_artifact(
        None, task_id="a1", filename="f.pdf", markdown="正文", kind="nope")
    assert outcome.status == summary_service.SUMMARY_STATUS_FAILED
    assert "未知的产物类型" in outcome.error


def test_generate_artifact_skips_empty_markdown():
    outcome = artifact_service.generate_artifact(
        None, task_id="a2", filename="f.pdf", markdown="  ", kind="summary")
    assert outcome.status == summary_service.SUMMARY_STATUS_SKIPPED


def test_generate_artifact_skips_without_llm(monkeypatch):
    def no_model(db):
        raise RuntimeError("模型中心里没有可用的大语言模型")

    monkeypatch.setattr("app.services.rag_chat_service.resolve_chat_llm", no_model)
    outcome = artifact_service.generate_artifact(
        None, task_id="a3", filename="f.pdf", markdown="正文", kind="diagram")
    assert outcome.status == summary_service.SUMMARY_STATUS_SKIPPED


@pytest.mark.parametrize(
    "kind,reply,expect_prefix",
    [
        ("summary", "知识总结：漏洞分析\n一、基本信息", "知识总结："),
        ("diagram", "```mermaid\nflowchart TD\nA-->B\n```", "flowchart TD"),
        ("mindmap", "```mermaid\nmindmap\n  root((主题))\n```", "mindmap"),
    ],
)
def test_generate_artifact_success(monkeypatch, kind, reply, expect_prefix):
    from app.core.workflow_engine.executors.llm import LlmConfig

    monkeypatch.setattr(
        "app.services.rag_chat_service.resolve_chat_llm",
        lambda db: LlmConfig("zhipu", "glm-4", "https://x", "k"),
    )
    monkeypatch.setattr(
        artifact_service, "chat_text", lambda messages, **kw: reply)
    outcome = artifact_service.generate_artifact(
        None, task_id="a4", filename="f.pdf", markdown="正文", kind=kind)
    assert outcome.status == summary_service.SUMMARY_STATUS_BUILT
    assert outcome.content.startswith(expect_prefix)
    assert outcome.model == "glm-4"
    assert outcome.generated_at
    assert "```" not in outcome.content


def test_generate_artifact_failed_after_retries(monkeypatch):
    from app.core.workflow_engine.executors.llm import LlmConfig

    monkeypatch.setattr(
        "app.services.rag_chat_service.resolve_chat_llm",
        lambda db: LlmConfig("zhipu", "glm-4", "https://x", "k"),
    )
    monkeypatch.setattr(
        artifact_service, "chat_text",
        lambda messages, **kw: (_ for _ in ()).throw(RuntimeError("模型 429")))
    monkeypatch.setattr(artifact_service.time, "sleep", lambda s: None)
    outcome = artifact_service.generate_artifact(
        None, task_id="a5", filename="f.pdf", markdown="正文", kind="summary")
    assert outcome.status == summary_service.SUMMARY_STATUS_FAILED
    assert "429" in outcome.error


def test_artifact_kinds_are_the_expected_three():
    assert set(artifact_service.ARTIFACT_KINDS) == {"summary", "diagram", "mindmap"}


# ═══════════════════════════ 流式端点复用的三个小工具 ═══════════════════════


@pytest.mark.parametrize(
    "kind,marker",
    [("summary", "结构化知识总结"), ("diagram", "flowchart"), ("mindmap", "mindmap")],
)
def test_build_messages_uses_the_right_prompt(kind, marker):
    msgs = artifact_service.build_messages("f.pdf", "正文内容", kind)
    assert msgs[0]["role"] == "system" and msgs[1]["role"] == "user"
    assert marker in msgs[0]["content"]
    assert "f.pdf" in msgs[1]["content"] and "正文内容" in msgs[1]["content"]


def test_build_messages_caps_long_input():
    long_body = "字" * (artifact_service.MAX_ARTIFACT_INPUT_CHARS + 500)
    msgs = artifact_service.build_messages("f.pdf", long_body, "summary")
    body = msgs[1]["content"]
    # 正文段被截到上限（文件名等头部信息不计）
    assert "字" * artifact_service.MAX_ARTIFACT_INPUT_CHARS in body
    assert "字" * (artifact_service.MAX_ARTIFACT_INPUT_CHARS + 100) not in body


def test_clean_output_delegates_per_kind():
    assert artifact_service.clean_output(
        "diagram", "```mermaid\nflowchart TD\nA-->B\n```").startswith("flowchart TD")
    assert artifact_service.clean_output(
        "mindmap", "```mermaid\nmindmap\n  root((主题))\n```").startswith("mindmap")
    assert artifact_service.clean_output(
        "summary", "好的，以下是知识总结：\n\n知识总结：X").startswith("知识总结：X")
    # 未知类型原样返回（不炸）
    assert artifact_service.clean_output("unknown", "  raw  ") == "raw"


def test_resolve_llm_propagates_missing_model(monkeypatch):
    """模型中心没配时抛异常，由端点转成 error 事件——不能静默返回空产物。"""
    def no_model(db):
        raise RuntimeError("模型中心里没有可用的大语言模型")

    monkeypatch.setattr("app.services.rag_chat_service.resolve_chat_llm", no_model)
    with pytest.raises(RuntimeError):
        artifact_service.resolve_llm(None)


# ═══════════════════════════ 流水线接入 ════════════════════════════════════


def test_pipeline_summarize_writes_summary_and_clears_key_points(monkeypatch):
    from app.services import import_task_service

    monkeypatch.setattr(import_task_service, "update_progress", lambda *a, **kw: None)
    outcome = summary_service.SummaryOutcome(
        status=summary_service.SUMMARY_STATUS_BUILT,
        summary="新概览", model="glm-4")
    monkeypatch.setattr(
        summary_service, "summarize_document",
        lambda db, **kw: (outcome, "新概览"))
    task = SimpleNamespace(task_id="tp1", filename="课程.pdf",
                           summary="旧概览", key_points_json='["旧点"]')
    payload = import_task_service._summarize_document(
        None, task, SimpleNamespace(markdown="# 正文\n内容"))
    assert task.summary == "新概览"
    # 知识点已下线：历史列一并清空
    assert task.key_points_json is None
    assert payload == {"status": "built", "model": "glm-4"}


def test_pipeline_summarize_failure_clears_stale_and_never_raises(monkeypatch):
    """生成失败：旧列清空、返回 failed 摘要，绝不抛异常（红线约束）。"""
    from app.services import import_task_service

    monkeypatch.setattr(import_task_service, "update_progress", lambda *a, **kw: None)
    outcome = SimpleNamespace(
        status=summary_service.SUMMARY_STATUS_FAILED,
        summary="", error="RuntimeError: 模型 429")
    monkeypatch.setattr(
        summary_service, "summarize_document", lambda db, **kw: (outcome, ""))
    task = SimpleNamespace(task_id="tp2", filename="课程.pdf",
                           summary="旧概览", key_points_json='["旧点"]')
    payload = import_task_service._summarize_document(
        None, task, SimpleNamespace(markdown="# 正文\n内容"))
    assert task.summary is None and task.key_points_json is None
    assert payload["status"] == "failed"

    def explode(db, **kw):
        raise RuntimeError("意外异常")

    monkeypatch.setattr(summary_service, "summarize_document", explode)
    payload = import_task_service._summarize_document(
        None, SimpleNamespace(task_id="tp3", filename="f.pdf",
                              summary=None, key_points_json=None),
        SimpleNamespace(markdown="正文"))
    assert payload["status"] == summary_service.SUMMARY_STATUS_FAILED
