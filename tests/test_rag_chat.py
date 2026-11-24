"""多模态 RAG 问答链路测试：Citation 组装、引用注入、SSE 事件协议、媒体端点鉴权。

API 测试沿用 workflow 集成测试的模式：SQLite 内存库 + 依赖覆写，
LLM 与检索全部打桩，不发真实网络请求。
"""
import threading
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.deps import get_current_active_user, get_db
from app.api.v1.endpoints import chat as chat_router
from app.core.config import settings
from app.db.base_class import Base
from app.models.user import User
from app.services import embedding_router, rag_chat_service
from app.services.embedding_client import EmbeddingConfig


# ════════════════════════════════ 服务层 ═══════════════════════════════════


@pytest.mark.parametrize(
    "seconds,expected",
    [
        (125.5, "02:05"),
        (0, "00:00"),
        (60, "01:00"),
        (3725, "1:02:05"),
        (None, None),
        ("bad", None),
    ],
)
def test_format_timecode(seconds, expected):
    assert rag_chat_service.format_timecode(seconds) == expected


@pytest.mark.parametrize(
    "media_type,filename,expected",
    [
        ("video", "实验讲解.mp4", "video"),
        ("audio", "讲座.mp3", "audio"),
        ("document", "大纲.pdf", "pdf"),
        ("document", "大纲.docx", "text"),
        ("image", "截图.png", "text"),
        (None, "任意.md", "text"),
    ],
)
def test_doc_type_of(media_type, filename, expected):
    assert rag_chat_service.doc_type_of(media_type, filename) == expected


def _video_hit(**overrides):
    hit = {
        "id": 101,
        "kb_id": 1,
        "task_id": "taskv1",
        "filename": "实验讲解.mp4",
        "media_type": "video",
        "content_kind": "transcript",
        "chunk_index": 3,
        "start_time": 125.5,
        "end_time": 160.0,
        "speakers": "张老师",
        "section": "",
        "text": "这一段演示二叉树的层序遍历。",
        "score": 0.87,
    }
    hit.update(overrides)
    return hit


def test_hit_to_source_video_has_media_fields():
    source = rag_chat_service.hit_to_source(_video_hit())
    assert source.doc_type == "video"
    assert source.start_time == pytest.approx(125.5)
    assert source.end_time == pytest.approx(160.0)
    assert source.formatted_time == "02:05 - 02:40"
    assert source.media_url == "/api/v1/chat/media/taskv1"
    assert source.doc_id == "taskv1"
    assert source.speakers == "张老师"
    payload = source.to_dict()
    assert payload["chunk_id"] == "101"
    assert payload["snippet"]


def test_hit_to_source_document_has_no_time_fields():
    source = rag_chat_service.hit_to_source(
        _video_hit(
            task_id="taskd1",
            filename="培养方案.pdf",
            media_type="document",
            content_kind="text",
            start_time=0,
            end_time=0,
            speakers="",
            section="第二章/课程体系",
            score=0.66,
        )
    )
    assert source.doc_type == "pdf"
    # 文档的时间字段必须是 None，不能发 0（0 会被前端当成可跳转时间点）
    assert source.start_time is None and source.end_time is None
    assert source.media_url is None
    assert source.page_number is None  # 现有分块无页码：显式降级
    assert source.paragraph_index == 3
    assert source.section == "第二章/课程体系"


def test_hit_to_source_media_without_timestamp_degrades():
    """存量/异常数据缺时间戳：media_url 仍在、时间字段为 None，前端从 00:00 播。"""
    source = rag_chat_service.hit_to_source(
        _video_hit(start_time=None, end_time=None)
    )
    assert source.doc_type == "video"
    assert source.media_url == "/api/v1/chat/media/taskv1"
    assert source.start_time is None and source.formatted_time is None


def test_hit_to_source_truncates_long_snippet(monkeypatch):
    monkeypatch.setattr(settings, "RAG_CHAT_SNIPPET_CHARS", 100)
    source = rag_chat_service.hit_to_source(_video_hit(text="长" * 500))
    assert len(source.snippet) <= 101
    assert source.snippet.endswith("…")


def _table_hit(rows: int = 8):
    header = "| **序号** | **课程名称** | **A1** | **A2** |"
    separator = "| --- | --- | --- | --- |"
    body = "\n".join(
        f"| {index} | 课程{index} | H | M |" for index in range(rows)
    )
    text = f"表：课程矩阵\n\n{header}\n{separator}\n{body}"
    return _video_hit(
        task_id="task-table",
        filename="培养方案.docx",
        media_type="document",
        content_kind="text",
        text=text,
        parent_text=text,
        section="课程设置",
        start_time=0,
        end_time=0,
        speakers="",
    )


