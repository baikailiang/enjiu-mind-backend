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
from datetime import timedelta
from pathlib import Path
from typing import Annotated, Any, AsyncIterator, Iterator, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse, Response, StreamingResponse
from sqlalchemy.orm import Session

from app.api.deps import PermissionDep, get_current_active_user, get_db
from app.core.config import settings
from app.core.security import create_access_token, decode_access_token
from app.models.user import User
from app.schemas.chat import RagChatStreamRequest
from app.services import import_task_service, rag_chat_service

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


@router.post(
    "/rag/stream",
    summary="多模态 RAG 流式问答（SSE）",
)
async def rag_chat_stream(
    body: RagChatStreamRequest,
    request: Request,
    db: Annotated[Session, Depends(get_db)],
    user: Annotated[User, Depends(get_current_active_user)],
    ctx: PermissionDep,
) -> StreamingResponse:
    """检索 -> SSE 推引用源 -> 流式推回答增量 -> 结束统计。

    所有 DB 读取都在进入流之前完成（依赖的 Session 生命周期到不了流内部）：
    解析知识库向量模型、检索、解析作答模型。流里只剩 LLM 的网络往返。
    """
    started = time.monotonic()

    # kb_id 可见性校验必须在**进入流之前**完成：流一旦开始就只能走 SSE error 事件，
    # 回不了 HTTP 404。这里直接对 kb 行做钥匙包判定，而不是把安全全押在 Milvus
    # 前置过滤上——旧 schema 集合曾会 fail-open（见 milvus_client），过滤可能形同虚设。
    if body.kb_id is not None:
        from app.services import knowledge_service

        kb = knowledge_service.get_by_id(db, body.kb_id)
        if kb is None or not ctx.can_read_row(
            tenant_id=kb.tenant_id,
            visibility=kb.visibility,
            scope_id=kb.scope_id,
            owner_id=kb.owner_id,
        ):
            # 用 404 而不是 403：不泄露「这个 kb 存在但你看不到」
            raise HTTPException(status_code=404, detail="知识库不存在")

    # ── 检索与引用源组装（线程池里跑，Milvus/向量服务都是同步客户端）──
    embedding_config = rag_chat_service.resolve_kb_embedding(
        db, body.kb_id, tenant_id=ctx.tenant_id
    )
    retrieval_error: Optional[str] = None
    hits: list[dict[str, Any]] = []
    try:
        # 租户前置过滤（Pre-filtering）：相似度计算前就把无权数据剪掉
        hits = await asyncio.to_thread(
            rag_chat_service.retrieve_hits,
            body.query,
            kb_id=body.kb_id,
            task_ids=body.doc_ids,
            top_k=body.top_k,
            embedding_config=embedding_config,
            permission=ctx.milvus_prefilter(),
        )
    except Exception as exc:  # noqa: BLE001 - 检索失败转 error 事件，不让连接挂掉
        log.exception("RAG 检索失败：kb_id=%s", body.kb_id)
        # 只报一句「向量化服务不可达」用户无法定位，这里补上库名/模型名/地址与出路
        retrieval_error = rag_chat_service.retrieval_failure_detail(
            db,
            kb_id=body.kb_id,
            embedding_config=embedding_config,
            raw=f"{type(exc).__name__}: {exc}",
        )

    sources = [rag_chat_service.hit_to_source(hit) for hit in hits]
    source_payloads = [source.to_dict() for source in sources]

    # ── 作答模型解析（同样在流外；失败转 error 事件）──
    llm_config: Any = None
    llm_error: Optional[str] = None
    if retrieval_error is None and sources:
        try:
            llm_config = rag_chat_service.resolve_chat_llm(db, tenant_id=ctx.tenant_id)
        except Exception as exc:  # noqa: BLE001
            log.exception("RAG 作答模型解析失败")
            llm_error = str(exc)

    messages: list[dict[str, str]] = []
    if llm_config is not None:
        history = [item.model_dump() for item in body.history] if body.history else None
        messages = rag_chat_service.build_llm_messages(body.query, sources, history)

    from app.core.workflow_engine.executors.llm import chat_completion

    async def event_stream() -> AsyncIterator[str]:
        producer: Optional[asyncio.Task] = None
        queue: asyncio.Queue[str] = asyncio.Queue()
        try:
            # 事件一：引用源元数据永远先于文字
            yield _sse(
                "sources",
                {
                    "sources": source_payloads,
                    "retrieved": len(source_payloads),
                    "elapsed_ms": int((time.monotonic() - started) * 1000),
                },
            )

            if retrieval_error is not None:
                yield _sse(
                    "error",
                    {
                        "message": "知识检索暂时不可用，请稍后再试",
                        "detail": retrieval_error,
                    },
                )
                yield _sse("done", {"elapsed_ms": int((time.monotonic() - started) * 1000), "error": True})
                return

            if not sources:
                # 无命中兜底：不带着空资料去问大模型（那只会得到幻觉），
                # 直接把固定话术按打字机节奏推完
                for piece in _typewriter(rag_chat_service.NO_SOURCE_REPLY):
                    yield _sse("message", {"delta": piece})
                    await asyncio.sleep(0.015)
                yield _sse(
                    "done",
                    {"elapsed_ms": int((time.monotonic() - started) * 1000), "empty": True},
                )
                return

            if llm_error is not None or llm_config is None:
                yield _sse("error", {"message": llm_error or "作答模型不可用"})
                yield _sse("done", {"elapsed_ms": int((time.monotonic() - started) * 1000), "error": True})
                return

            # 事件二：LLM 流式增量。chat_completion 的 emit_delta 是同步回调，
            # 用无界队列桥接到这个异步生成器
            def emit(delta: str) -> None:
                queue.put_nowait(delta)

            producer = asyncio.create_task(
                chat_completion(
                    llm_config,
                    messages,
                    temperature=0.3,
                    max_tokens=settings.RAG_MAX_TOKENS,
                    timeout=float(settings.RAG_TIMEOUT),
                    stream=True,
                    emit_delta=emit,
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
                    yield _sse("message", {"delta": delta})

            answer, usage, finish_reason = await producer
            producer = None
            yield _sse(
                "done",
                {
                    "elapsed_ms": int((time.monotonic() - started) * 1000),
                    "answer_chars": len(answer),
                    "finish_reason": finish_reason,
                    "usage": {
                        "prompt_tokens": usage.prompt_tokens,
                        "completion_tokens": usage.completion_tokens,
                    },
                },
            )
        except asyncio.CancelledError:
            # 客户端点了「停止生成」断开连接：取消上游 LLM 请求，静默收尾
            raise
        except Exception as exc:  # noqa: BLE001 - 流内任何异常都降级成 error 事件
            log.exception("RAG 流式回答中断")
            yield _sse("error", {"message": "回答生成中断，请重试", "detail": str(exc)})
            yield _sse("done", {"elapsed_ms": int((time.monotonic() - started) * 1000), "error": True})
        finally:
            if producer is not None and not producer.done():
                producer.cancel()

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


def _typewriter(text: str, chunk_size: int = 8) -> list[str]:
    """把兜底话术切成小块，推送节奏与真实流式输出一致。"""
    return [text[i : i + chunk_size] for i in range(0, len(text), chunk_size)]
