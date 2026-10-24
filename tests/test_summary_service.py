"""知识概览与按需产物（知识总结 / 知识图解 / 思维导图）测试。

LLM 与模型中心全部打桩，不发真实网络请求。

契约要点：
- `summary_service.parse_summary_json` 返回 `ParsedSummary`（概览段落 + 结构化知识点）
- `summarize_document` 返回 `(outcome, 概览文本, 知识点 JSON)` 三元组
- 三种按需产物由 `artifact_service` 负责，缓存在 `result_json.artifacts[kind]`
"""
import json
from types import SimpleNamespace

import pytest

from app.core.config import settings
from app.services import artifact_service, summary_service, thinking_params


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
    parsed = summary_service.parse_summary_json(text)
    assert parsed.overview == expected


def test_parse_summary_json_raises_on_garbage():
    with pytest.raises(ValueError):
        summary_service.parse_summary_json("完全不是 JSON")


def test_parse_knowledge_points_new_format():
    parsed = summary_service.parse_summary_json(json.dumps({
        "overview": "O",
        "knowledge_points": [
            {"topic": "RBAC 权限模型", "core_concept": "按角色聚合权限。",
             "details": ["三个预置角色", "支持自定义"]},
            {"topic": "审计日志", "core_concept": "全操作留痕。", "details": []},
        ],
    }, ensure_ascii=False))
    assert len(parsed.knowledge_points) == 2
    first = parsed.knowledge_points[0]
    assert first.topic == "RBAC 权限模型"
    assert first.core_concept == "按角色聚合权限。"
    assert first.details == ["三个预置角色", "支持自定义"]
    assert parsed.knowledge_points[1].details == []


def test_parse_knowledge_points_legacy_and_dirty():
    """旧字符串数组与脏数据都要容错：坏条目丢弃，不炸整体。"""
    parsed = summary_service.parse_summary_json(json.dumps({
        "overview": "O",
        "knowledge_points": ["旧格式知识点", {"nope": 1}, 42, None,
                             {"topic": "", "core_concept": "", "details": []}],
    }, ensure_ascii=False))
    # 只有旧字符串与无效对象：字符串保留，空对象剔除
    assert [p.topic for p in parsed.knowledge_points] == ["旧格式知识点"]


def test_parse_knowledge_points_caps_count_and_details():
    """超过 8 条只留前 8 条，details 只留前 3 条（Prompt 约束的兜底）。"""
    parsed = summary_service.parse_summary_json(json.dumps({
        "overview": "O",
        "knowledge_points": [
            {"topic": f"点{i}", "details": [f"d{j}" for j in range(6)]}
            for i in range(10)
        ],
    }, ensure_ascii=False))
    assert len(parsed.knowledge_points) == 8
    assert all(len(p.details) == 3 for p in parsed.knowledge_points)


def test_knowledge_point_display_line():
    point = summary_service.KnowledgePoint(
        topic="T", core_concept="C", details=["D1", "D2"])
    assert point.display_line() == "T：C——D1"
    bare = summary_service.KnowledgePoint(topic="只 有 主 题")
    assert bare.display_line() == "只 有 主 题"


def test_clean_summary_truncates():
    raw = json.dumps({"overview": "长" * 5000}, ensure_ascii=False)
    overview = summary_service.parse_summary_json(raw).overview
    assert len(overview) <= summary_service.MAX_SUMMARY_CHARS + 1
    assert overview.endswith("…")


def test_system_prompt_requires_structured_output():
    prompt = summary_service._SYSTEM_PROMPT
    assert '"overview"' in prompt
    assert "knowledge_points" in prompt          # 结构化知识点是产物的一部分
    assert "topic" in prompt and "core_concept" in prompt and "details" in prompt
    assert "腾讯乐享" in prompt          # 标杆范例
    assert "反面例子" in prompt
    assert "简体中文" in prompt
    assert "绝不编造数字" in prompt
    assert "3-6 条" in prompt            # 知识点条数约束


def test_summary_temperature_is_conservative():
    assert 0.2 <= summary_service.SUMMARY_TEMPERATURE <= 0.3


# ═══════════════════════════ summarize_document ════════════════════════════


def _stub_llm(monkeypatch, reply_or_exc, *, vendor="zhipu", model="glm-4"):
    """打桩模型解析与同步调用；record 收集实际送出的 messages。"""
    from app.core.workflow_engine.executors.llm import LlmConfig

    record: dict = {}

    monkeypatch.setattr(
        "app.services.rag_chat_service.resolve_chat_llm",
        lambda db, *a, **kw: LlmConfig(vendor, model, "https://x", "k"),
    )

    def fake_chat(messages, *, api_base, api_key, model, extra_body=None):
        # extra_body 是「关掉深度思考」那条链路用的厂商参数，桩签名要跟着
        # chat_text 走，否则一加参数这里就 TypeError
        record["messages"] = messages
        record["extra_body"] = extra_body
        if isinstance(reply_or_exc, Exception):
            raise reply_or_exc
        return reply_or_exc

    monkeypatch.setattr(summary_service, "chat_text", fake_chat)
    return record