def test_hit_to_source_table_preview_keeps_header_and_rows(monkeypatch):
    monkeypatch.setattr(settings, "RAG_CHAT_TABLE_PREVIEW_ROWS", 3)
    source = rag_chat_service.hit_to_source(_table_hit(rows=8))

    assert source.table_rows == 8
    assert source.snippet_truncated is True
    assert source.total_chars > len(source.snippet)
    # 不再只剩表头：预览里能看到数据行，并明确标注截断
    assert "课程0" in source.snippet
    assert "课程2" in source.snippet
    assert "课程3" not in source.snippet
    assert "表格共 8 行，已展示前 3 行" in source.snippet
    payload = source.to_dict()
    assert payload["table_rows"] == 8
    assert payload["snippet_truncated"] is True
    assert payload["chunk_index"] == 3


def test_build_context_block_table_truncates_at_row_boundary():
    source = rag_chat_service.hit_to_source(_table_hit(rows=30))
    block = rag_chat_service.build_context_block(
        [source], per_source_chars=260
    )

    assert "表格共 30 行" in block
    assert "课程29" not in block
    # 预览里的数据行必须是完整行，不能截在行中间
    table_lines = [
        line for line in block.splitlines() if line.strip().startswith("|")
    ]
    assert len(table_lines) >= 2
    assert all(line.rstrip().endswith("|") for line in table_lines)


# ════════════════════════ 句级定位：字面 + 语义 ════════════════════════


@pytest.fixture
def sentence_align_settings(monkeypatch):
    monkeypatch.setattr(settings, "RAG_SENTENCE_ALIGN_SEMANTIC_ENABLED", True)
    monkeypatch.setattr(settings, "RAG_SENTENCE_ALIGN_LEXICAL_FAST_SCORE", 0.55)
    monkeypatch.setattr(settings, "RAG_SENTENCE_ALIGN_SEMANTIC_MIN_SCORE", 0.5)
    monkeypatch.setattr(settings, "RAG_SENTENCE_ALIGN_SEMANTIC_MARGIN", 0.1)


@pytest.fixture
def clear_sentence_vector_cache():
    with rag_chat_service._SENTENCE_VECTOR_CACHE_LOCK:
        rag_chat_service._SENTENCE_VECTOR_CACHE.clear()
    yield
    with rag_chat_service._SENTENCE_VECTOR_CACHE_LOCK:
        rag_chat_service._SENTENCE_VECTOR_CACHE.clear()


def _embedding_config(name: str) -> EmbeddingConfig:
    return EmbeddingConfig(
        api_base="http://embedding.invalid/v1",
        api_key="",
        model=name,
        dimension=2,
    )


def _transcript_hit(**overrides):
    hit = {
        "task_id": "task-align",
        "media_type": "audio",
        "content_kind": "transcript",
        "start_time": 0.0,
        "end_time": 30.0,
        "start_ms": 0,
    }
    hit.update(overrides)
    return hit


def _fake_embedding(mapping: dict[str, list[float]]):
    calls: list[list[str]] = []

    def fake(texts, config=None):
        calls.append(list(texts))
        return [mapping[text] for text in texts]

    return fake, calls


def test_align_transcript_lexical_fast_path_skips_semantic(
    monkeypatch, sentence_align_settings
):
    monkeypatch.setattr(
        rag_chat_service,
        "_load_transcript_lines",
        lambda task_id: ((10.0, "早起其实值得"),),
    )

    def must_not_embed(*args, **kwargs):
        raise AssertionError("字面快路径不应调用向量模型")

    monkeypatch.setattr(embedding_router, "embed_texts", must_not_embed)
    hit = _transcript_hit()

    rag_chat_service._align_hits_to_transcript(
        [hit], "早起其实值得", embedding_config=_embedding_config("fast-path")
    )

    assert hit["start_time"] == 10.0
    assert hit["end_time"] == 30.0
    assert hit["start_ms"] == 10000


