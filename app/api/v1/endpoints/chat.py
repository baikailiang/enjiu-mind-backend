"""智能问答（多模态 RAG）接口：SSE 流式问答 + 音视频媒体播放。

全新独立路由（/chat），不与知识库管理（/knowledge）共状态：检索只读 Milvus，
不触碰任何解析 / 向量化入库链路。

SSE 事件协议（与前端 components/workflow/sse.ts 的解析规则匹配）：
- `sources`：LLM 出字前先推 Top-K 引用源完整元数据（含音视频时间戳）
- `message`：逐段推送回答增量 `{"delta": "..."}`
- `done`：结束标记与统计耗时
- `error`：异常时的人话提示（之后仍会补一个 done，让前端统一收尾）
- `: ping`：LLM 首字延迟期间的心跳注释行

媒体端点：`<video>/<audio>` 标签发不了 Authorization 头，播放地址里的鉴权走
query 参数；为控制暴露面，URL 里只放**短时效专用 token**（scope=media，默认
30 分钟），由 `POST /chat/media-token` 用登录态换发，而不是把 1 天有效期的
登录 JWT 直接拼进 src。FileResponse 走 Starlette 内置的 Range 支持，进度条
拖动 / 按时间点 seek 才能工作。
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Annotated, Any, AsyncIterator, Iterator, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse, Response, StreamingResponse
from sqlalchemy.orm import Session

from app.api.deps import PermissionDep, get_current_active_user, get_db
from app.core.config import settings
from app.core.security import create_access_token, decode_access_token
from app.db.session import SessionLocal
from app.models.rag_chat import (
    MESSAGE_STATUS_COMPLETED,
    MESSAGE_STATUS_EMPTY,
    MESSAGE_STATUS_FAILED,
    MESSAGE_STATUS_STOPPED,
)
from app.models.user import User
from app.schemas.chat import (
    RagConversationOut,
    RagConversationUpdate,
    RagMessageOut,
    RagMessagePage,
    RagStreamRequest,
)
from app.schemas.common import Page
from app.services import import_task_service, rag_chat_service
from app.services import rag_conversation_service as conv_service

log = logging.getLogger(__name__)

router = APIRouter(prefix="/chat", tags=["智能问答"])

MEDIA_SCOPE = "media"


def _sse(event: str, data: dict[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


@router.post(
    "/media-token",
    summary="签发音视频播放用的短时效 token",
)
def issue_media_token(
    user: Annotated[User, Depends(get_current_active_user)],
) -> dict[str, Any]:
    """用登录态换一个只用于媒体播放的短时效 token（默认 30 分钟）。

    播放地址会以明文出现在 <video src> 里，用独立短 token 把暴露面压到最小；
    过期后前端重新换发即可（播放器组件对 401 自动重试一次换发）。
    """
    token = create_access_token(
        subject=str(user.id),
        expires_delta=timedelta(minutes=settings.CHAT_MEDIA_TOKEN_EXPIRE_MINUTES),
        extra_claims={"scope": MEDIA_SCOPE},
    )
    return {"token": token, "expires_in": settings.CHAT_MEDIA_TOKEN_EXPIRE_MINUTES * 60}


def _require_media_token(token: str) -> int:
    """校验媒体 query token，返回用户 ID。只认 scope=media 的短时效 token。"""
    payload = decode_access_token(token or "")
    if not payload or payload.get("scope") != MEDIA_SCOPE:
        raise HTTPException(status_code=401, detail="媒体 token 无效或已过期，请重新发起播放")
    try:
        return int(payload.get("sub"))
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=401, detail="媒体 token 无效") from exc


def _media_task_visible(db: Session, task, user_id: int) -> bool:
    """媒体端点的任务可见性：与文档管理同一套钥匙包判定。

    独立函数而不复用 knowledge 端点的 _task_or_404：这里的调用方只有
    user_id（媒体 token 里没有 PermissionContext），临时解析一份钥匙包；
    任何解析失败按不可见处理（媒体的兜底方向要保守，管理接口才宽松）。
    """
    from app.models.user import User
    from app.services import permission_service

    user = db.get(User, user_id)
    if user is None:
        return False
    ctx = permission_service.resolve_permission_context(db, user)
    if getattr(task, "owner_id", None) == ctx.user_id:
        return True
    from app.models.knowledge import KnowledgeBase

    def _task_tags_visible() -> bool:
        """任务自身的标签判定（NULL 标签按公开旧语义放行——存量兼容红线）。"""
        return ctx.can_read_row(
            tenant_id=getattr(task, "tenant_id", None),
            visibility=getattr(task, "visibility", None),
            scope_id=getattr(task, "scope_id", None),
            owner_id=getattr(task, "owner_id", None),
        )

    # 任务有显式可见性（上传时选过范围）：以任务为准，覆盖库级设置
    # （can_read_row 自带租户判定，无需再单独查一遍）
    if getattr(task, "visibility", None) is not None:
        return _task_tags_visible()
    # 无任务级标签：跟随知识库；kb 已不存在（被删/存量脏数据）按公开兜底
    kb = db.get(KnowledgeBase, task.kb_id)
    if kb is None:
        return True
    return ctx.can_read_row(
        tenant_id=kb.tenant_id, visibility=kb.visibility,
        scope_id=kb.scope_id, owner_id=kb.owner_id,
    )


def _proxy_object_storage(task, request: Request) -> Optional[Response]:
    """MinIO 任务的媒体代理：None 表示不是 MinIO 任务（走本地逻辑）。"""
    from app.services.storage import get_storage
    from app.services.storage.base import StorageError
    from app.services.storage.minio_s3 import MinioStorage

    key = getattr(task, "storage_key", None)
    driver = getattr(task, "storage_driver", None)
    if not key or driver != "minio":
        return None
    store = get_storage()
    if not isinstance(store, MinioStorage):
        return None
    try:
        info = store.stat(key)
    except StorageError as exc:
        raise HTTPException(status_code=503, detail=f"对象存储暂不可用：{exc}") from exc
    if info is None:
        raise HTTPException(status_code=404, detail="原始文件不存在或已被清理")
    size = int(info.get("size") or 0)
    media_type = rag_chat_service.MIME_BY_SUFFIX.get(
        Path(key).suffix.lower(), "application/octet-stream"
    )

    range_value = request.headers.get("range", "").strip()
    span = _parse_range(range_value, size) if range_value else None
    headers = {"Accept-Ranges": "bytes", "Content-Type": media_type}
    if span is None:
        return StreamingResponse(
            store.iterate_range(key, 0, max(0, size - 1)) if size else iter([b""]),
            media_type=media_type,
            headers={**headers, "Content-Length": str(size)},
        )
    start, end = span
    if start >= size:
        return Response(
            status_code=416,
            headers={"Content-Range": f"bytes */{size}"},
        )
    end = min(end, size - 1)
    return StreamingResponse(
        store.iterate_range(key, start, end),
        status_code=206,
        media_type=media_type,
        headers={
            **headers,
            "Content-Range": f"bytes {start}-{end}/{size}",
            "Content-Length": str(end - start + 1),
        },
    )


@router.get(
    "/media/{task_id}",
    summary="音视频原始文件（内联播放，支持 Range）",
)
def stream_media(
    task_id: str,
    request: Request,
    db: Annotated[Session, Depends(get_db)],
    token: str = Query(default="", description="短时效媒体 token（POST /chat/media-token 换发）"),
) -> Response:
    """按导入任务播放原始音视频文件。

    鉴权两层：短时效媒体 token（防 URL 泄露）+ 任务可见性（钥匙包判定，
    拿到 task_id 的人不一定有权听这堂课的录音）。文件定位复用
    `import_task_service.task_source_file`（受控目录校验，防越界），inline
    返回让浏览器直接播放。Starlette 0.37 的 FileResponse 不带 Range 支持，
    播放器拖进度条 / 按时间点 seek 都靠 `Range -> 206`，这里自己解析并按
    1MB 块流式回读。
    """
    user_id = _require_media_token(token)
    task = import_task_service.get_by_task_id(db, task_id)
    if task is None or not _media_task_visible(db, task, user_id):
        raise HTTPException(status_code=404, detail="文件不存在")

    # MinIO 存储：代理流式转发（Range 交给对象存储服务端切片，响应按块转发，
    # 大视频绝不整体进内存），本地磁盘 / 缓存副本走下方既有 Range 逻辑
    proxied = _proxy_object_storage(task, request)
    if proxied is not None:
        return proxied

    path: Optional[Path] = import_task_service.task_source_file(task)
    if path is None or not path.is_file():
        raise HTTPException(status_code=404, detail="原始文件不存在或已被清理")
    media_type = rag_chat_service.MIME_BY_SUFFIX.get(path.suffix.lower(), "application/octet-stream")

    size = path.stat().st_size
    range_value = request.headers.get("range", "").strip()
    span = _parse_range(range_value, size) if range_value else None

    if range_value and span is None:
        # 带了 Range 但解析不出来（多区间等）：按规范回退整个文件，比 416 更友好
        return FileResponse(
            path, media_type=media_type, headers={"Accept-Ranges": "bytes"}
        )

    if span is not None:
        start, end = span
        if start >= size:
            raise HTTPException(
                status_code=416,
                detail=f"请求区间越界：文件大小 {size} 字节",
                headers={"Content-Range": f"bytes */{size}"},
            )
        end = min(end, size - 1)
        length = end - start + 1

        def read_range() -> Iterator[bytes]:
            remaining = length
            with open(path, "rb") as handle:
                handle.seek(start)
                while remaining > 0:
                    piece = handle.read(min(RANGE_CHUNK_BYTES, remaining))
                    if not piece:
                        break
                    remaining -= len(piece)
                    yield piece

        return StreamingResponse(
            read_range(),
            status_code=206,
            media_type=media_type,
            headers={
                "Accept-Ranges": "bytes",
                "Content-Range": f"bytes {start}-{end}/{size}",
                "Content-Length": str(length),
            },
        )

    return FileResponse(
        path, media_type=media_type, headers={"Accept-Ranges": "bytes"}
    )


# 单次回读的块大小：1MB 足够让播放器边下边播，又不至于把内存占满
RANGE_CHUNK_BYTES = 1024 * 1024


def _parse_range(value: str, size: int) -> Optional[tuple[int, int]]:
    """解析单区间 `Range: bytes=start-end`。

    支持 `bytes=a-b` / `bytes=a-` / `bytes=-n`（末尾 n 字节）；多区间或格式
    非法返回 None（调用方回退 200 全量返回）。注意开区间 `bytes=a-` 即便起点
    越界（a >= 文件大小）也照常返回 `(a, size-1)`，越界交给调用方的 416 分支处理。
    """
    if not value.lower().startswith("bytes="):
        return None
    spec = value[6:].strip()
    if "," in spec:  # 多区间：不逐段拼 multipart，直接回退
        return None
    if "-" not in spec:
        return None
    first, _, last = spec.partition("-")
    first, last = first.strip(), last.strip()
    try:
        if first == "":  # bytes=-500：末尾 500 字节
            suffix = int(last)
            if suffix <= 0:
                return None
            return (max(0, size - suffix), size - 1)
        start = int(first)
        if start < 0:
            return None
        if last:
            end = int(last)
            if end < start:
                # 显式给了 end 却小于 start：这是格式非法，回退 200 全量
                return None
            return (start, end)
        # 开区间 bytes=a-：end 由文件大小决定，一律放行——哪怕 start 已经越过文件
        # 末尾（size-1 < start）也不在这里判非法。否则 bytes=999999999- 会被当成
        # 「解析失败」，调用方回退成 200 全量返回；正确语义应是交给调用方统一的
        # `start >= size -> 416` 判定（两个调用方都有这个分支）
        return (start, size - 1)
    except ValueError:
        return None


def _parse_sources(raw: Optional[str]) -> list[dict[str, Any]]:
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return []
    return [item for item in data if isinstance(item, dict)] if isinstance(data, list) else []


def _parse_doc_ids(raw: Optional[str]) -> Optional[list[str]]:
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, list):
        return None
    return [item for item in data if isinstance(item, str)]


def _conversation_out(conversation: Any) -> RagConversationOut:
    kb_name = conversation.kb_name_snapshot or (
        "全部知识库" if conversation.kb_id is None else f"知识库 #{conversation.kb_id}"
    )
    return RagConversationOut(
        id=conversation.id,
        title=conversation.title or "",
        kb_id=conversation.kb_id,
        kb_name=kb_name,
        turn_count=conversation.turn_count,
        last_message_at=conversation.last_message_at,
        created_at=conversation.created_at or datetime.now(),
        updated_at=conversation.updated_at or datetime.now(),
    )


def _message_out(message: Any) -> RagMessageOut:
    role = message.role if message.role in ("user", "assistant") else "assistant"
    return RagMessageOut(
        id=message.id,
        role=role,
        content=message.content or "",
        status=message.status,
        sources=_parse_sources(message.sources_json),
        error=message.error_message,
        elapsed_ms=message.elapsed_ms,
        created_at=message.created_at or datetime.now(),
    )


def _resolve_kb_scope(
    db: Session, ctx: Any, kb_id: Optional[int]
) -> tuple[Optional[int], str]:
    """校验知识库可见性并返回名称快照。"""
    if kb_id is None:
        return None, "全部知识库"
    from app.services import knowledge_service

    kb = knowledge_service.get_by_id(db, kb_id)
    if kb is None or not ctx.can_read_row(
        tenant_id=kb.tenant_id,
        visibility=kb.visibility,
        scope_id=kb.scope_id,
        owner_id=kb.owner_id,
    ):
        # 用 404 而不是 403：不泄露「这个知识库存在但你看不到」
        raise HTTPException(status_code=404, detail="知识库不存在")
    return kb.id, kb.name


def _resolve_models(
    db: Session, ctx: Any, model_id: Optional[int] = None
) -> tuple[Any, Any, Optional[str]]:
    """解析作答模型与改写模型；失败不在这里中断，交给流内按有无命中处理。"""
    try:
        answer = rag_chat_service.resolve_chat_llm(
            db, model_id=model_id, tenant_id=ctx.tenant_id
        )
        llm_error = None
    except Exception as exc:  # noqa: BLE001
        log.exception("RAG 作答模型解析失败")
        answer = None
        llm_error = str(exc)

    rewrite = None
    mode = str(settings.RAG_QUERY_REWRITE_MODE or "off").strip().lower()
    if mode != "off" and answer is not None:
        rewrite = answer
        model_id = settings.RAG_QUERY_REWRITE_MODEL_ID or None
        if model_id:
            try:
                rewrite = rag_chat_service.resolve_chat_llm(
                    db, model_id=model_id, tenant_id=ctx.tenant_id
                )
            except Exception:  # noqa: BLE001
                log.warning("专用改写模型不可用，回退作答模型", exc_info=True)
                rewrite = answer
    return answer, rewrite, llm_error


def _best_effort_write(callback: Any, *args: Any, **kwargs: Any) -> bool:
    """流内写库使用独立 Session；失败只记日志，不能打断已开始的 SSE。"""
    try:
        with SessionLocal() as session:
            callback(session, *args, **kwargs)
        return True
    except Exception:  # noqa: BLE001
        log.exception("RAG 会话落库失败")
        return False


def _stream_response(
    *,
    conversation: Any,
    user_message: Any,
    assistant_message: Any,
    history: list[Any],
    query: str,
    kb_id: Optional[int],
    doc_ids: Optional[list[str]],
    embedding_config: Any,
    answer_llm: Any,
    rewrite_llm: Any,
    llm_error: Optional[str],
    permission: str,
    top_k: Optional[int],
    preset_retrieval_query: Optional[str] = None,
    preset_rewrite_status: Optional[str] = None,
    restore_snapshot: Optional[dict[str, Any]] = None,
) -> StreamingResponse:
    started = time.monotonic()
    conversation_id = conversation.id
    user_message_id = user_message.id
    assistant_message_id = assistant_message.id

    from app.core.workflow_engine.executors.llm import chat_completion

    async def event_stream() -> AsyncIterator[str]:
        producer: Optional[asyncio.Task] = None
        queue: asyncio.Queue[str] = asyncio.Queue()
        answer_parts: list[str] = []
        source_payloads: list[dict[str, Any]] = []
        sources: list[Any] = []

        def elapsed_ms() -> int:
            return int((time.monotonic() - started) * 1000)

        def done_payload(status: str, **extra: Any) -> dict[str, Any]:
            payload = {
                "assistant_message_id": assistant_message_id,
                "status": status,
                "elapsed_ms": elapsed_ms(),
            }
            payload.update(extra)
            return payload

        try:
            yield _sse(
                "meta",
                {
                    "conversation_id": conversation_id,
                    "user_message_id": user_message_id,
                    "assistant_message_id": assistant_message_id,
                    "title": conversation.title or "",
                },
            )

            retrieval_query = preset_retrieval_query or query
            rewrite_status = preset_rewrite_status or "skipped"
            if (
                not preset_retrieval_query
                and rewrite_llm is not None
                and rag_chat_service.should_rewrite_query(query, history)
            ):
                rewritten = await rag_chat_service.rewrite_query(rewrite_llm, history, query)
                if rewritten:
                    retrieval_query = rewritten
                    rewrite_status = "success"
                else:
                    # 改写失败不能退化成单轮检索：带上最近一轮用户问题兜底
                    retrieval_query = rag_chat_service.fallback_retrieval_query(
                        history, query
                    )
                    rewrite_status = "fallback"
                _best_effort_write(
                    conv_service.save_retrieval_query,
                    user_message_id,
                    retrieval_query=retrieval_query,
                    rewrite_status=rewrite_status,
                )
            elif not preset_retrieval_query:
                _best_effort_write(
                    conv_service.save_retrieval_query,
                    user_message_id,
                    retrieval_query=query,
                    rewrite_status="skipped",
                )

            try:
                hits = await asyncio.to_thread(
                    rag_chat_service.retrieve_hits,
                    retrieval_query,
                    kb_id=kb_id,
                    task_ids=doc_ids,
                    top_k=top_k,
                    embedding_config=embedding_config,
                    permission=permission,
                )
            except Exception as exc:  # noqa: BLE001 - 检索失败转 error 事件
                log.exception("RAG 检索失败：kb_id=%s", kb_id)
                with SessionLocal() as detail_db:
                    detail = rag_chat_service.retrieval_failure_detail(
                        detail_db,
                        kb_id=kb_id,
                        embedding_config=embedding_config,
                        raw=f"{type(exc).__name__}: {exc}",
                    )
                if restore_snapshot is not None:
                    _best_effort_write(
                        conv_service.restore_assistant_snapshot,
                        assistant_message_id,
                        restore_snapshot,
                    )
                    fallback_status = (
                        restore_snapshot.get("status") or MESSAGE_STATUS_FAILED
                    )
                    error_text = "重新生成失败，已保留原回答"
                else:
                    _best_effort_write(
                        conv_service.finalize_assistant,
                        assistant_message_id,
                        content="",
                        status=MESSAGE_STATUS_FAILED,
                        sources=[],
                        cited_indices=[],
                        elapsed_ms=elapsed_ms(),
                        error_message="知识检索暂时不可用，请稍后再试",
                        model_name=getattr(answer_llm, "model", None),
                    )
                    fallback_status = MESSAGE_STATUS_FAILED
                    error_text = "知识检索暂时不可用，请稍后再试"
                yield _sse(
                    "sources",
                    {"sources": [], "retrieved": 0, "elapsed_ms": elapsed_ms()},
                )
                yield _sse(
                    "error",
                    {
                        "message": error_text,
                        "detail": detail,
                        "assistant_message_id": assistant_message_id,
                    },
                )
                yield _sse("done", done_payload(fallback_status, error=True))
                return

            # 父子检索：命中子块后补父块正文（整表 / 所在小节）给大模型。
            # 读库失败只降级为子块上下文，不能打断已经开始的回答
            try:
                with SessionLocal() as parent_session:
                    rag_chat_service.attach_parent_context(parent_session, hits)
            except Exception:  # noqa: BLE001
                log.warning("RAG 父块上下文读取失败，降级为子块", exc_info=True)
            sources = [rag_chat_service.hit_to_source(hit) for hit in hits]
            source_payloads = [source.to_dict() for source in sources]
            if source_payloads:
                _best_effort_write(
                    conv_service.save_sources, assistant_message_id, source_payloads
                )
            yield _sse(
                "sources",
                {
                    "sources": source_payloads,
                    "retrieved": len(source_payloads),
                    "elapsed_ms": elapsed_ms(),
                },
            )

            if not sources:
                for piece in _typewriter(rag_chat_service.NO_SOURCE_REPLY):
                    answer_parts.append(piece)
                    yield _sse("message", {"delta": piece})
                    await asyncio.sleep(0.015)
                answer = "".join(answer_parts)
                _best_effort_write(
                    conv_service.finalize_assistant,
                    assistant_message_id,
                    content=answer,
                    status=MESSAGE_STATUS_EMPTY,
                    sources=[],
                    cited_indices=[],
                    elapsed_ms=elapsed_ms(),
                    model_name=getattr(answer_llm, "model", None),
                )
                yield _sse(
                    "done",
                    done_payload(MESSAGE_STATUS_EMPTY, empty=True, answer_chars=len(answer)),
                )
                return

            if llm_error is not None or answer_llm is None:
                message = llm_error or "作答模型不可用"
                if restore_snapshot is not None:
                    _best_effort_write(
                        conv_service.restore_assistant_snapshot,
                        assistant_message_id,
                        restore_snapshot,
                    )
                    fallback_status = (
                        restore_snapshot.get("status") or MESSAGE_STATUS_FAILED
                    )
                    message = "重新生成失败，已保留原回答"
                else:
                    _best_effort_write(
                        conv_service.finalize_assistant,
                        assistant_message_id,
                        content="",
                        status=MESSAGE_STATUS_FAILED,
                        sources=source_payloads,
                        cited_indices=[],
                        elapsed_ms=elapsed_ms(),
                        error_message=message,
                    )
                    fallback_status = MESSAGE_STATUS_FAILED
                yield _sse(
                    "error",
                    {
                        "message": message,
                        "assistant_message_id": assistant_message_id,
                    },
                )
                yield _sse("done", done_payload(fallback_status, error=True))
                return

            messages = rag_chat_service.build_llm_messages(query, sources, history)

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
                    answer_parts.append(delta)
                    yield _sse("message", {"delta": delta})

            answer, usage, finish_reason = await producer
            producer = None
            cited_indices = rag_chat_service.extract_citation_ids(answer, len(sources))
            _best_effort_write(
                conv_service.finalize_assistant,
                assistant_message_id,
                content=answer,
                status=MESSAGE_STATUS_COMPLETED,
                sources=source_payloads,
                cited_indices=cited_indices,
                prompt_tokens=usage.prompt_tokens,
                completion_tokens=usage.completion_tokens,
                elapsed_ms=elapsed_ms(),
                finish_reason=finish_reason,
                model_name=getattr(answer_llm, "model", None),
            )
            yield _sse(
                "done",
                done_payload(
                    MESSAGE_STATUS_COMPLETED,
                    answer_chars=len(answer),
                    finish_reason=finish_reason,
                    usage={
                        "prompt_tokens": usage.prompt_tokens,
                        "completion_tokens": usage.completion_tokens,
                    },
                ),
            )
        except asyncio.CancelledError:
            # 客户端「停止生成」断开连接：取消上游并保存已生成的部分内容
            if producer is not None and not producer.done():
                producer.cancel()
            content = "".join(answer_parts)
            if restore_snapshot is not None and not content:
                _best_effort_write(
                    conv_service.restore_assistant_snapshot,
                    assistant_message_id,
                    restore_snapshot,
                )
            else:
                _best_effort_write(
                    conv_service.finalize_assistant,
                    assistant_message_id,
                    content=content,
                    status=MESSAGE_STATUS_STOPPED,
                    sources=source_payloads,
                    cited_indices=rag_chat_service.extract_citation_ids(
                        content, len(sources)
                    ),
                    elapsed_ms=elapsed_ms(),
                    model_name=getattr(answer_llm, "model", None),
                )
            raise
        except Exception as exc:  # noqa: BLE001 - 流内任何异常都降级成 error 事件
            log.exception("RAG 流式回答中断")
            content = "".join(answer_parts)
            if restore_snapshot is not None and not content:
                _best_effort_write(
                    conv_service.restore_assistant_snapshot,
                    assistant_message_id,
                    restore_snapshot,
                )
            else:
                _best_effort_write(
                    conv_service.finalize_assistant,
                    assistant_message_id,
                    content=content,
                    status=MESSAGE_STATUS_FAILED,
                    sources=source_payloads,
                    cited_indices=rag_chat_service.extract_citation_ids(
                        content, len(sources)
                    ),
                    elapsed_ms=elapsed_ms(),
                    error_message="回答生成中断，请重试",
                    model_name=getattr(answer_llm, "model", None),
                )
            yield _sse(
                "error",
                {
                    "message": "回答生成中断，请重试",
                    "detail": str(exc),
                    "assistant_message_id": assistant_message_id,
                },
            )
            yield _sse("done", done_payload(MESSAGE_STATUS_FAILED, error=True))
        finally:
            if producer is not None and not producer.done():
                producer.cancel()

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


def _http_for_conversation_error(exc: Exception) -> HTTPException:
    if isinstance(exc, conv_service.DuplicateTurn):
        return HTTPException(status_code=409, detail="该消息已提交，请刷新会话")
    if isinstance(exc, conv_service.RagConversationError):
        return HTTPException(status_code=exc.status_code, detail=str(exc))
    return HTTPException(status_code=400, detail="会话操作失败")


def _prepare_scope(
    db: Session,
    ctx: Any,
    body: RagStreamRequest,
) -> tuple[Optional[int], Optional[list[str]], str]:
    """流开始前确定会话范围；新会话允许多种幂等重试形态。"""
    if body.conversation_id is not None:
        conversation = conv_service.get_owned_conversation(db, body.conversation_id, ctx)
        if conversation is None:
            raise HTTPException(status_code=404, detail="会话不存在")
        kb_id = conversation.kb_id
        doc_ids = _parse_doc_ids(conversation.doc_ids_json)
        if body.kb_id is not None and body.kb_id != kb_id:
            raise HTTPException(status_code=400, detail="会话的知识库范围不匹配，请新开会话")
        if body.doc_ids is not None and body.doc_ids != doc_ids:
            raise HTTPException(status_code=400, detail="会话的文档范围不匹配，请新开会话")
    else:
        existing = (
            conv_service.find_by_client_id(db, body.client_conversation_id, ctx)
            if body.client_conversation_id
            else None
        )
        if existing is not None:
            if existing.is_deleted:
                raise HTTPException(status_code=409, detail="会话已删除，请新开会话")
            kb_id = existing.kb_id
            doc_ids = _parse_doc_ids(existing.doc_ids_json)
            if body.kb_id is not None and body.kb_id != kb_id:
                raise HTTPException(status_code=400, detail="会话的知识库范围不匹配，请新开会话")
            if body.doc_ids is not None and body.doc_ids != doc_ids:
                raise HTTPException(status_code=400, detail="会话的文档范围不匹配，请新开会话")
        else:
            kb_id = body.kb_id
            doc_ids = body.doc_ids
    _, kb_name = _resolve_kb_scope(db, ctx, kb_id)
    return kb_id, doc_ids, kb_name


@router.post(
    "/conversations/stream",
    summary="发送 RAG 消息（SSE；首条消息创建会话）",
)
async def rag_chat_stream(
    body: RagStreamRequest,
    db: Annotated[Session, Depends(get_db)],
    ctx: PermissionDep,
) -> StreamingResponse:
    """校验范围 -> 幂等建会话/落用户消息 -> 检索 -> SSE 流式回答 -> 落最终状态。"""
    kb_id, doc_ids, kb_name = _prepare_scope(db, ctx, body)
    embedding_config = rag_chat_service.resolve_kb_embedding(
        db, kb_id, tenant_id=ctx.tenant_id
    )
    answer_llm, rewrite_llm, llm_error = _resolve_models(db, ctx, body.model_id)
    permission = ctx.milvus_prefilter()

    try:
        prepared = conv_service.prepare_turn(
            db,
            ctx,
            conversation_id=body.conversation_id,
            client_conversation_id=body.client_conversation_id,
            kb_id=kb_id,
            kb_name=kb_name,
            doc_ids=doc_ids,
            query=body.query,
            client_message_id=body.client_message_id,
        )
    except Exception as exc:  # noqa: BLE001
        raise _http_for_conversation_error(exc) from exc

    return _stream_response(
        conversation=prepared.conversation,
        user_message=prepared.user_message,
        assistant_message=prepared.assistant_message,
        history=prepared.history,
        query=body.query,
        kb_id=kb_id,
        doc_ids=doc_ids,
        embedding_config=embedding_config,
        answer_llm=answer_llm,
        rewrite_llm=rewrite_llm,
        llm_error=llm_error,
        permission=permission,
        top_k=body.top_k,
    )


@router.post(
    "/conversations/{conversation_id}/messages/{assistant_message_id}/regenerate",
    summary="重新生成最后一条回答（SSE）",
)
async def rag_chat_regenerate(
    conversation_id: int,
    assistant_message_id: int,
    db: Annotated[Session, Depends(get_db)],
    ctx: PermissionDep,
) -> StreamingResponse:
    conversation = conv_service.get_owned_conversation(db, conversation_id, ctx)
    if conversation is None:
        raise HTTPException(status_code=404, detail="会话不存在")
    kb_id = conversation.kb_id
    doc_ids = _parse_doc_ids(conversation.doc_ids_json)
    _resolve_kb_scope(db, ctx, kb_id)
    embedding_config = rag_chat_service.resolve_kb_embedding(
        db, kb_id, tenant_id=ctx.tenant_id
    )
    answer_llm, rewrite_llm, llm_error = _resolve_models(db, ctx)
    permission = ctx.milvus_prefilter()

    try:
        plan = conv_service.prepare_regenerate(
            db, ctx, conversation_id=conversation_id, assistant_message_id=assistant_message_id
        )
    except Exception as exc:  # noqa: BLE001
        raise _http_for_conversation_error(exc) from exc

    return _stream_response(
        conversation=plan.conversation,
        user_message=plan.user_message,
        assistant_message=plan.assistant_message,
        history=plan.history,
        query=plan.user_message.content,
        kb_id=kb_id,
        doc_ids=doc_ids,
        embedding_config=embedding_config,
        answer_llm=answer_llm,
        rewrite_llm=rewrite_llm,
        llm_error=llm_error,
        permission=permission,
        top_k=None,
        preset_retrieval_query=plan.user_message.retrieval_query,
        preset_rewrite_status=plan.user_message.rewrite_status,
        restore_snapshot=plan.snapshot,
    )


@router.get(
    "/conversations",
    summary="当前用户的 RAG 会话列表",
)
def list_rag_conversations(
    db: Annotated[Session, Depends(get_db)],
    ctx: PermissionDep,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
) -> Page[RagConversationOut]:
    rows, total = conv_service.list_conversations(db, ctx, page=page, page_size=page_size)
    return Page[RagConversationOut](
        items=[_conversation_out(row) for row in rows],
        total=total,
        page=page,
        size=page_size,
    )


@router.get(
    "/conversations/{conversation_id}",
    summary="RAG 会话详情",
)
def get_rag_conversation(
    conversation_id: int,
    db: Annotated[Session, Depends(get_db)],
    ctx: PermissionDep,
) -> RagConversationOut:
    conversation = conv_service.get_owned_conversation(db, conversation_id, ctx)
    if conversation is None:
        raise HTTPException(status_code=404, detail="会话不存在")
    conv_service.reconcile_stale_streams(db, conversation_id)
    db.refresh(conversation)
    return _conversation_out(conversation)


@router.post(
    "/conversations/{conversation_id}/stop",
    summary="停止当前生成",
)
def stop_rag_conversation(
    conversation_id: int,
    db: Annotated[Session, Depends(get_db)],
    ctx: PermissionDep,
) -> dict:
    conversation = conv_service.get_owned_conversation(db, conversation_id, ctx)
    if conversation is None:
        raise HTTPException(status_code=404, detail="会话不存在")
    stopped = conv_service.stop_active_streams(db, conversation)
    return {"conversation_id": conversation_id, "stopped": stopped}


@router.patch(
    "/conversations/{conversation_id}",
    summary="会话重命名",
)
def rename_rag_conversation(
    conversation_id: int,
    body: RagConversationUpdate,
    db: Annotated[Session, Depends(get_db)],
    ctx: PermissionDep,
) -> RagConversationOut:
    conversation = conv_service.get_owned_conversation(db, conversation_id, ctx)
    if conversation is None:
        raise HTTPException(status_code=404, detail="会话不存在")
    conversation = conv_service.rename_conversation(db, conversation, body.title)
    return _conversation_out(conversation)


@router.delete(
    "/conversations/{conversation_id}",
    status_code=204,
    summary="删除会话",
)
def delete_rag_conversation(
    conversation_id: int,
    db: Annotated[Session, Depends(get_db)],
    ctx: PermissionDep,
) -> Response:
    conversation = conv_service.get_owned_conversation(db, conversation_id, ctx)
    if conversation is None:
        raise HTTPException(status_code=404, detail="会话不存在")
    try:
        conv_service.delete_conversation(db, conversation)
    except Exception as exc:  # noqa: BLE001
        raise _http_for_conversation_error(exc) from exc
    return Response(status_code=204)


@router.get(
    "/conversations/{conversation_id}/messages",
    summary="会话消息（游标分页）",
)
def list_rag_messages(
    conversation_id: int,
    db: Annotated[Session, Depends(get_db)],
    ctx: PermissionDep,
    before_id: Optional[int] = Query(default=None, ge=1),
    limit: int = Query(default=50, ge=1, le=100),
) -> RagMessagePage:
    conversation = conv_service.get_owned_conversation(db, conversation_id, ctx)
    if conversation is None:
        raise HTTPException(status_code=404, detail="会话不存在")
    conv_service.reconcile_stale_streams(db, conversation_id)
    rows, has_more, next_before_id = conv_service.list_messages(
        db, conversation_id, before_id=before_id, limit=limit
    )
    return RagMessagePage(
        items=[_message_out(row) for row in rows],
        has_more=has_more,
        next_before_id=next_before_id,
    )


def _typewriter(text: str, chunk_size: int = 8) -> list[str]:
    """把兜底话术切成小块，推送节奏与真实流式输出一致。"""
    return [text[i : i + chunk_size] for i in range(0, len(text), chunk_size)]