_OK_REPLY = json.dumps({"overview": "本课程讲解数据结构基础。"}, ensure_ascii=False)

_FULL_REPLY = json.dumps({
    "overview": "本课程讲解数据结构基础。",
    "knowledge_points": [
        {"topic": "二叉树", "core_concept": "每个节点最多两个子节点的树结构。",
         "details": ["遍历分前中后序"]},
    ],
}, ensure_ascii=False)


def test_summarize_document_success(monkeypatch):
    record = _stub_llm(monkeypatch, _OK_REPLY)
    outcome, overview, key_points_json = summary_service.summarize_document(
        None, task_id="t1", filename="数据结构.pdf", markdown="# 数据结构\n二叉树…"
    )
    assert outcome.status == summary_service.SUMMARY_STATUS_BUILT
    assert overview == "本课程讲解数据结构基础。"
    assert outcome.summary == overview
    assert outcome.model == "glm-4"
    # 模型没给知识点：JSON 为空串（调用方落 NULL），不是 "[]"
    assert key_points_json == ""
    assert "key_point_count" not in outcome.to_result()
    body = record["messages"][-1]["content"]
    assert "数据结构.pdf" in body and "二叉树" in body


def test_summarize_document_returns_structured_points(monkeypatch):
    _stub_llm(monkeypatch, _FULL_REPLY)
    outcome, _, key_points_json = summary_service.summarize_document(
        None, task_id="t1b", filename="数据结构.pdf", markdown="正文"
    )
    assert outcome.status == summary_service.SUMMARY_STATUS_BUILT
    points = json.loads(key_points_json)
    assert points[0]["topic"] == "二叉树"
    assert points[0]["details"] == ["遍历分前中后序"]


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
    outcome, overview, key_points_json = summary_service.summarize_document(
        None, task_id="t3", filename="f.pdf", markdown="正文"
    )
    assert outcome.status == summary_service.SUMMARY_STATUS_FAILED
    assert "429" in outcome.error
    assert overview == "" and key_points_json == ""