def test_align_transcript_uses_semantic_when_lexical_is_dead(
    monkeypatch, sentence_align_settings, clear_sentence_vector_cache
):
    lines = (
        (3.0, "你看起一夜没睡啊"),
        (14.0, "所以你为了研究早起反而没睡好"),
        (19.0, "研究也是一种生产力"),
    )
    monkeypatch.setattr(
        rag_chat_service, "_load_transcript_lines", lambda task_id: lines
    )
    fake, _ = _fake_embedding(
        {
            "怎么才能睡得好": [1.0, 0.0],
            "你看起一夜没睡啊": [0.0, 1.0],
            "所以你为了研究早起反而没睡好": [0.85, 0.5],
            "研究也是一种生产力": [0.0, 1.0],
        }
    )
    monkeypatch.setattr(embedding_router, "embed_texts", fake)
    hit = _transcript_hit()

    rag_chat_service._align_hits_to_transcript(
        [hit], "怎么才能睡得好", embedding_config=_embedding_config("semantic")
    )

    assert hit["start_time"] == 14.0
    assert hit["end_time"] == 19.0
    assert hit["start_ms"] == 14000


def test_align_transcript_uses_lexical_to_break_close_semantic_scores(
    monkeypatch, sentence_align_settings, clear_sentence_vector_cache
):
    lines = (
        (27.0, "今天的问题是早起真那"),
        (30.0, "值得吗说"),
        (33.0, "有早睡才值得不"),
    )
    monkeypatch.setattr(
        rag_chat_service, "_load_transcript_lines", lambda task_id: lines
    )
    fake, _ = _fake_embedding(
        {
            "早起真的值得吗": [1.0, 0.0],
            "今天的问题是早起真那": [0.725, 0.689],
            "值得吗说": [0.4, 0.9],
            "有早睡才值得不": [0.81, 0.586],
        }
    )
    monkeypatch.setattr(embedding_router, "embed_texts", fake)
    hit = _transcript_hit(end_time=40.0)

    rag_chat_service._align_hits_to_transcript(
        [hit], "早起真的值得吗", embedding_config=_embedding_config("tie-break")
    )

    # 语义前两名只差 0.08，字面分 27s 明显更高，不能被“早睡才值得”抢走
    assert hit["start_time"] == 27.0
    assert hit["end_time"] == 30.0


def test_align_transcript_prefers_earlier_context_when_lexical_ties(
    monkeypatch, sentence_align_settings, clear_sentence_vector_cache
):
    lines = (
        (27.0, "今天的问题是早起真那"),
        (30.0, "值得吗说"),
        (33.0, "有早睡才值得不"),
    )
    monkeypatch.setattr(
        rag_chat_service, "_load_transcript_lines", lambda task_id: lines
    )
    fake, _ = _fake_embedding(
        {
            "早起值得吗": [1.0, 0.0],
            "今天的问题是早起真那": [0.725, 0.689],
            "值得吗说": [0.4, 0.9],
            "有早睡才值得不": [0.81, 0.586],
        }
    )
    monkeypatch.setattr(embedding_router, "embed_texts", fake)
    hit = _transcript_hit(end_time=40.0)

    rag_chat_service._align_hits_to_transcript(
        [hit], "早起值得吗", embedding_config=_embedding_config("context")
    )

    # ASR 把“早起 / 值得吗”拆成 27s 和 30s 两句；字面都只命中一个词时，
    # 应回到更早的 27s 听完整问题，而不是跳到 33s 的“早睡才值得”
    assert hit["start_time"] == 27.0
    assert hit["end_time"] == 30.0


def test_align_transcript_falls_back_to_chunk_when_semantic_is_weak(
    monkeypatch, sentence_align_settings, clear_sentence_vector_cache
):
    lines = ((5.0, "今天天气不错"), (12.0, "研究也是一种生产力"))
    monkeypatch.setattr(
        rag_chat_service, "_load_transcript_lines", lambda task_id: lines
    )
    fake, _ = _fake_embedding(
        {
            "怎么才能睡得好": [1.0, 0.0],
            "今天天气不错": [0.0, 1.0],
            "研究也是一种生产力": [0.0, 1.0],
        }
    )
    monkeypatch.setattr(embedding_router, "embed_texts", fake)
    hit = _transcript_hit()

    rag_chat_service._align_hits_to_transcript(
        [hit], "怎么才能睡得好", embedding_config=_embedding_config("weak")
    )

    assert hit["start_time"] == 0.0
    assert hit["end_time"] == 30.0
    assert hit["start_ms"] == 0


