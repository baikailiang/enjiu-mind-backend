"""文档智能体问答（SSE）。

流程：校验文档/权限 → 准备会话轮次 → 调 agent-engine 运行 → 代理事件流 →
按证据登记转引用 → 落库。任何前置条件不满足（未启用/地图未就绪/引擎不可用）
返回 409，前端可自动退回普通 RAG；不在这里提前写会话轮次。
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from typing import Annotated, Any, AsyncIterator, Iterator, Optional

import httpx
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.api.deps import PermissionDep, get_current_active_user, get_db
from app.api.v1.endpoints.chat import _http_for_conversation_error, _sse
from app.core.config import settings
from app.db.session import SessionLocal
from app.models.document_map import MAP_STATUS_READY
from app.models.import_task import IMPORT_STATUS_SUCCESS
from app.models.rag_chat import (
    MESSAGE_STATUS_COMPLETED,
    MESSAGE_STATUS_EMPTY,
    MESSAGE_STATUS_FAILED,
    MESSAGE_STATUS_STOPPED,
    RagConversation,
)
from app.models.user import User
from app.services import (
    agent_engine_registry,
    agent_evidence_service,
    ai_model_service,
    document_map_service,
    import_task_service,
    knowledge_service,
    rag_chat_service,
    security_policy_service,
)
from app.services import rag_conversation_service as conv_service

log = logging.getLogger(__name__)

router = APIRouter(prefix="/chat", tags=["文档智能体问答"])

_EVIDENCE_RE = re.compile(r"\[(E\d+)\]")
_TOOL_LABELS = {
    "doc_brief": "正在阅读文档简报",
    "doc_outline": "正在查看目录",
    "doc_section": "正在阅读章节",
    "doc_table": "正在核对表格",
    "doc_search": "正在文档内检索",
}


class AgentStreamRequest(BaseModel):
    model_config = ConfigDict(protected_namespaces=())

    conversation_id: Optional[int] = None
    client_conversation_id: Optional[str] = Field(default=None, max_length=128)
    query: str = Field(min_length=1, max_length=4000)
    client_message_id: str = Field(min_length=1, max_length=64)
    model_id: Optional[int] = Field(default=None, ge=1)


def _engine_headers(target: Any) -> dict[str, str]:
    headers = {"Content-Type": "application/json"}
    if target.token:
        headers["X-Engine-Token"] = target.token
    return headers


async def _engine_ready(target: Any) -> bool:
    if not settings.AGENT_ENGINE_ENABLED:
        return False
    try:
        async with httpx.AsyncClient(timeout=3.0, trust_env=False) as client:
            response = await client.get(f"{target.base_url.rstrip('/')}/healthz")
            return response.status_code == 200
    except Exception:  # noqa: BLE001
        return False


def _tool_label(name: str, map_row: Any) -> str:
    base = _TOOL_LABELS.get(name, f"正在调用 {name}")
    return base


async def _engine_events(
    client: httpx.AsyncClient, run_id: str
) -> AsyncIterator[tuple[str, dict[str, Any]]]:
    """解析 agent-engine 的 SSE；15 秒没事件就向前端发心跳。"""
    async with client.stream(
        "GET",
        f"/v1/runs/{run_id}/events",
        timeout=None,
    ) as response:
        if response.status_code != 200:
            body = (await response.aread()).decode(errors="replace")
            raise RuntimeError(f"事件流 {response.status_code}: {body[:200]}")
        event_type = ""
        data_lines: list[str] = []
        iterator = response.aiter_lines().__aiter__()
        while True:
            try:
                line = await iterator.__anext__()
            except StopAsyncIteration:
                break
            if line.startswith(":"):
                yield "__ping__", {}
                continue
            if line == "":
                if data_lines:
                    try:
                        payload = json.loads("\n".join(data_lines))
                    except (TypeError, ValueError):
                        payload = {}
                    yield str(payload.get("type") or event_type or "unknown"), payload
                event_type = ""
                data_lines = []
            elif line.startswith("event: "):
                event_type = line[7:].strip()
            elif line.startswith("data: "):
                data_lines.append(line[6:])


def _rewrite_citations_by_id(answer: str, index_by_id: dict[str, int]) -> str:
    def replace(match: re.Match[str]) -> str:
        number = index_by_id.get(match.group(1))
        # 未知证据编号（例如模型沿用了上一轮、但本轮没有登记证据）不能
        # 把内部编号暴露给用户，直接去掉；能映射的仍显示为来源序号。
        return f"[{number}]" if number is not None else ""

    return _EVIDENCE_RE.sub(replace, answer or "")


def _rewrite_citations(answer: str, evidence: list[dict[str, Any]]) -> str:
    index_by_id = {
        str(item.get("evidence_id")): index
        for index, item in enumerate(evidence, start=1)
        if item.get("evidence_id")
    }
    return _rewrite_citations_by_id(answer, index_by_id)


#: 流式片段末尾可能是未闭合的引用标记（如 "[E" / "[E1"），留到下一片段再改写
_PARTIAL_CITATION_TAIL = re.compile(r"\[(?:E\d*)?$")


def _split_partial_citation(text: str) -> tuple[str, str]:
    """把可安全改写的正文与末尾未完成的引用标记分开。"""
    match = _PARTIAL_CITATION_TAIL.search(text)
    if match is None:
        return text, ""
    return text[: match.start()], text[match.start() :]


def _append_answer_delta(
    parts: list[str],
    tail: str,
    text: str,
    *,
    separator: bool,
) -> tuple[str, bool]:
    """追加一段回答；工具调用后的新一段前补空行，避免 Markdown 标题被拼成行内文本。"""
    if (
        separator
        and tail
        and not tail.endswith(("\n", "\r"))
        and not text.startswith(("\n", "\r"))
    ):
        text = "\n\n" + text
    parts.append(text)
    return (text[-1:] if text else tail), False


def _source_payload(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "chunk_id": item.get("chunk_id") or "",
        "doc_id": item.get("doc_id") or "",
        "doc_name": item.get("doc_name") or "",
        "doc_type": item.get("doc_type") or "text",
        "score": float(item.get("score") or 0),
        "snippet": item.get("snippet") or "",
        "page_number": item.get("page_number"),
        "paragraph_index": item.get("paragraph_index"),
        "chunk_index": item.get("chunk_index"),
        "section": item.get("section") or "",
        "media_url": item.get("media_url"),
        "start_time": item.get("start_time"),
        "end_time": item.get("end_time"),
        "formatted_time": item.get("formatted_time"),
        "content_kind": item.get("content_kind") or "",
        "speakers": item.get("speakers") or "",
        "kb_id": item.get("kb_id"),
        "snippet_truncated": bool(item.get("snippet_truncated")),
        "total_chars": int(item.get("total_chars") or 0),
        "table_rows": item.get("table_rows"),
    }


async def _fallback_rag_events(
    *,
    task_id: str,
    kb_id: int,
    ctx: Any,
    query: str,
    history: list[Any],
    assistant_id: int,
    started: float,
    model_id: Optional[int] = None,
) -> AsyncIterator[str]:
    """智能体失败后的同轮降级：复用现有 RAG，不新增用户消息，避免重复提问。"""
    from app.core.workflow_engine.executors.llm import chat_completion

    log.info("文档智能体降级普通 RAG：task_id=%s", task_id)
    with SessionLocal() as db:
        try:
            embedding_config = rag_chat_service.resolve_kb_embedding(
                db, kb_id, tenant_id=ctx.tenant_id
            )
            hits = await asyncio.to_thread(
                rag_chat_service.retrieve_hits,
                query,
                kb_id=kb_id,
                task_ids=[task_id],
                top_k=settings.RAG_TOP_K,
                embedding_config=embedding_config,
                permission=ctx.milvus_prefilter(),
            )
            sources = [
                rag_chat_service.hit_to_source(hit).to_dict() for hit in hits
            ]
            yield _sse(
                "sources",
                {
                    "sources": sources,
                    "retrieved": len(sources),
                    "elapsed_ms": int((time.monotonic() - started) * 1000),
                },
            )
            if not sources:
                answer = rag_chat_service.NO_SOURCE_REPLY
                for piece in _chunks(answer):
                    yield _sse("message", {"delta": piece})
                elapsed = int((time.monotonic() - started) * 1000)
                yield _sse(
                    "done",
                    {"status": MESSAGE_STATUS_EMPTY, "elapsed_ms": elapsed, "fallback": True},
                )
                _finalize(
                    assistant_id,
                    content=answer,
                    status=MESSAGE_STATUS_EMPTY,
                    sources=[],
                    cited_indices=[],
                    elapsed_ms=elapsed,
                )
                return

            answer_llm = rag_chat_service.resolve_chat_llm(
                db, model_id=model_id, tenant_id=ctx.tenant_id
            )
            if answer_llm is None:
                raise RuntimeError("没有可用的作答模型")
            messages = rag_chat_service.build_llm_messages(query, 
                [rag_chat_service.hit_to_source(hit) for hit in hits], history)
            queue: asyncio.Queue[str] = asyncio.Queue()

            def emit(delta: str) -> None:
                queue.put_nowait(delta)

            producer = asyncio.create_task(
                chat_completion(
                    answer_llm,
                    messages,
                    temperature=0.3,
                    max_tokens=settings.RAG_MAX_TOKENS,
                    timeout=float(settings.RAG_TIMEOUT),
                    stream=True,
                    emit_delta=emit,
                    extra_body=rag_chat_service.deepseek_thinking_off_body(answer_llm),
                )
            )
            parts: list[str] = []
            while True:
                if producer.done() and queue.empty():
                    break
                try:
                    delta = await asyncio.wait_for(
                        queue.get(), timeout=settings.CHAT_SSE_HEARTBEAT_SECONDS
                    )
                except asyncio.TimeoutError:
                    yield ": ping\n\n"
                    continue
                if delta:
                    parts.append(delta)
                    yield _sse("message", {"delta": delta})
            answer, usage, finish_reason = await producer
            answer = "".join(parts) or answer
            cited = rag_chat_service.extract_citation_ids(answer, len(sources))
            elapsed = int((time.monotonic() - started) * 1000)
            yield _sse(
                "done",
                {
                    "status": MESSAGE_STATUS_COMPLETED,
                    "elapsed_ms": elapsed,
                    "fallback": True,
                    "usage": {
                        "prompt_tokens": usage.prompt_tokens,
                        "completion_tokens": usage.completion_tokens,
                    },
                    "finish_reason": finish_reason,
                },
            )
            _finalize(
                assistant_id,
                content=answer,
                status=MESSAGE_STATUS_COMPLETED,
                sources=sources,
                cited_indices=cited,
                prompt_tokens=usage.prompt_tokens,
                completion_tokens=usage.completion_tokens,
                elapsed_ms=elapsed,
            )
        except Exception as exc:  # noqa: BLE001
            log.exception("智能体降级 RAG 失败：task_id=%s", task_id)
            yield _sse("error", {"message": "智能体与普通问答都暂时不可用，请稍后重试"})
            yield _sse(
                "done",
                {"status": MESSAGE_STATUS_FAILED, "elapsed_ms": int((time.monotonic() - started) * 1000)},
            )
            _finalize(
                assistant_id,
                content="",
                status=MESSAGE_STATUS_FAILED,
                sources=[],
                cited_indices=[],
                elapsed_ms=int((time.monotonic() - started) * 1000),
                error=f"{type(exc).__name__}: {exc}",
            )


def _chunks(text: str, size: int = 16) -> Iterator[str]:
    for index in range(0, len(text), size):
        yield text[index : index + size]


def _finalize(
    assistant_message_id: int,
    *,
    content: str,
    status: str,
    sources: list[dict[str, Any]],
    cited_indices: list[int],
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    elapsed_ms: int = 0,
    error: Optional[str] = None,
) -> None:
    try:
        with SessionLocal() as db:
            conv_service.finalize_assistant(
                db,
                assistant_message_id,
                content=content,
                status=status,
                sources=sources,
                cited_indices=cited_indices,
                prompt_tokens=prompt_tokens or None,
                completion_tokens=completion_tokens or None,
                elapsed_ms=elapsed_ms,
                finish_reason="agent",
                error_message=error,
                model_name="document-analyst",
            )
    except Exception:  # noqa: BLE001 - 落库失败不能盖住已生成的回答
        log.exception("智能体回答落库失败：assistant_message_id=%s", assistant_message_id)


@router.post(
    "/documents/{task_id}/agent/stream",
    summary="文档智能体问答（SSE；失败可由前端降级到普通 RAG）",
)
async def agent_document_stream(
    task_id: str,
    body: AgentStreamRequest,
    db: Annotated[Session, Depends(get_db)],
    user: Annotated[User, Depends(get_current_active_user)],
    ctx: PermissionDep,
) -> StreamingResponse:
    task = import_task_service.get_by_task_id(db, task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="文档不存在")
    kb = knowledge_service.get_by_id(db, task.kb_id)
    if kb is None or not ctx.can_read_row(
        tenant_id=kb.tenant_id,
        visibility=kb.visibility,
        scope_id=kb.scope_id,
        owner_id=kb.owner_id,
    ):
        raise HTTPException(status_code=404, detail="知识库不存在")
    if task.tenant_id is not None and task.tenant_id != ctx.tenant_id:
        raise HTTPException(status_code=404, detail="文档不存在")
    if task.status != IMPORT_STATUS_SUCCESS:
        raise HTTPException(status_code=409, detail="文档尚未导入完成")
    map_row = document_map_service.get_map(db, task.task_id)
    if map_row is None or map_row.status != MAP_STATUS_READY:
        raise HTTPException(status_code=409, detail="文档知识地图尚未生成")
    target = (
        agent_engine_registry.resolve_target(db, ctx.tenant_id)
        if settings.AGENT_ENGINE_ENABLED
        else None
    )
    if target is None:
        raise HTTPException(status_code=409, detail="智能体服务暂不可用")
    if not await _engine_ready(target):
        raise HTTPException(status_code=409, detail="智能体服务暂不可用")
    model_record = ai_model_service.resolve_agent_model(db, body.model_id, ctx)
    if body.model_id is not None and model_record is None:
        raise HTTPException(status_code=400, detail="选择的模型不可用")
    model_override = ai_model_service.agent_model_override(model_record)

    try:
        prepared = conv_service.prepare_turn(
            db,
            ctx,
            conversation_id=body.conversation_id,
            client_conversation_id=body.client_conversation_id,
            kb_id=task.kb_id,
            kb_name=kb.name,
            doc_ids=[task.task_id],
            query=body.query,
            client_message_id=body.client_message_id,
        )
    except Exception as exc:  # noqa: BLE001
        raise _http_for_conversation_error(exc) from exc

    conversation_id = prepared.conversation.id
    assistant_id = prepared.assistant_message.id
    stored_session_id = prepared.conversation.agent_session_id
    stored_instance_id = prepared.conversation.agent_engine_instance_id
    # 租户换绑引擎后，旧 session 在新实例里不存在；清掉旧映射，按新实例重建
    if stored_session_id and stored_instance_id != target.instance_id:
        stored_session_id = None
        with SessionLocal() as session_db:
            conversation_row = session_db.get(RagConversation, conversation_id)
            if conversation_row is not None:
                conversation_row.agent_session_id = None
                conversation_row.agent_engine_instance_id = None
                session_db.commit()
    started = time.monotonic()

    async def event_stream() -> AsyncIterator[str]:
        text_counter = 0
        tool_counter = 0
        current_text_id: Optional[str] = None
        running_tools: dict[str, str] = {}
        ignored_tool_calls: set[str] = set()
        last_tool_id: Optional[str] = None
        pending_text = ""
        run_output = ""
        citation_index: dict[str, int] = {}
        stream_carry = ""
        prompt_tokens = 0
        completion_tokens = 0
        tool_calls = 0
        run_id: Optional[str] = None
        engine_error: Optional[str] = None
        run_status = MESSAGE_STATUS_FAILED
        client = httpx.AsyncClient(
            base_url=target.base_url.rstrip("/"),
            headers=_engine_headers(target),
            timeout=httpx.Timeout(30.0, read=None),
            trust_env=False,
        )
        try:
            yield _sse(
                "meta",
                {
                    "conversation_id": conversation_id,
                    "user_message_id": prepared.user_message.id,
                    "assistant_message_id": assistant_id,
                    "title": prepared.conversation.title or "",
                },
            )
            # 引擎冷启动/排队期间没有 token，先给前端一个可见阶段，
            # 否则首个问题会长时间停留在静态的「正在回答…」。
            yield _sse(
                "status",
                {"phase": "starting", "message": "正在启动智能体…"},
            )
            try:
                async def start_engine(session_id: Optional[str]) -> httpx.Response:
                    payload: dict[str, Any] = {
                        "agent_id": target.agent_id,
                        "input": body.query,
                        "owner": str(ctx.user_id),
                        "context": {
                            "user_id": ctx.user_id,
                            "tenant_id": ctx.tenant_id,
                            "kb_id": task.kb_id,
                            "task_id": task.task_id,
                            "conversation_id": conversation_id,
                            "model_id": body.model_id,
                        },
                    }
                    if model_override:
                        payload["model"] = model_override
                    security = security_policy_service.resolve_run_security(
                        db, ctx.tenant_id, getattr(target, "agent_id", ""),
                        ctx.user_id,
                    )
                    if security:
                        payload["security"] = security
                        payload["context"]["security"] = security
                    if session_id:
                        payload["session_id"] = session_id
                    return await client.post("/v1/runs", json=payload)

                start = await start_engine(stored_session_id)
                # 引擎会话被清理/换库：清掉旧映射，按新会话重试一次
                if start.status_code == 404 and stored_session_id:
                    with SessionLocal() as session_db:
                        conversation_row = session_db.get(
                            RagConversation, conversation_id
                        )
                        if conversation_row is not None:
                            conversation_row.agent_session_id = None
                            conversation_row.agent_engine_instance_id = None
                            session_db.commit()
                    start = await start_engine(None)
                start.raise_for_status()
                start_payload = start.json()
                run_id = str(start_payload["run_id"])
                engine_session_id = str(start_payload.get("session_id") or "")
                if engine_session_id and engine_session_id != stored_session_id:
                    with SessionLocal() as session_db:
                        conversation_row = session_db.get(
                            RagConversation, conversation_id
                        )
                        if conversation_row is not None:
                            conversation_row.agent_session_id = engine_session_id
                            conversation_row.agent_engine_instance_id = (
                                target.instance_id
                            )
                            session_db.commit()
            except Exception as exc:  # noqa: BLE001 - 启动失败同轮降级到普通 RAG
                engine_error = f"智能体启动失败：{type(exc).__name__}: {exc}"
                log.warning("智能体启动失败：task_id=%s", task.task_id, exc_info=True)
                yield _sse(
                    "status",
                    {"phase": "fallback", "message": "智能体暂不可用，已切换普通问答"},
                )
                async for chunk in _fallback_rag_events(
                    task_id=task.task_id,
                    kb_id=task.kb_id,
                    ctx=ctx,
                    query=body.query,
                    history=prepared.history,
                    assistant_id=assistant_id,
                    started=started,
                    model_id=body.model_id,
                ):
                    yield chunk
                return

            async for event_type, payload in _engine_events(client, run_id):
                if event_type == "__ping__":
                    yield ": ping\n\n"
                    continue
                data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
                if event_type == "run.started":
                    # 运行已被引擎接收，接下来是初始化 + 模型首回合；
                    # 计划要等模型自己调用 plan_add_step，先告知用户正在规划。
                    yield _sse(
                        "status",
                        {"phase": "planning", "message": "正在规划回答…"},
                    )
                elif event_type == "message.delta":
                    text = str(data.get("text") or "")
                    if text:
                        pending_text += text
                        if current_text_id is None:
                            text_counter += 1
                            current_text_id = f"text-{text_counter}"
                            yield _sse(
                                "block.start",
                                {"id": current_text_id, "kind": "text"},
                            )
                        stream_carry += text
                        ready, stream_carry = _split_partial_citation(stream_carry)
                        if ready:
                            yield _sse(
                                "block.delta",
                                {
                                    "id": current_text_id,
                                    "text": _rewrite_citations_by_id(ready, citation_index),
                                },
                            )
                elif event_type == "message.completed":
                    # 本回合文本已生成完；最终回答仍以 run.completed.output 为准，
                    # 这里只把「整理引用/来源」阶段放到输入框上方，不再让它
                    # 看起来像回答正文的结尾。
                    if current_text_id is not None:
                        yield _sse(
                            "status",
                            {"phase": "finalizing", "message": "正在整理回答…"},
                        )
                elif event_type == "tool.call":
                    name = str(data.get("name") or "")
                    call_id = str(data.get("call_id") or "")
                    # plan_* 是内部计划工具，计划本身由 plan 事件展示，
                    # 不占用执行时间线的工具卡片。
                    if name.startswith("plan_"):
                        if call_id:
                            ignored_tool_calls.add(call_id)
                        pending_text = ""
                        continue
                    tool_calls += 1
                    if current_text_id is not None:
                        if stream_carry:
                            yield _sse(
                                "block.delta",
                                {
                                    "id": current_text_id,
                                    "text": _rewrite_citations_by_id(stream_carry, citation_index),
                                },
                            )
                            stream_carry = ""
                        # 这段文本后面跟了工具调用，说明它是过程旁白而不是最终回答
                        yield _sse(
                            "block.end",
                            {"id": current_text_id, "kind": "process"},
                        )
                        current_text_id = None
                    tool_counter += 1
                    tool_id = f"tool-{tool_counter}"
                    running_tools[call_id or tool_id] = tool_id
                    last_tool_id = tool_id
                    pending_text = ""
                    yield _sse(
                        "tool.start",
                        {
                            "id": tool_id,
                            "name": name,
                            "args": data.get("args") or {},
                            "plan_step_id": data.get("plan_step_id"),
                        },
                    )
                    yield _sse(
                        "status",
                        {"phase": "tool", "tool": name, "message": _tool_label(name, map_row)},
                    )
                elif event_type == "tool.result":
                    call_id = str(data.get("call_id") or "")
                    if call_id and call_id in ignored_tool_calls:
                        ignored_tool_calls.discard(call_id)
                        continue
                    tool_id = running_tools.pop(call_id, None) if call_id else None
                    if tool_id is None:
                        tool_id = last_tool_id
                    if tool_id:
                        preview = str(data.get("result_preview") or "")
                        duration_ms = int(data.get("duration_ms") or 0)
                        failed = '"ok": false' in preview or '"ok":false' in preview
                        # 本地工具的耗时/成败包在 result_preview 的 JSON 里，
                        # 事件顶层没有 duration_ms；解析出来卡片才不会一直显示 0ms。
                        try:
                            detail = json.loads(preview) if preview else {}
                        except (TypeError, ValueError):
                            detail = {}
                        if isinstance(detail, dict):
                            duration_ms = duration_ms or int(
                                detail.get("duration_ms") or 0
                            )
                            if detail.get("ok") is False:
                                failed = True
                        yield _sse(
                            "tool.end",
                            {
                                "id": tool_id,
                                "status": "error" if failed else "ok",
                                "duration_ms": duration_ms,
                                "summary": preview[:300],
                                "plan_step_id": data.get("plan_step_id"),
                            },
                        )
                    if run_id:
                        citation_index = {
                            str(item.get("evidence_id")): index
                            for index, item in enumerate(
                                agent_evidence_service.list_evidence(run_id), start=1
                            )
                            if item.get("evidence_id")
                        }
                elif event_type in ("plan.updated", "plan.completed"):
                    steps = data.get("steps")
                    if isinstance(steps, list):
                        yield _sse("plan", {"steps": steps})
                elif event_type == "usage.updated":
                    prompt_tokens = max(prompt_tokens, int(data.get("prompt_tokens") or 0))
                    completion_tokens = max(
                        completion_tokens, int(data.get("completion_tokens") or 0)
                    )
                elif event_type == "run.completed":
                    finish_reason = str(data.get("finish_reason") or "")
                    output = str(data.get("output") or payload.get("output") or "")
                    if finish_reason == "error":
                        run_status = MESSAGE_STATUS_FAILED
                        engine_error = "模型调用失败"
                        break
                    run_status = MESSAGE_STATUS_COMPLETED
                    run_output = output
                    break
                elif event_type == "run.failed":
                    run_status = MESSAGE_STATUS_FAILED
                    engine_error = str(data.get("reason") or payload.get("reason") or "智能体运行失败")
                    break
                elif event_type == "run.cancelled":
                    run_status = MESSAGE_STATUS_STOPPED
                    break

            # 最终回答以引擎的 run.completed.output 为准；过程文本已经作为
            # 独立时间线块下发，这里只负责把最后一块标记成回答。
            final_text = run_output or pending_text
            if not final_text.strip() and run_status != MESSAGE_STATUS_STOPPED:
                # 智能体没有产出（模型失败/额度/空回答）→ 同轮走现有 RAG，
                # 用户看到的是一份正常回答，而不是错误页
                yield _sse("timeline.reset", {})
                yield _sse(
                    "status",
                    {"phase": "fallback", "message": "智能体暂不可用，已切换普通问答"},
                )
                async for chunk in _fallback_rag_events(
                    task_id=task.task_id,
                    kb_id=task.kb_id,
                    ctx=ctx,
                    query=body.query,
                    history=prepared.history,
                    assistant_id=assistant_id,
                    started=started,
                    model_id=body.model_id,
                ):
                    yield chunk
                return

            evidence = agent_evidence_service.list_evidence(run_id) if run_id else []
            answer = _rewrite_citations(final_text, evidence)
            sources = [_source_payload(item) for item in evidence]
            cited_indices = rag_chat_service.extract_citation_ids(answer, len(sources))
            elapsed_ms = int((time.monotonic() - started) * 1000)
            final_status = (
                run_status
                if run_status == MESSAGE_STATUS_COMPLETED
                else (MESSAGE_STATUS_COMPLETED if answer else run_status)
            )
            if not answer:
                final_status = MESSAGE_STATUS_EMPTY if not engine_error else final_status
                if not engine_error:
                    engine_error = "智能体没有生成回答"
            if answer:
                if current_text_id is None:
                    text_counter += 1
                    current_text_id = f"text-{text_counter}"
                    yield _sse(
                        "block.start",
                        {"id": current_text_id, "kind": "answer"},
                    )
                elif stream_carry:
                    yield _sse(
                        "block.delta",
                        {
                            "id": current_text_id,
                            "text": _rewrite_citations_by_id(stream_carry, citation_index),
                        },
                    )
                    stream_carry = ""
                yield _sse("block.answer", {"id": current_text_id, "text": answer})
                yield _sse("block.end", {"id": current_text_id})
                current_text_id = None
            elif current_text_id is not None:
                if stream_carry:
                    yield _sse(
                        "block.delta",
                        {
                            "id": current_text_id,
                            "text": _rewrite_citations_by_id(stream_carry, citation_index),
                        },
                    )
                    stream_carry = ""
                yield _sse("block.end", {"id": current_text_id})
                current_text_id = None

            if evidence:
                yield _sse(
                    "sources",
                    {"sources": sources, "retrieved": len(sources), "elapsed_ms": elapsed_ms},
                )
            # 已经有最终回答时，运行尾部的预算/收尾异常不应盖掉回答；
            # 只有完全没有产出时才提示用户失败。
            if engine_error and not answer:
                yield _sse("error", {"message": "智能体运行失败，请稍后重试"})
            yield _sse(
                "done",
                {
                    "status": final_status,
                    "elapsed_ms": elapsed_ms,
                    "answer_chars": len(answer),
                    "usage": {
                        "prompt_tokens": prompt_tokens,
                        "completion_tokens": completion_tokens,
                    },
                },
            )
            _finalize(
                assistant_id,
                content=answer,
                status=final_status,
                sources=sources,
                cited_indices=cited_indices,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                elapsed_ms=elapsed_ms,
                error=engine_error,
            )
            log.info(
                "文档智能体完成：task_id=%s run_id=%s tools=%s tokens=%s/%s "
                "elapsed_ms=%s fallback=%s error=%s",
                task.task_id,
                run_id,
                tool_calls,
                prompt_tokens,
                completion_tokens,
                elapsed_ms,
                False,
                bool(engine_error),
            )
        except asyncio.CancelledError:
            if run_id:
                try:
                    await client.post(f"/v1/runs/{run_id}/cancel")
                except Exception:  # noqa: BLE001
                    pass
            content = _rewrite_citations(
                pending_text,
                agent_evidence_service.list_evidence(run_id) if run_id else [],
            )
            _finalize(
                assistant_id,
                content=content,
                status=MESSAGE_STATUS_STOPPED,
                sources=[],
                cited_indices=[],
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                elapsed_ms=int((time.monotonic() - started) * 1000),
            )
            raise
        except Exception as exc:  # noqa: BLE001 - 代理异常也要给前端收尾
            log.exception("智能体事件流异常：task_id=%s", task.task_id)
            yield _sse("error", {"message": "智能体回答中断，请重试"})
            yield _sse(
                "done",
                {"status": MESSAGE_STATUS_FAILED, "elapsed_ms": int((time.monotonic() - started) * 1000)},
            )
            _finalize(
                assistant_id,
                content=pending_text,
                status=MESSAGE_STATUS_FAILED,
                sources=[],
                cited_indices=[],
                elapsed_ms=int((time.monotonic() - started) * 1000),
                error=f"{type(exc).__name__}: {exc}",
            )
        finally:
            await client.aclose()

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