def test_summarize_document_bad_json_retries_with_repair_hint(monkeypatch):
    replies = iter(["不是 JSON", _OK_REPLY])
    record = _stub_llm(monkeypatch, None)
    monkeypatch.setattr(
        summary_service, "chat_text",
        lambda messages, **kw: (record.update(messages=messages), next(replies))[1],
    )
    monkeypatch.setattr(settings, "SUMMARY_MAX_RETRIES", 1)
    monkeypatch.setattr(summary_service.time, "sleep", lambda s: None)
    outcome, _, _ = summary_service.summarize_document(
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
    outcome, overview, _ = summary_service.summarize_document(
        None, task_id="t5", filename="f.pdf", markdown="正文"
    )
    assert outcome.status == summary_service.SUMMARY_STATUS_BUILT
    assert overview == "本课程讲解数据结构基础。"


def test_summarize_document_skips_when_disabled(monkeypatch):
    monkeypatch.setattr(settings, "SUMMARY_ENABLED", False)
    outcome, _, _ = summary_service.summarize_document(
        None, task_id="t6", filename="f.pdf", markdown="正文"
    )
    assert outcome.status == summary_service.SUMMARY_STATUS_SKIPPED


def test_summarize_document_skips_without_llm(monkeypatch):
    def no_model(db, *a, **kw):
        raise RuntimeError("模型中心里没有可用的大语言模型")

    monkeypatch.setattr("app.services.rag_chat_service.resolve_chat_llm", no_model)
    outcome, overview, _ = summary_service.summarize_document(
        None, task_id="t7", filename="f.pdf", markdown="正文"
    )
    assert outcome.status == summary_service.SUMMARY_STATUS_SKIPPED
    assert "模型中心" in outcome.error
    assert overview == ""


def test_summarize_document_skips_empty_markdown():
    outcome, _, _ = summary_service.summarize_document(
        None, task_id="t8", filename="f.pdf", markdown="   "
    )
    assert outcome.status == summary_service.SUMMARY_STATUS_SKIPPED


# ── 概览生成必须关掉思考：按厂商/模型发各自的参数 ──────────────────────────
#
# 用户可能选任意一家任意模型，所以这里逐个厂商钉住「实际发出去的参数」。
# 关闭不了的模型（强制思考 / 没有该参数）退化为厂商表里的最低档或空参数，
# 不能因为「关不掉」就报错或整份概览失败。
@pytest.mark.parametrize(
    "vendor,model,expected",
    [
        # 阿里云 / 硅基流动：enable_thinking 开关
        ("qwen", "qwen3.8-max", {"enable_thinking": False}),
        ("siliconflow", "Qwen/Qwen3-8B", {"enable_thinking": False}),
        # 智谱：按模型分三档，glm-5.3 关不掉、glm-4.7 强制思考
        ("zhipu", "glm-5.2", {"thinking": {"type": "disabled"}}),
        ("zhipu", "glm-5", {"thinking": {"type": "disabled"}}),
        ("zhipu", "glm-5.3", {"thinking": {"type": "enabled"}, "reasoning_effort": "low"}),
        ("zhipu", "glm-4.7", {"thinking": {"type": "enabled"}}),
        # 火山 / DeepSeek：thinking.type
        ("doubao", "doubao-seed-1.6", {"thinking": {"type": "disabled"}}),
        ("deepseek", "deepseek-v3.2", {"thinking": {"type": "disabled"}}),
        # Kimi：k3 只认顶层 reasoning_effort，k2.7-code 什么都不发
        ("moonshot", "kimi-k3", {"reasoning_effort": "low"}),
        ("moonshot", "kimi-k2.7-code", {}),
        ("moonshot", "kimi-k2.6", {"thinking": {"type": "disabled"}}),
        # MiniMax / 百度：只有登记过的模型能调，其余返回空（沿用厂商默认）
        ("minimax", "minimax-m3.1", {"reasoning_effort": "low"}),
        ("minimax", "minimax-m2", {}),
        ("baidu", "ernie-5.1", {"thinking": {"type": "disabled"}}),
        ("baidu", "ernie-4.5-turbo", {"thinking": {"type": "disabled"}}),
        ("baidu", "ernie-4.0", {}),
        # 混元：hy3 带强度，其余只有开关
        ("hunyuan", "hy3", {"thinking": {"type": "disabled"}}),
        ("hunyuan", "hy4-preview", {"thinking": {"type": "disabled"}}),
    ],
)
def test_summarize_document_disables_thinking_per_vendor(monkeypatch, vendor, model, expected):
    record = _stub_llm(monkeypatch, _OK_REPLY, vendor=vendor, model=model)
    outcome, _, _ = summary_service.summarize_document(
        None, task_id="tv", filename="f.pdf", markdown="正文"
    )
    assert outcome.status == summary_service.SUMMARY_STATUS_BUILT
    assert record["extra_body"] == expected


def test_summarize_document_drops_thinking_params_when_rejected(monkeypatch):
    """参数被上游拒收（如 GLM 挂在阿里云兼容端点）时，摘掉参数重试仍能出概览。"""
    from app.core.workflow_engine.executors.llm import LlmConfig

    monkeypatch.setattr(
        "app.services.rag_chat_service.resolve_chat_llm",
        lambda db, *a, **kw: LlmConfig("qwen", "glm-5.3", "https://x", "k"),
    )
    seen: list = []

    def fake_chat(messages, *, api_base, api_key, model, extra_body=None):
        seen.append(extra_body)
        if len(seen) == 1:
            raise RuntimeError("总结模型返回 400：enable_thinking is not supported")
        return _OK_REPLY

    monkeypatch.setattr(summary_service, "chat_text", fake_chat)
    monkeypatch.setattr(settings, "SUMMARY_MAX_RETRIES", 1)
    monkeypatch.setattr(summary_service.time, "sleep", lambda s: None)

    outcome, overview, _ = summary_service.summarize_document(
        None, task_id="t9", filename="f.pdf", markdown="正文"
    )
    assert outcome.status == summary_service.SUMMARY_STATUS_BUILT
    assert overview == "本课程讲解数据结构基础。"
    # 第一次按厂商参数发，第二次不带参数
    assert seen == [{"enable_thinking": False}, None]


def test_summarize_document_keeps_params_on_parse_error(monkeypatch):
    """只是输出不是 JSON（解析失败）时不该把思考参数丢掉，下一轮仍带同样的参数。"""
    replies = iter(["不是 JSON", _OK_REPLY])
    record = _stub_llm(monkeypatch, None, vendor="deepseek", model="deepseek-v3.2")
    monkeypatch.setattr(
        summary_service, "chat_text",
        lambda messages, **kw: (record.update(extra_body=kw.get("extra_body")), next(replies))[1],
    )
    monkeypatch.setattr(settings, "SUMMARY_MAX_RETRIES", 1)
    monkeypatch.setattr(summary_service.time, "sleep", lambda s: None)
    outcome, _, _ = summary_service.summarize_document(
        None, task_id="t10", filename="f.pdf", markdown="正文"
    )
    assert outcome.status == summary_service.SUMMARY_STATUS_BUILT
    assert record["extra_body"] == {"thinking": {"type": "disabled"}}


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


def test_clean_diagram_extracts_svg_block():
    """新协议：```svg 围栏里的 SVG 本体，剥掉围栏与前后的废话。"""
    raw = (
        "好的，以下是知识图解：\n```svg\n"
        '<svg width="100%" viewBox="0 0 760 360">\n<rect class="dg-card" x="220" y="16"/>\n</svg>\n'
        "```\n以上是全部内容。"
    )
    body = artifact_service._clean_diagram(raw)
    assert body.startswith("<svg")
    assert body.endswith("</svg>")
    assert "以下是" not in body
    assert "以上是" not in body


def test_clean_diagram_svg_truncates_after_close_tag():
    """模型在 </svg> 之后继续唠叨：截到闭合标签为止。"""
    raw = (
        "```svg\n<svg>\n<rect/>\n</svg>\n"
        "这张图展示了三个层次的关系。"
    )
    body = artifact_service._clean_diagram(raw)
    assert body == "<svg>\n<rect/>\n</svg>"


def test_clean_diagram_svg_without_fence_still_works():
    """模型忘写围栏、直接吐 <svg：按标签截取兜底。"""
    raw = '一段废话\n<svg>\n<rect/>\n</svg>'
    body = artifact_service._clean_diagram(raw)
    assert body == "<svg>\n<rect/>\n</svg>"


def test_clean_mindmap_extracts_outline_and_normalises_tabs():
    """思维导图已改用 Markmap（Markdown 大纲），不再有 Mermaid 的 mindmap 指令头。"""
    body = artifact_service._clean_mindmap(
        "<mindmap>\n# 主题\n\t- 分支\n</mindmap>")
    assert body == "# 主题\n  - 分支"
    assert "mindmap" not in body  # 标签本身要被剥掉


def test_clean_mindmap_drops_text_outside_tags():
    body = artifact_service._clean_mindmap(
        "好的，这是思维导图：\n<mindmap>\n# 主题\n</mindmap>\n以上。")
    assert body == "# 主题"
    assert "好的" not in body and "以上" not in body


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
    def no_model(db, *a, **kw):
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
        ("mindmap", "<mindmap>\n# 主题\n- 分支\n</mindmap>", "# 主题"),
    ],
)
def test_generate_artifact_success(monkeypatch, kind, reply, expect_prefix):
    from app.core.workflow_engine.executors.llm import LlmConfig

    monkeypatch.setattr(
        "app.services.rag_chat_service.resolve_chat_llm",
        lambda db, *a, **kw: LlmConfig("zhipu", "glm-4", "https://x", "k"),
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
        lambda db, *a, **kw: LlmConfig("zhipu", "glm-4", "https://x", "k"),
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
    [("summary", "结构化知识总结"), ("diagram", "原生 SVG"), ("mindmap", "思维导图大纲")],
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
        "mindmap", "<mindmap>\n# 主题\n</mindmap>") == "# 主题"
    assert artifact_service.clean_output(
        "summary", "好的，以下是知识总结：\n\n知识总结：X").startswith("知识总结：X")
    # 未知类型原样返回（不炸）
    assert artifact_service.clean_output("unknown", "  raw  ") == "raw"