def test_align_transcript_falls_back_to_lexical_when_embedding_fails(
    monkeypatch, sentence_align_settings, clear_sentence_vector_cache
):
    lines = ((12.0, "早起其实值得"),)
    monkeypatch.setattr(
        rag_chat_service, "_load_transcript_lines", lambda task_id: lines
    )

    def boom(*args, **kwargs):
        raise RuntimeError("embedding down")

    monkeypatch.setattr(embedding_router, "embed_texts", boom)
    hit = _transcript_hit()

    rag_chat_service._align_hits_to_transcript(
        [hit], "早起值得吗", embedding_config=_embedding_config("unavailable")
    )

    # 向量服务故障不能影响检索：退回原来的字面规则（0.5 >= 0.2）
    assert hit["start_time"] == 12.0
    assert hit["end_time"] == 30.0


def test_align_transcript_semantic_switch_off_keeps_lexical_path(
    monkeypatch, sentence_align_settings
):
    monkeypatch.setattr(settings, "RAG_SENTENCE_ALIGN_SEMANTIC_ENABLED", False)
    monkeypatch.setattr(
        rag_chat_service,
        "_load_transcript_lines",
        lambda task_id: ((12.0, "早起其实值得"),),
    )

    def must_not_embed(*args, **kwargs):
        raise AssertionError("关闭语义精排后不应调用向量模型")

    monkeypatch.setattr(embedding_router, "embed_texts", must_not_embed)
    hit = _transcript_hit()

    rag_chat_service._align_hits_to_transcript(
        [hit], "早起值得吗", embedding_config=_embedding_config("disabled")
    )

    assert hit["start_time"] == 12.0
    assert hit["end_time"] == 30.0


def test_align_visual_hit_remains_untouched(monkeypatch):
    def must_not_load(task_id):
        raise AssertionError("画面块不应读取转写，也不应参与句级定位")

    monkeypatch.setattr(rag_chat_service, "_load_transcript_lines", must_not_load)
    hit = _transcript_hit(
        media_type="video",
        content_kind="visual",
        start_time=30.0,
        end_time=60.0,
        start_ms=30000,
    )

    rag_chat_service._align_hits_to_transcript(
        [hit], "画面上有什么", embedding_config=_embedding_config("visual")
    )

    assert hit["start_time"] == 30.0
    assert hit["end_time"] == 60.0
    assert hit["start_ms"] == 30000


def test_sentence_vector_cache_reuses_vectors(
    monkeypatch, clear_sentence_vector_cache
):
    calls: list[list[str]] = []

    def fake(texts, config=None):
        calls.append(list(texts))
        return [[1.0, 0.0] for _ in texts]

    monkeypatch.setattr(embedding_router, "embed_texts", fake)
    config = _embedding_config("cache")

    first = rag_chat_service._embed_texts_with_cache(["同一句话"], config)
    second = rag_chat_service._embed_texts_with_cache(["同一句话"], config)

    assert first["同一句话"] == second["同一句话"]
    assert calls == [["同一句话"]]


def test_retrieve_hits_passes_embedding_config_to_sentence_alignment(monkeypatch):
    from app.haystack import pipelines

    hit = _transcript_hit(score=0.9)
    monkeypatch.setattr(pipelines, "search", lambda *args, **kwargs: [hit])
    monkeypatch.setattr(settings, "RAG_MIN_SCORE", 0.0)
    seen = {}

    def fake_align(hits, query, *, embedding_config=None):
        seen["hits"] = hits
        seen["embedding_config"] = embedding_config
        return hits

    monkeypatch.setattr(
        rag_chat_service, "_align_hits_to_transcript", fake_align
    )
    config = _embedding_config("wiring")

    rag_chat_service.retrieve_hits("问题", embedding_config=config)

    assert seen["hits"] == [hit]
    assert seen["embedding_config"] is config


def test_build_context_block_numbers_and_time_labels():
    sources = [
        rag_chat_service.hit_to_source(_video_hit()),
        rag_chat_service.hit_to_source(
            _video_hit(task_id="t2", filename="方案.pdf", media_type="document",
                       content_kind="text", start_time=0, end_time=0,
                       speakers="", section="课程体系")
        ),
    ]
    block = rag_chat_service.build_context_block(sources)
    assert "[1] 来源：实验讲解.mp4（视频片段 02:05 - 02:40）（说话人：张老师）" in block
    assert "[2] 来源：方案.pdf（章节「课程体系」）" in block


