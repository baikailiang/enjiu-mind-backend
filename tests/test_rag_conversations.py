"""RAG 服务端会话 API 测试：建会话、落库、刷新、幂等、重新生成、归属隔离。"""
import json
import threading
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.deps import get_current_active_user, get_db
from app.api.v1.endpoints import chat as chat_router
from app.core.config import settings
from app.core.workflow_engine.executors.llm import LlmConfig
from app.db.base_class import Base
from app.models.rag_chat import RagConversation, RagMessage
from app.models.user import User
from app.services import rag_chat_service


class _AuthState:
    user = None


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
        db.add(User(id=2, username="bob", hashed_password="x", is_active=True))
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
def api_env(monkeypatch):
    app, session_factory = _make_app()
    _AuthState.user = SimpleNamespace(id=1, username="alice", is_active=True)
    # 流内落库走独立 Session；测试必须把它切到同一个 SQLite
    monkeypatch.setattr(chat_router, "SessionLocal", session_factory)
    monkeypatch.setattr(settings, "RAG_QUERY_REWRITE_MODE", "off")
    return SimpleNamespace(
        client=TestClient(app),
        session_factory=session_factory,
        lock=threading.Lock(),
    )


def _parse_sse(raw: str) -> list[tuple[str, dict]]:
    events: list[tuple[str, dict]] = []
    for block in raw.split("\n\n"):
        event, data_lines = "", []
        for line in block.split("\n"):
            if line.startswith("event:"):
                event = line[6:].strip()
            elif line.startswith("data:"):
                data_lines.append(line[5:].strip())
        if event and data_lines:
            events.append((event, json.loads("\n".join(data_lines))))
    return events