def test_resolve_llm_propagates_missing_model(monkeypatch):
    """模型中心没配时抛异常，由端点转成 error 事件——不能静默返回空产物。"""
    def no_model(db, *a, **kw):
        raise RuntimeError("模型中心里没有可用的大语言模型")

    monkeypatch.setattr("app.services.rag_chat_service.resolve_chat_llm", no_model)
    with pytest.raises(RuntimeError):
        artifact_service.resolve_llm(None)


# ═══════════════════════════ 流水线接入 ════════════════════════════════════


def test_pipeline_summarize_writes_summary_and_points(monkeypatch):
    from app.services import import_task_service

    monkeypatch.setattr(import_task_service, "update_progress", lambda *a, **kw: None)
    outcome = summary_service.SummaryOutcome(
        status=summary_service.SUMMARY_STATUS_BUILT,
        summary="新概览", model="glm-4")
    points_json = json.dumps(
        [{"topic": "新点", "core_concept": "C", "details": ["D"]}], ensure_ascii=False)
    monkeypatch.setattr(
        summary_service, "summarize_document",
        lambda db, **kw: (outcome, "新概览", points_json))
    # 任务替身要带上真实的两个字段：`_summarize_document` 会读 config（向导里的
    # overview_model_id / enable_overview）和 kb_id（拿知识库所属租户去解析模型）
    task = SimpleNamespace(task_id="tp1", filename="课程.pdf", config="{}", kb_id=None,
                           summary="旧概览", key_points_json='["旧点"]')
    payload = import_task_service._summarize_document(
        None, task, SimpleNamespace(markdown="# 正文\n内容"))
    assert task.summary == "新概览"
    # 知识点与概览同步落库（新格式对象数组）
    assert json.loads(task.key_points_json)[0]["topic"] == "新点"
    assert payload == {"status": "built", "model": "glm-4"}