def _history_turn(index: int, *, status: str = "completed", cited=None):
    from app.services.rag_conversation_service import HistoryTurn

    return HistoryTurn(
        user_message_id=index * 2,
        assistant_message_id=index * 2 + 1,
        user_content=f"问题{index}",
        assistant_content=f"回答{index}[1]",
        status=status,
        cited_indices=cited if cited is not None else [1],
    )


def test_build_llm_messages_truncates_history():
    history = [_history_turn(i) for i in range(20)]
    sources = [rag_chat_service.hit_to_source(_video_hit())]
    messages = rag_chat_service.build_llm_messages("新问题", sources, history)
    assert messages[0]["role"] == "system"
    # 默认 6 轮 = 12 条历史 + system + 本轮问题
    assert len(messages) == 1 + 12 + 1
    assert messages[-1]["role"] == "user"
    assert "新问题" in messages[-1]["content"]
    assert "[1] 来源：实验讲解.mp4" in messages[-1]["content"]


def test_build_llm_messages_strips_history_citations_and_marks_stopped():
    history = [
        _history_turn(1, cited=[1]),
        _history_turn(2, status="stopped", cited=[1]),
    ]
    sources = [rag_chat_service.hit_to_source(_video_hit())]
    messages = rag_chat_service.build_llm_messages("新问题", sources, history)
    assistant_texts = [m["content"] for m in messages if m["role"] == "assistant"]
    assert assistant_texts[0] == "回答1"
    assert assistant_texts[1].startswith("[上轮回答未完成")
    assert "[1]" not in assistant_texts[1]


def test_history_failed_turns_are_skipped(monkeypatch):
    history = [_history_turn(1, status="failed")]
    sources = [rag_chat_service.hit_to_source(_video_hit())]
    messages = rag_chat_service.build_llm_messages("新问题", sources, history)
    assert len(messages) == 2  # system + 本轮问题
    assert messages[-1]["role"] == "user"


def test_deepseek_thinking_off_helpers():
    from app.core.workflow_engine.executors.llm import LlmConfig

    deepseek = LlmConfig("deepseek", "deepseek-flash", "https://api.deepseek.com/v1", "k")
    qwen = LlmConfig("qwen", "qwen3.8-max", "https://x", "k")
    zhipu = LlmConfig("zhipu", "glm-4", "https://x", "k")

    # RAG 作答只关 DeepSeek；Qwen 作答维持原状
    assert rag_chat_service.deepseek_thinking_off_body(deepseek) == {
        "thinking": {"type": "disabled"}
    }
    assert rag_chat_service.deepseek_thinking_off_body(qwen) is None
    assert rag_chat_service.deepseek_thinking_off_body(zhipu) is None

    # 追问改写：DeepSeek / Qwen 都关闭思考
    assert rag_chat_service._rewrite_extra_body(deepseek) == {
        "thinking": {"type": "disabled"}
    }
    assert rag_chat_service._rewrite_extra_body(qwen) == {"enable_thinking": False}
    assert rag_chat_service._rewrite_extra_body(zhipu) is None


def test_rewrite_query_sends_deepseek_thinking_off(monkeypatch):
    import asyncio
    from app.core.workflow_engine.executors import llm as wf_llm
    from app.core.workflow_engine.executors.llm import LlmConfig

    captured = {}

    async def fake_chat_completion(cfg, messages, **kwargs):
        captured["extra_body"] = kwargs.get("extra_body")
        return "图书馆寒暑假开放时间", wf_llm.TokenUsage(), "stop"

    monkeypatch.setattr(wf_llm, "chat_completion", fake_chat_completion)
    result = asyncio.run(
        rag_chat_service.rewrite_query(
            LlmConfig("deepseek", "deepseek-flash", "https://api.deepseek.com/v1", "k"),
            [_history_turn(1)],
            "那寒暑假呢？",
        )
    )
    assert result == "图书馆寒暑假开放时间"
    assert captured["extra_body"] == {"thinking": {"type": "disabled"}}


def test_fallback_retrieval_query_uses_last_user_message():
    history = [_history_turn(1)]
    assert (
        rag_chat_service.fallback_retrieval_query(history, "那寒暑假呢？")
        == "问题1 那寒暑假呢？"
    )
    assert rag_chat_service.fallback_retrieval_query([], "独立问题") == "独立问题"