def _video_hit():
    return {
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


def _stub_models(monkeypatch):
    monkeypatch.setattr(
        rag_chat_service,
        "resolve_chat_llm",
        lambda db, *a, **kw: LlmConfig("zhipu", "glm-4", "https://x", "k"),
    )


def _stub_retrieval(monkeypatch, hits=None, captured=None):
    def fake(query, **kwargs):
        if captured is not None:
            captured.append(query)
        return hits if hits is not None else [_video_hit()]

    monkeypatch.setattr(rag_chat_service, "retrieve_hits", fake)


def _stub_llm(monkeypatch, pieces=("实训", "共 12 个", "[1]。")):
    from app.core.workflow_engine.executors import llm as wf_llm

    async def fake_chat_completion(cfg, messages, **kwargs):
        for piece in pieces:
            kwargs["emit_delta"](piece)
        return "".join(pieces), wf_llm.TokenUsage(prompt_tokens=10, completion_tokens=5), "stop"

    monkeypatch.setattr(wf_llm, "chat_completion", fake_chat_completion)


def _first_turn(api_env, monkeypatch, *, query="实训有几个", client_id="conv-00000001"):
    _stub_models(monkeypatch)
    _stub_retrieval(monkeypatch)
    _stub_llm(monkeypatch)
    resp = api_env.client.post(
        "/chat/conversations/stream",
        json={
            "client_conversation_id": client_id,
            "query": query,
            "client_message_id": "msg-00000001",
        },
    )
    assert resp.status_code == 200, resp.text
    events = _parse_sse(resp.text)
    meta = next(data for event, data in events if event == "meta")
    return resp, events, meta


def test_first_message_creates_conversation_and_persists_completed(api_env, monkeypatch):
    resp, events, meta = _first_turn(api_env, monkeypatch)
    assert [event for event, _ in events] == [
        "meta", "sources", "message", "message", "message", "done",
    ]
    assert meta["conversation_id"] > 0
    assert meta["user_message_id"] > 0
    assert meta["assistant_message_id"] > 0
    assert events[-1][1]["status"] == "completed"

    with api_env.session_factory() as db:
        conversation = db.get(RagConversation, meta["conversation_id"])
        rows = db.scalars(
            select(RagMessage)
            .where(RagMessage.conversation_id == meta["conversation_id"])
            .order_by(RagMessage.id)
        ).all()
        assert conversation is not None
        assert conversation.owner_id == 1
        assert conversation.title == "实训有几个"
        assert conversation.turn_count == 1
        assert [row.role for row in rows] == ["user", "assistant"]
        assert rows[0].content == "实训有几个"
        assert rows[1].content == "实训共 12 个[1]。"
        assert rows[1].status == "completed"
        assert json.loads(rows[1].sources_json)[0]["doc_name"] == "实验讲解.mp4"
        assert rows[1].cited_indices_json == "[1]"


def test_rag_answer_disables_deepseek_thinking(api_env, monkeypatch):
    monkeypatch.setattr(
        rag_chat_service,
        "resolve_chat_llm",
        lambda db, *a, **kw: LlmConfig(
            "deepseek", "deepseek-flash", "https://api.deepseek.com/v1", "k"
        ),
    )
    _stub_retrieval(monkeypatch)
    from app.core.workflow_engine.executors import llm as wf_llm

    captured = {}

    async def fake_chat_completion(cfg, messages, **kwargs):
        captured["extra_body"] = kwargs.get("extra_body")
        kwargs["emit_delta"]("答")
        return "答", wf_llm.TokenUsage(prompt_tokens=1, completion_tokens=1), "stop"

    monkeypatch.setattr(wf_llm, "chat_completion", fake_chat_completion)
    resp = api_env.client.post(
        "/chat/conversations/stream",
        json={
            "client_conversation_id": "conv-ds-0001",
            "query": "实训有几个",
            "client_message_id": "msg-ds-0001",
        },
    )
    assert resp.status_code == 200, resp.text
    assert captured["extra_body"] == {"thinking": {"type": "disabled"}}


def test_messages_can_be_loaded_after_reload(api_env, monkeypatch):
    _, _, meta = _first_turn(api_env, monkeypatch)
    resp = api_env.client.get(f"/chat/conversations/{meta['conversation_id']}/messages")
    assert resp.status_code == 200
    payload = resp.json()
    assert len(payload["items"]) == 2
    assert payload["items"][1]["sources"][0]["media_url"].endswith("/taskv1")
    assert payload["has_more"] is False


def test_empty_retrieval_persists_empty_status(api_env, monkeypatch):
    _stub_models(monkeypatch)
    _stub_retrieval(monkeypatch, hits=[])
    from app.core.workflow_engine.executors import llm as wf_llm

    async def fail_if_called(cfg, messages, **kwargs):
        raise AssertionError("无命中时不应调用 LLM")

    monkeypatch.setattr(wf_llm, "chat_completion", fail_if_called)
    resp = api_env.client.post(
        "/chat/conversations/stream",
        json={
            "client_conversation_id": "conv-empty-01",
            "query": "无关问题",
            "client_message_id": "msg-empty-01",
        },
    )
    events = _parse_sse(resp.text)
    assert events[-1][1]["status"] == "empty"
    meta = next(data for event, data in events if event == "meta")
    with api_env.session_factory() as db:
        assistant = db.scalar(
            select(RagMessage).where(
                RagMessage.conversation_id == meta["conversation_id"],
                RagMessage.role == "assistant",
            )
        )
        assert assistant.status == "empty"
        assert "没有检索到" in assistant.content


def test_retrieval_failure_marks_failed_without_losing_stream(api_env, monkeypatch):
    _stub_models(monkeypatch)

    def boom(query, **kwargs):
        raise RuntimeError("Milvus 不可达")

    monkeypatch.setattr(rag_chat_service, "retrieve_hits", boom)
    resp = api_env.client.post(
        "/chat/conversations/stream",
        json={
            "client_conversation_id": "conv-fail-01",
            "query": "x",
            "client_message_id": "msg-fail-01",
        },
    )
    events = _parse_sse(resp.text)
    assert [event for event, _ in events] == ["meta", "sources", "error", "done"]
    assert events[-1][1]["status"] == "failed"
    meta = next(data for event, data in events if event == "meta")
    with api_env.session_factory() as db:
        assistant = db.scalar(
            select(RagMessage).where(
                RagMessage.conversation_id == meta["conversation_id"],
                RagMessage.role == "assistant",
            )
        )
        assert assistant.status == "failed"


def test_duplicate_client_message_id_returns_conflict(api_env, monkeypatch):
    _, _, meta = _first_turn(api_env, monkeypatch)
    resp = api_env.client.post(
        "/chat/conversations/stream",
        json={
            "conversation_id": meta["conversation_id"],
            "query": "重复消息",
            "client_message_id": "msg-00000001",
        },
    )
    assert resp.status_code == 409
    with api_env.session_factory() as db:
        rows = db.scalars(
            select(RagMessage).where(
                RagMessage.conversation_id == meta["conversation_id"]
            )
        ).all()
        assert len(rows) == 2


def test_regenerate_reuses_user_message_and_keeps_single_assistant(api_env, monkeypatch):
    _, _, meta = _first_turn(api_env, monkeypatch)
    _stub_models(monkeypatch)
    _stub_retrieval(monkeypatch)
    _stub_llm(monkeypatch, pieces=("新的", "回答", "[1]。"))
    resp = api_env.client.post(
        f"/chat/conversations/{meta['conversation_id']}/messages/"
        f"{meta['assistant_message_id']}/regenerate"
    )
    assert resp.status_code == 200, resp.text
    events = _parse_sse(resp.text)
    assert events[-1][1]["status"] == "completed"
    with api_env.session_factory() as db:
        rows = db.scalars(
            select(RagMessage)
            .where(RagMessage.conversation_id == meta["conversation_id"])
            .order_by(RagMessage.id)
        ).all()
        assert [row.role for row in rows] == ["user", "assistant"]
        assert len(rows) == 2
        assert rows[0].content == "实训有几个"
        assert rows[1].content == "新的回答[1]。"


def test_conversation_list_rename_delete(api_env, monkeypatch):
    _, _, meta = _first_turn(api_env, monkeypatch)
    listing = api_env.client.get("/chat/conversations").json()
    assert listing["total"] == 1
    assert listing["items"][0]["id"] == meta["conversation_id"]

    renamed = api_env.client.patch(
        f"/chat/conversations/{meta['conversation_id']}", json={"title": "新的标题"}
    )
    assert renamed.status_code == 200
    assert renamed.json()["title"] == "新的标题"

    deleted = api_env.client.delete(f"/chat/conversations/{meta['conversation_id']}")
    assert deleted.status_code == 204
    assert api_env.client.get("/chat/conversations").json()["total"] == 0
    assert (
        api_env.client.get(f"/chat/conversations/{meta['conversation_id']}").status_code
        == 404
    )


def test_conversation_is_owner_scoped(api_env, monkeypatch):
    _, _, meta = _first_turn(api_env, monkeypatch)
    _AuthState.user = SimpleNamespace(id=2, username="bob", is_active=True)
    assert (
        api_env.client.get(f"/chat/conversations/{meta['conversation_id']}").status_code
        == 404
    )
    assert (
        api_env.client.get(
            f"/chat/conversations/{meta['conversation_id']}/messages"
        ).status_code
        == 404
    )
    resp = api_env.client.post(
        "/chat/conversations/stream",
        json={
            "conversation_id": meta["conversation_id"],
            "query": "越权提问",
            "client_message_id": "msg-00000002",
        },
    )
    assert resp.status_code == 404


def test_query_rewrite_is_used_for_retrieval_and_stored(api_env, monkeypatch):
    _, _, meta = _first_turn(api_env, monkeypatch, query="图书馆开放时间")
    monkeypatch.setattr(settings, "RAG_QUERY_REWRITE_MODE", "heuristic")
    _stub_models(monkeypatch)
    captured: list[str] = []
    _stub_retrieval(monkeypatch, captured=captured)
    _stub_llm(monkeypatch, pieces=("考试周", "延长", "[1]。"))

    async def fake_rewrite(cfg, history, query):
        return "图书馆考试周开放时间"

    monkeypatch.setattr(rag_chat_service, "rewrite_query", fake_rewrite)
    resp = api_env.client.post(
        "/chat/conversations/stream",
        json={
            "conversation_id": meta["conversation_id"],
            "query": "那考试周呢",
            "client_message_id": "msg-00000002",
        },
    )
    assert resp.status_code == 200
    assert captured == ["图书馆考试周开放时间"]
    with api_env.session_factory() as db:
        user = db.scalar(
            select(RagMessage).where(
                RagMessage.conversation_id == meta["conversation_id"],
                RagMessage.client_message_id == "msg-00000002",
            )
        )
        assert user.retrieval_query == "图书馆考试周开放时间"
        assert user.rewrite_status == "success"


def test_regenerate_failure_restores_previous_answer(api_env, monkeypatch):
    _, _, meta = _first_turn(api_env, monkeypatch)
    _stub_models(monkeypatch)

    def boom(query, **kwargs):
        raise RuntimeError("Milvus 暂时不可达")

    monkeypatch.setattr(rag_chat_service, "retrieve_hits", boom)
    resp = api_env.client.post(
        f"/chat/conversations/{meta['conversation_id']}/messages/"
        f"{meta['assistant_message_id']}/regenerate"
    )
    events = _parse_sse(resp.text)
    assert [event for event, _ in events] == ["meta", "sources", "error", "done"]
    assert "保留原回答" in next(data for event, data in events if event == "error")["message"]
    with api_env.session_factory() as db:
        assistant = db.get(RagMessage, meta["assistant_message_id"])
        assert assistant.status == "completed"
        assert assistant.content == "实训共 12 个[1]。"


def test_client_conversation_id_reuses_conversation(api_env, monkeypatch):
    _, _, meta = _first_turn(api_env, monkeypatch)
    _stub_models(monkeypatch)
    _stub_retrieval(monkeypatch)
    _stub_llm(monkeypatch, pieces=("第二", "轮", "[1]。"))
    resp = api_env.client.post(
        "/chat/conversations/stream",
        json={
            "client_conversation_id": "conv-00000001",
            "query": "第二问",
            "client_message_id": "msg-00000002",
        },
    )
    assert resp.status_code == 200
    second_meta = next(
        data for event, data in _parse_sse(resp.text) if event == "meta"
    )
    assert second_meta["conversation_id"] == meta["conversation_id"]
    with api_env.session_factory() as db:
        rows = db.scalars(
            select(RagMessage).where(
                RagMessage.conversation_id == meta["conversation_id"]
            )
        ).all()
        assert len(rows) == 4


def test_streaming_conversation_rejects_second_send(api_env, monkeypatch):
    _, _, meta = _first_turn(api_env, monkeypatch)
    with api_env.session_factory() as db:
        assistant = db.get(RagMessage, meta["assistant_message_id"])
        assistant.status = "streaming"
        db.commit()
    _stub_models(monkeypatch)
    resp = api_env.client.post(
        "/chat/conversations/stream",
        json={
            "conversation_id": meta["conversation_id"],
            "query": "并发提问",
            "client_message_id": "msg-00000002",
        },
    )
    assert resp.status_code == 409
    assert "正在生成" in resp.json()["detail"]


def test_stale_streaming_is_reconciled_on_list(api_env, monkeypatch):
    from datetime import datetime, timedelta

    _, _, meta = _first_turn(api_env, monkeypatch)
    with api_env.session_factory() as db:
        assistant = db.get(RagMessage, meta["assistant_message_id"])
        assistant.status = "streaming"
        assistant.updated_at = datetime.now() - timedelta(minutes=30)
        db.commit()
    assert api_env.client.get("/chat/conversations").status_code == 200
    with api_env.session_factory() as db:
        assistant = db.get(RagMessage, meta["assistant_message_id"])
        assert assistant.status == "failed"
        assert "生成中断" in (assistant.error_message or "")


def test_stopped_status_and_partial_content_are_persisted(api_env, monkeypatch):
    _, _, meta = _first_turn(api_env, monkeypatch)
    from app.services import rag_conversation_service as conv_service

    with api_env.session_factory() as db:
        conv_service.finalize_assistant(
            db,
            meta["assistant_message_id"],
            content="已经生成一半",
            status="stopped",
            sources=[],
            cited_indices=[],
            elapsed_ms=123,
        )
    payload = api_env.client.get(
        f"/chat/conversations/{meta['conversation_id']}/messages"
    ).json()
    assistant = payload["items"][1]
    assert assistant["status"] == "stopped"
    assert assistant["content"] == "已经生成一半"


def test_old_stateless_endpoint_is_gone(api_env):
    resp = api_env.client.post("/chat/rag/stream", json={"query": "x"})
    assert resp.status_code in (404, 405)