def test_pipeline_summarize_without_points_writes_null(monkeypatch):
    """模型没给知识点：列里落 NULL，而不是字符串 "[]"。"""
    from app.services import import_task_service

    monkeypatch.setattr(import_task_service, "update_progress", lambda *a, **kw: None)
    outcome = summary_service.SummaryOutcome(
        status=summary_service.SUMMARY_STATUS_BUILT,
        summary="纯段落", model="glm-4")
    monkeypatch.setattr(
        summary_service, "summarize_document",
        lambda db, **kw: (outcome, "纯段落", ""))
    task = SimpleNamespace(task_id="tp1b", filename="课程.pdf", config="{}", kb_id=None,
                           summary=None, key_points_json=None)
    import_task_service._summarize_document(
        None, task, SimpleNamespace(markdown="正文"))
    assert task.key_points_json is None


def test_pipeline_summarize_failure_clears_stale_and_never_raises(monkeypatch):
    """生成失败：旧列清空、返回 failed 摘要，绝不抛异常（红线约束）。"""
    from app.services import import_task_service

    monkeypatch.setattr(import_task_service, "update_progress", lambda *a, **kw: None)
    outcome = SimpleNamespace(
        status=summary_service.SUMMARY_STATUS_FAILED,
        summary="", error="RuntimeError: 模型 429")
    monkeypatch.setattr(
        summary_service, "summarize_document", lambda db, **kw: (outcome, "", ""))
    task = SimpleNamespace(task_id="tp2", filename="课程.pdf", config="{}", kb_id=None,
                           summary="旧概览", key_points_json='["旧点"]')
    payload = import_task_service._summarize_document(
        None, task, SimpleNamespace(markdown="# 正文\n内容"))
    assert task.summary is None and task.key_points_json is None
    assert payload["status"] == "failed"

    def explode(db, **kw):
        raise RuntimeError("意外异常")

    monkeypatch.setattr(summary_service, "summarize_document", explode)
    payload = import_task_service._summarize_document(
        None, SimpleNamespace(task_id="tp3", filename="f.pdf", config="{}", kb_id=None,
                              summary=None, key_points_json=None),
        SimpleNamespace(markdown="正文"))
    assert payload["status"] == summary_service.SUMMARY_STATUS_FAILED

def test_summary_prompt_requires_markdown_headings():
    """知识总结的标题必须带 Markdown 标记。

    踩过的坑：prompt 原来只说「用『一、』『二、』分节」，模型就老老实实输出纯文字
    —— 渲染出来和正文一模一样，用户看不出层级。现在要求带 `#` / `##`。
    """
    prompt = artifact_service._SUMMARY_PROMPT
    assert "# 知识总结" in prompt, "缺少一级标题的写法要求"
    assert "## 一、" in prompt, "缺少二级标题的写法要求"
    assert "标题必须带" in prompt, "缺少硬要求那句"
    assert "> **提示：**" in prompt, "结尾提示要写成引用块"
    # 表格与列表的要求也要在（结构化清单靠它们）
    assert "表格" in prompt and "无序列表" in prompt

def test_diagram_prompt_requires_one_element_per_line():
    """知识图解（SVG 直出）必须一行一个元素 —— 这是「边生成边画」的前提。

    前端是流式渲染的：每收到一行就多画一点（半成品 XML 逐行回退解析）。
    如果模型把多个元素挤在一行、或者把整张图挤成一行，用户在生成过程中
    就只能看到空白，等全部出来才见到图。
    """
    prompt = artifact_service._DIAGRAM_PROMPT
    assert "一行只写一个元素" in prompt
    # 颜色只能引用设计令牌（写死颜色在暗色主题下会看不清）
    assert "var(--dg-" in prompt
    # 给了完整模板让模型照抄几何，模型自己发明坐标必然画歪
    assert "<svg" in prompt and 'marker-end="url(#dg-arrow)"' in prompt
    # 禁止危险元素：前端会消毒，提示词里也要提前拦
    assert "<script" in prompt

# ═══════════════════════ 思考深度 → 厂商参数（按官方文档） ═══════════════════


def test_thinking_body_aliyun_unchanged():
    """阿里云那套不受影响：enable_thinking / thinking_budget。"""
    assert thinking_params.thinking_body("off", vendor="qwen") == {"enable_thinking": False}
    assert thinking_params.thinking_body("fast", vendor="qwen") == {
        "enable_thinking": True, "thinking_budget": 4096}
    assert thinking_params.thinking_body("deep", vendor="qwen") == {
        "enable_thinking": True, "thinking_budget": 65536}