def test_should_rewrite_query_modes(monkeypatch):
    history = [_history_turn(1)]
    monkeypatch.setattr(settings, "RAG_QUERY_REWRITE_MODE", "off")
    assert rag_chat_service.should_rewrite_query("那它呢", history) is False
    monkeypatch.setattr(settings, "RAG_QUERY_REWRITE_MODE", "always")
    assert rag_chat_service.should_rewrite_query("图书馆开放时间", history) is True
    monkeypatch.setattr(settings, "RAG_QUERY_REWRITE_MODE", "heuristic")
    assert rag_chat_service.should_rewrite_query("那它几点关门", history) is True
    assert (
        rag_chat_service.should_rewrite_query(
            "Please explain the architecture of the retrieval pipeline", history
        )
        is False
    )


def test_extract_citation_ids():
    assert rag_chat_service.extract_citation_ids("甲[1] 乙[2] 甲[1] 丙[9]", 3) == [1, 2]
    assert rag_chat_service.extract_citation_ids("没有引用", 3) == []
    assert rag_chat_service.extract_citation_ids("[0] [3]", 3) == [3]


# ═══════════════════════════ API 集成（SSE / 媒体端点） ═══════════════════


class _AuthState:
    user: User | None = None


def _make_app():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    SessionFactory = sessionmaker(
        bind=engine, autocommit=False, autoflush=False, expire_on_commit=False
    )
    import app.models.base as _models_base  # noqa: F401 - 注册全部表

    Base.metadata.create_all(bind=engine)
    with SessionFactory() as db:
        db.add(User(id=1, username="alice", hashed_password="x", is_active=True))
        db.commit()

    def override_get_db():
        db = SessionFactory()
        try:
            yield db
        finally:
            db.close()

    def override_user():
        assert _AuthState.user is not None, "测试未设置登录用户"
        return _AuthState.user

    app = FastAPI()
    app.include_router(chat_router.router)
    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_active_user] = override_user
    return app, SessionFactory


@pytest.fixture
def api_env():
    app, session_factory = _make_app()
    _AuthState.user = SimpleNamespace(id=1, username="alice", is_active=True)
    return SimpleNamespace(
        client=TestClient(app), session_factory=session_factory, lock=threading.Lock()
    )


# ── 媒体端点 ────────────────────────────────────────────────────────────────


def _media_token(client) -> str:
    resp = client.post("/chat/media-token")
    assert resp.status_code == 200
    return resp.json()["token"]


def test_media_token_requires_login():
    app, _ = _make_app()
    _AuthState.user = None
    client = TestClient(app)
    # 依赖覆写在用户为空时直接断言失败 → 500；真实场景是 401。这里只验证
    # 未登录不能拿到 token（覆写实现以 assert 代替 401）
    with pytest.raises(AssertionError):
        client.post("/chat/media-token")


def test_media_endpoint_rejects_invalid_tokens(api_env):
    # 无 token / 坏 token / 登录 JWT（无 media scope）都 401
    assert api_env.client.get("/chat/media/whatever").status_code == 401
    assert api_env.client.get(
        "/chat/media/whatever", params={"token": "garbage"}
    ).status_code == 401
    from app.core.security import create_access_token

    login_jwt = create_access_token(subject="1")  # 无 scope=media
    assert api_env.client.get(
        "/chat/media/whatever", params={"token": login_jwt}
    ).status_code == 401


def test_media_endpoint_serves_inline_with_range(api_env, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "UPLOAD_DIR", str(tmp_path))
    media_file = tmp_path / "20260101_taskm1_讲座.mp3"
    media_file.write_bytes(b"\x49\x44\x33" + b"\x00" * 100)

    from app.models.import_task import KnowledgeImportTask

    with api_env.session_factory() as db:
        db.add(
            KnowledgeImportTask(
                task_id="taskm1", batch_id="b1", kb_id=1, filename="讲座.mp3",
                file_size=103, source_path=str(media_file), output_dir=str(tmp_path),
                config="{}", image_paths_json="[]",
            )
        )
        db.commit()

    token = _media_token(api_env.client)
    resp = api_env.client.get("/chat/media/taskm1", params={"token": token})
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "audio/mpeg"
    assert "attachment" not in resp.headers.get("content-disposition", "")

    # Range 请求（播放器 seek 依赖）
    range_resp = api_env.client.get(
        "/chat/media/taskm1",
        params={"token": token},
        headers={"Range": "bytes=0-9"},
    )
    assert range_resp.status_code == 206
    assert len(range_resp.content) == 10

    # 不存在的任务 / 路径越界
    assert api_env.client.get(
        "/chat/media/none", params={"token": token}
    ).status_code == 404