@pytest.mark.parametrize(
    "level,expected",
    [
        # glm-5.2 支持 disabled，也认全部 reasoning_effort 档位
        ("off", {"thinking": {"type": "disabled"}}),
        ("fast", {"thinking": {"type": "enabled"}, "reasoning_effort": "low"}),
        ("normal", {"thinking": {"type": "enabled"}, "reasoning_effort": "high"}),
        ("deep", {"thinking": {"type": "enabled"}, "reasoning_effort": "max"}),
    ],
)
def test_thinking_body_zhipu_glm52(level, expected):
    """依据智谱「深度思考」文档：GLM-5.2 可关、可调四档。"""
    assert thinking_params.thinking_body(level, vendor="zhipu", model="glm-5.2") == expected


def test_thinking_body_zhipu_glm53_cannot_disable():
    """GLM-5.3 不再支持 thinking.type=disabled —— 传了会报错。

    所以「关闭」这一档要降级成「开启 + 最低推理强度」，而不是发一个必然报错的
    disabled。这是文档里最容易踩的一条。
    """
    body = thinking_params.thinking_body("off", vendor="zhipu", model="glm-5.3")
    assert body == {"thinking": {"type": "enabled"}, "reasoning_effort": "low"}
    assert body["thinking"]["type"] != "disabled"


@pytest.mark.parametrize(
    "level,effort",
    [("fast", "low"), ("normal", "high"), ("deep", "max")],
)
def test_thinking_body_zhipu_glm53_only_three_gears(level, effort):
    """GLM-5.3 只认 max / high / low，其它值会报错 —— 我们只发这三个。"""
    body = thinking_params.thinking_body(level, vendor="zhipu", model="glm-5.3")
    assert body["reasoning_effort"] == effort
    assert body["reasoning_effort"] in {"max", "high", "low"}


def test_thinking_body_zhipu_glm47_forced_but_no_effort():
    """GLM-4.7 是强制思考（不能 disabled），但不在 reasoning_effort 的支持列表里。"""
    body = thinking_params.thinking_body("off", vendor="zhipu", model="glm-4.7")
    assert body == {"thinking": {"type": "enabled"}}
    assert "reasoning_effort" not in body


def test_thinking_body_zhipu_glm5_has_no_effort():
    """GLM-5 支持关思考，但不支持 reasoning_effort（仅 5.2 及以上）。"""
    assert thinking_params.thinking_body("off", vendor="zhipu", model="glm-5") == {
        "thinking": {"type": "disabled"}}
    assert thinking_params.thinking_body("deep", vendor="zhipu", model="glm-5") == {
        "thinking": {"type": "enabled"}}


def test_thinking_body_unknown_vendor_falls_back_to_aliyun_style():
    """真正不认识的厂商先按阿里云那套发（OpenAI 兼容端点会忽略不认识的键）。"""
    assert thinking_params.thinking_body("off", vendor="acme-unknown") == {
        "enable_thinking": False}


def test_thinking_body_unknown_level_uses_default():
    assert thinking_params.thinking_body("nonsense", vendor="qwen") == {
        "enable_thinking": False}

@pytest.mark.parametrize(
    "level,expected",
    [
        # 火山方舟只有 thinking.type 三档，没有更细的推理程度参数
        ("off", "disabled"),
        ("fast", "disabled"),
        ("normal", "auto"),
        ("deep", "enabled"),
    ],
)
def test_thinking_body_volces_three_gears(level, expected):
    """依据火山方舟「深度思考」文档：thinking.type = enabled / disabled / auto。"""
    body = thinking_params.thinking_body(level, vendor="doubao")
    assert body == {"thinking": {"type": expected}}
    # 火山没有 reasoning_effort / thinking_budget，不能多发参数
    assert set(body) == {"thinking"}


def test_thinking_body_volces_accepts_vendor_aliases():
    """厂商标识可能是 doubao / volces / volcengine，都要认。"""
    for alias in ("doubao", "volces", "volcengine"):
        assert thinking_params.thinking_body("deep", vendor=alias) == {
            "thinking": {"type": "enabled"}}

@pytest.mark.parametrize(
    "level,expected",
    [
        # 依据 DeepSeek「思考模式」文档（OpenAI 格式）：默认开启思考，effort 默认 high
        ("off", {"thinking": {"type": "disabled"}}),
        ("fast", {"thinking": {"type": "enabled"}, "reasoning_effort": "low"}),
        ("normal", {"thinking": {"type": "enabled"}, "reasoning_effort": "high"}),
        ("deep", {"thinking": {"type": "enabled"}, "reasoning_effort": "max"}),
    ],
)
def test_thinking_body_deepseek_four_gears(level, expected):
    assert thinking_params.thinking_body(level, vendor="deepseek") == expected


def test_thinking_body_deepseek_only_official_effort_values():
    """官方映射表只认 low / high / max —— 别发它不认的档位。"""
    allowed = {"low", "high", "max"}
    for level in ("fast", "normal", "deep"):
        assert thinking_params.thinking_body(
            level, vendor="deepseek")["reasoning_effort"] in allowed
    # 思考都关了，强度参数没有意义，不该带
    assert "reasoning_effort" not in thinking_params.thinking_body(
        "off", vendor="deepseek")

@pytest.mark.parametrize(
    "level,expected",
    [
        # kimi-k3：始终推理、不支持 thinking，只能用顶层 reasoning_effort 调强度
        ("off", {"reasoning_effort": "low"}),
        ("fast", {"reasoning_effort": "low"}),
        ("normal", {"reasoning_effort": "high"}),
        ("deep", {"reasoning_effort": "max"}),
    ],
)
def test_thinking_body_kimi_k3(level, expected):
    body = thinking_params.thinking_body(level, vendor="moonshot", model="kimi-k3")
    assert body == expected
    # k3 不支持 thinking 参数，发了可能报错
    assert "thinking" not in body


@pytest.mark.parametrize("level", ["off", "fast", "normal", "deep"])
def test_thinking_body_kimi_k27_code_sends_nothing(level):
    """kimi-k2.7-code 思考始终开启、也没有强度档位 —— 发任何参数都是多余的。"""
    assert thinking_params.thinking_body(
        level, vendor="moonshot", model="kimi-k2.7-code") == {}
    assert thinking_params.thinking_body(
        level, vendor="moonshot", model="kimi-k2.7-code-highspeed") == {}


@pytest.mark.parametrize(
    "level,expected",
    [
        # kimi-k2.6：只有开关，没有强度档位
        ("off", {"thinking": {"type": "disabled"}}),
        ("fast", {"thinking": {"type": "enabled"}}),
        ("normal", {"thinking": {"type": "enabled"}}),
        ("deep", {"thinking": {"type": "enabled"}}),
    ],
)
def test_thinking_body_kimi_k26(level, expected):
    body = thinking_params.thinking_body(level, vendor="moonshot", model="kimi-k2.6")
    assert body == expected
    assert "reasoning_effort" not in body

M31 = "MiniMax-M3.1-Flash-Preview"


@pytest.mark.parametrize(
    "level,effort",
    [("off", "low"), ("fast", "low"), ("normal", "medium"), ("deep", "max")],
)
def test_thinking_body_minimax_m31(level, effort):
    """只有 M3.1-Flash-Preview 能调 effort；关闭档降到最低（关不掉）。"""
    assert thinking_params.thinking_body(
        level, vendor="minimax", model=M31) == {"reasoning_effort": effort}


def test_thinking_body_minimax_never_disables_thinking():
    """传 disabled / none 会 400（requires adaptive thinking）—— 绝不能发。"""
    for level in ("off", "fast", "normal", "deep"):
        body = thinking_params.thinking_body(level, vendor="minimax", model=M31)
        assert body.get("reasoning_effort") != "none"
        assert "thinking" not in body


@pytest.mark.parametrize(
    "model",
    ["MiniMax-M3", "MiniMax-M2.7", "MiniMax-M2.7-highspeed"],
)
def test_thinking_body_minimax_other_models_send_nothing(model):
    """M3 / M2.7 系列没有 effort 能力，发参数只会添乱。"""
    for level in ("off", "fast", "normal", "deep"):
        assert thinking_params.thinking_body(
            level, vendor="minimax", model=model) == {}

@pytest.mark.parametrize(
    "level,expected",
    [
        # 百度千帆默认关闭思考，用 thinking.type + thinking_budget；
        # ernie-5.1 思维链上限 60000，deep 档封在上限（见 per-model limit 测试）
        ("off", {"thinking": {"type": "disabled"}}),
        ("fast", {"thinking": {"type": "enabled"}, "thinking_budget": 4096}),
        ("normal", {"thinking": {"type": "enabled"}, "thinking_budget": 16384}),
        ("deep", {"thinking": {"type": "enabled"}, "thinking_budget": 60000}),
    ],
)
def test_thinking_body_baidu_ernie5(level, expected):
    assert thinking_params.thinking_body(
        level, vendor="baidu", model="ernie-5.1") == expected


def test_thinking_body_baidu_does_not_stack_reasoning_effort():
    """只用一个机制 —— 同时发 thinking_budget 与 reasoning_effort 容易互相打架。"""
    for level in ("fast", "normal", "deep"):
        assert "reasoning_effort" not in thinking_params.thinking_body(
            level, vendor="baidu", model="ernie-5.1")


@pytest.mark.parametrize(
    "level,expected",
    [
        # ERNIE 4.5 Turbo 的思维链只有 12K，三档都要压在 12000 以内
        ("off", {"thinking": {"type": "disabled"}}),
        ("fast", {"thinking": {"type": "enabled"}, "thinking_budget": 4096}),
        ("normal", {"thinking": {"type": "enabled"}, "thinking_budget": 8192}),
        ("deep", {"thinking": {"type": "enabled"}, "thinking_budget": 12000}),
    ],
)
def test_thinking_body_baidu_ernie45_turbo(level, expected):
    assert thinking_params.thinking_body(
        level, vendor="baidu", model="ernie-4.5-turbo-128k") == expected


def test_thinking_body_baidu_budget_within_per_model_limit():
    """各模型的思维链上限不同 —— budget 不能超过它自己的上限。

    这是重构前遗留的坑：文档只说「最大值 = 各模型支持的思维链长度」，
    没给数字，我们一度对所有模型都发 65536，小模型会被拒。
    """
    limits = {"ernie-5.1": 60000, "ernie-5.0": 60000, "ernie-4.5-turbo-128k": 12000}
    for model, limit in limits.items():
        for level in ("fast", "normal", "deep"):
            budget = thinking_params.thinking_body(
                level, vendor="baidu", model=model).get("thinking_budget")
            assert budget is not None and budget <= limit, f"{model}/{level}={budget}"


@pytest.mark.parametrize("model", ["ernie-4.0", "ernie-3.5"])
def test_thinking_body_baidu_unsupported_models_send_nothing(model):
    """不在支持列表里的型号不发参数 —— 等于沿用厂商默认（关闭思考）。"""
    for level in ("off", "deep"):
        assert thinking_params.thinking_body(
            level, vendor="baidu", model=model) == {}

@pytest.mark.parametrize(
    "level,expected",
    [
        # 腾讯混元（TokenHub）：hy3 支持 low/high，没有 max
        ("off", {"thinking": {"type": "disabled"}}),
        ("fast", {"thinking": {"type": "enabled"}, "reasoning_effort": "low"}),
        ("normal", {"thinking": {"type": "enabled"}, "reasoning_effort": "high"}),
        ("deep", {"thinking": {"type": "enabled"}, "reasoning_effort": "high"}),
    ],
)
def test_thinking_body_hunyuan_hy3(level, expected):
    assert thinking_params.thinking_body(
        level, vendor="hunyuan", model="hy3") == expected


@pytest.mark.parametrize(
    "level,expected",
    [
        # hy4-preview 官方只支持 high / none —— 没有可调的中间档，只发开关
        ("off", {"thinking": {"type": "disabled"}}),
        ("fast", {"thinking": {"type": "enabled"}}),
        ("normal", {"thinking": {"type": "enabled"}}),
        ("deep", {"thinking": {"type": "enabled"}}),
    ],
)
def test_thinking_body_hunyuan_hy4_preview(level, expected):
    assert thinking_params.thinking_body(
        level, vendor="hunyuan", model="hy4-preview") == expected


def test_thinking_body_hunyuan_only_official_gears():
    """只发官方列出的档位 —— 发了模型不认的值会被拒。"""
    for level in ("fast", "normal", "deep"):
        assert thinking_params.thinking_body(
            level, vendor="hunyuan", model="hy3")["reasoning_effort"] in {"low", "high"}
    # hy4-preview 只认 high，不能发 low / max
    for level in ("fast", "normal", "deep"):
        body = thinking_params.thinking_body(
            level, vendor="hunyuan", model="hy4-preview")
        assert body.get("reasoning_effort") in (None, "high")

SF_MODEL = "deepseek-ai/DeepSeek-V4-Flash"


@pytest.mark.parametrize(
    "level,expected",
    [
        # 硅基流动：enable_thinking 开关 + thinking_budget（官方范围 128~32768）
        ("off", {"enable_thinking": False}),
        ("fast", {"enable_thinking": True, "thinking_budget": 4096}),
        ("normal", {"enable_thinking": True, "thinking_budget": 16384}),
        ("deep", {"enable_thinking": True, "thinking_budget": 32768}),
    ],
)
def test_thinking_body_siliconflow(level, expected):
    assert thinking_params.thinking_body(
        level, vendor="siliconflow", model=SF_MODEL) == expected


def test_thinking_body_siliconflow_budget_within_official_range():
    """官方范围是 128~32768 —— 最高档要封在上限，不能照抄别家的 65536。"""
    for level in ("fast", "normal", "deep"):
        budget = thinking_params.thinking_body(
            level, vendor="siliconflow", model=SF_MODEL)["thinking_budget"]
        assert 128 <= budget <= 32768
        assert budget != 65536
