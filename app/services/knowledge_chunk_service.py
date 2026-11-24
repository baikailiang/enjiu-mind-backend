"""知识分块管理：列表、编辑、启停、删除、新增。

MySQL 的 knowledge_chunks 是分块主数据；Milvus 只保存「当前启用」的向量。
文档/图片可编辑，音视频分块只读（它们带时间轴，属于二期能力）。
"""
from __future__ import annotations

import json
from typing import Optional

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app.models.import_task import TASK_TYPE_REINDEX, KnowledgeImportTask
from app.models.knowledge_chunk import (
    CHUNK_SOURCE_AUTO,
    CHUNK_SOURCE_MANUAL,
    KnowledgeChunk,
)
from app.services import ai_model_service, embedding_client, embedding_router, milvus_client
from app.services.document_indexer import resolve_media_type

EDITABLE_MEDIA_TYPES = frozenset({"document", "image"})
CHUNK_SOURCES = frozenset({CHUNK_SOURCE_AUTO, CHUNK_SOURCE_MANUAL})


class ChunkError(Exception):
    """分块操作的可读错误；端点转成对应 HTTP 状态。"""

    def __init__(self, message: str, *, code: str = "CHUNK_ERROR", status: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.status = status


def _task_media_type(task: KnowledgeImportTask) -> str:
    return resolve_media_type(task.filename)


def is_editable(task: KnowledgeImportTask) -> bool:
    if getattr(task, "task_type", "") == TASK_TYPE_REINDEX:
        return False
    return _task_media_type(task) in EDITABLE_MEDIA_TYPES


def read_only_reason(task: KnowledgeImportTask) -> Optional[str]:
    if getattr(task, "task_type", "") == TASK_TYPE_REINDEX:
        return "重建任务不管理切片，请打开原始导入任务"
    if _task_media_type(task) not in EDITABLE_MEDIA_TYPES:
        return "音视频切片只读"
    return None


def _require_editable(task: KnowledgeImportTask) -> None:
    if not is_editable(task):
        raise ChunkError(
            "音视频切片只读；目前只支持编辑文档和图片的切片",
            code="CHUNK_READONLY",
            status=409,
        )


def _validate_content(content: str) -> str:
    text = (content or "").strip()
    if not text:
        raise ChunkError("切片正文不能为空", code="CHUNK_EMPTY")
    if len(text.encode("utf-8")) > milvus_client.TEXT_MAX_LENGTH:
        raise ChunkError(
            f"切片正文超过上限（{milvus_client.TEXT_MAX_LENGTH} 字节 UTF-8）",
            code="CHUNK_TOO_LARGE",
        )
    return text


def _embedding(db: Session, task: KnowledgeImportTask):
    model = ai_model_service.resolve_kb_embedding_model(db, task.kb_id)
    if model is None:
        raise ChunkError(
            "该知识库没有可用的向量模型，请先在模型中心配置",
            code="CHUNK_EMBEDDING_NOT_READY",
            status=503,
        )
    config = embedding_client.config_from_model(model)
    if not (embedding_client.is_configured(config) and milvus_client.is_configured()):
        raise ChunkError(
            "向量化链路未就绪（向量模型或向量库未配置）",
            code="CHUNK_EMBEDDING_NOT_READY",
            status=503,
        )
    return model, config


def _permission(db: Session, task: KnowledgeImportTask) -> dict:
    # 复用导入链路的权限标签口径，避免分块和原文出现不同的可见范围。
    from app.services.import_task_service import _task_chunk_permission

    return _task_chunk_permission(db, task)


def _embed_one(text: str, config) -> list[float]:
    try:
        vectors = embedding_router.embed_texts([text], config)
    except Exception as exc:  # noqa: BLE001 - 向量服务异常转成可读的业务错误
        raise ChunkError(
            "向量生成失败，请检查向量模型配置后重试",
            code="CHUNK_EMBEDDING_FAILED",
            status=502,
        ) from exc
    if len(vectors) != 1:
        raise ChunkError("向量化返回条数异常，请重试", code="CHUNK_EMBEDDING_FAILED", status=502)
    return vectors[0]


def _build_row(
    *,
    task: KnowledgeImportTask,
    chunk_index: int,
    content: str,
    section: Optional[str],
    db: Session,
) -> dict:
    media_type = _task_media_type(task)
    row = milvus_client.build_row(
        kb_id=task.kb_id,
        task_id=task.task_id,
        filename=task.filename,
        media_type=media_type,
        content_kind="ocr" if media_type == "image" else "text",
        chunk_index=chunk_index,
        start_ms=0,
        end_ms=0,
        text=content,
        section=section or "",
        **_permission(db, task),
    )
    return row


def _insert_vector(db: Session, task: KnowledgeImportTask, row: dict, config) -> tuple[int, str, int]:
    row["vector"] = _embed_one(row["text"], config)
    try:
        ids = milvus_client.insert_rows_with_ids([row])
    except Exception as exc:  # noqa: BLE001 - 向量库异常转成可读的业务错误
        raise ChunkError(
            "向量写入失败，请检查向量库后重试",
            code="CHUNK_INSERT_FAILED",
            status=502,
        ) from exc
    if not ids:
        raise ChunkError("向量写入失败，请重试", code="CHUNK_INSERT_FAILED", status=502)
    model = ai_model_service.resolve_kb_embedding_model(db, task.kb_id)
    return int(ids[0]), milvus_client.collection_name_for(len(row["vector"])), int(model.id) if model else 0


def _delete_vector(chunk: KnowledgeChunk) -> None:
    if chunk.milvus_id is not None:
        try:
            milvus_client.delete_by_ids(chunk.milvus_collection, [int(chunk.milvus_id)])
        except Exception as exc:  # noqa: BLE001 - 向量清理失败要如实反馈给用户
            raise ChunkError(
                "向量清理失败，请稍后重试",
                code="CHUNK_VECTOR_DELETE_FAILED",
                status=502,
            ) from exc


def _update_task_counts(db: Session, task: KnowledgeImportTask) -> None:
    # 视频的 chunk_count 口径是「转写分块」，画面描述只计入 vector_count；
    # 文档/音频没有 visual 行，两个数量分别等于分块总数和启用向量数。
    total = int(
        db.scalar(
            select(func.count()).select_from(KnowledgeChunk).where(
                KnowledgeChunk.task_id == task.task_id,
                KnowledgeChunk.content_kind != "visual",
            )
        )
        or 0
    )
    vectors = int(
        db.scalar(
            select(func.count()).select_from(KnowledgeChunk).where(
                KnowledgeChunk.task_id == task.task_id,
                KnowledgeChunk.enabled.is_(True),
                KnowledgeChunk.milvus_id.is_not(None),
            )
        )
        or 0
    )
    try:
        data = json.loads(task.result_json or "{}")
    except (TypeError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    data["chunk_count"] = total
    data["vector_count"] = vectors
    task.result_json = json.dumps(data, ensure_ascii=False)


def refresh_task_counts(db: Session, task: KnowledgeImportTask) -> None:
    """按分块表重算任务结果里的分块/向量数量（不 commit）。"""
    _update_task_counts(db, task)
    db.flush()


def replace_auto_chunks(
    db: Session,
    *,
    task_id: str,
    rows: list[dict],
    vector_ids: list[int],
    collection: Optional[str],
    embedding_model_id: Optional[int],
) -> None:
    """导入/重建完成后替换该任务的全部分块记录（不 commit，由调用方统一提交）。"""
    db.execute(delete(KnowledgeChunk).where(KnowledgeChunk.task_id == task_id))
    for row, milvus_id in zip(rows, vector_ids):
        db.add(
            KnowledgeChunk(
                tenant_id=row.get("tenant_id"),
                kb_id=int(row.get("kb_id") or 0),
                task_id=task_id,
                chunk_index=int(row.get("chunk_index") or 0),
                media_type=str(row.get("media_type") or "document"),
                content_kind=str(row.get("content_kind") or "text"),
                section=row.get("section") or None,
                content=str(row.get("text") or ""),
                parent_content=row.get("parent_content") or None,
                start_ms=int(row.get("start_ms") or 0),
                end_ms=int(row.get("end_ms") or 0),
                speakers=str(row.get("speakers") or ""),
                enabled=True,
                source=CHUNK_SOURCE_AUTO,
                milvus_id=int(milvus_id) if milvus_id is not None else None,
                milvus_collection=collection,
                embedding_model_id=embedding_model_id,
            )
        )


def delete_chunks_for_task(db: Session, task_id: str) -> None:
    db.execute(delete(KnowledgeChunk).where(KnowledgeChunk.task_id == task_id))


def list_chunks(
    db: Session,
    *,
    task: KnowledgeImportTask,
    page: int = 1,
    page_size: int = 20,
    keyword: str = "",
    enabled: Optional[bool] = None,
    source: Optional[str] = None,
) -> tuple[list[KnowledgeChunk], int]:
    conditions = [KnowledgeChunk.task_id == task.task_id]
    if keyword.strip():
        conditions.append(KnowledgeChunk.content.contains(keyword.strip()))
    if enabled is not None:
        conditions.append(KnowledgeChunk.enabled.is_(enabled))
    if source in CHUNK_SOURCES:
        conditions.append(KnowledgeChunk.source == source)
    total = int(
        db.scalar(select(func.count()).select_from(KnowledgeChunk).where(*conditions)) or 0
    )
    items = list(
        db.scalars(
            select(KnowledgeChunk)
            .where(*conditions)
            .order_by(KnowledgeChunk.chunk_index.asc(), KnowledgeChunk.id.asc())
            .offset(max(0, (page - 1) * page_size))
            .limit(page_size)
        ).all()
    )
    return items, total


def get_chunk(db: Session, task: KnowledgeImportTask, chunk_id: int) -> KnowledgeChunk:
    chunk = db.get(KnowledgeChunk, chunk_id)
    if chunk is None or chunk.task_id != task.task_id:
        raise ChunkError("切片不存在", code="CHUNK_NOT_FOUND", status=404)
    return chunk


def get_chunk_by_index(
    db: Session, task: KnowledgeImportTask, chunk_index: int
) -> KnowledgeChunk:
    """按切片序号取完整分块。

    引用溯源用：来源 payload 只带预览，用户点「查看完整切片」时按序号回读。
    已停用的切片也允许读——它可能是历史回答引用过的证据，只是不再参与检索。
    """
    chunk = db.scalar(
        select(KnowledgeChunk).where(
            KnowledgeChunk.task_id == task.task_id,
            KnowledgeChunk.chunk_index == chunk_index,
        )
    )
    if chunk is None:
        raise ChunkError("切片不存在", code="CHUNK_NOT_FOUND", status=404)
    return chunk


def create_chunk(
    db: Session,
    *,
    task: KnowledgeImportTask,
    content: str,
    section: Optional[str] = None,
) -> KnowledgeChunk:
    _require_editable(task)
    text = _validate_content(content)
    model, config = _embedding(db, task)
    next_index = int(
        db.scalar(
            select(func.max(KnowledgeChunk.chunk_index)).where(
                KnowledgeChunk.task_id == task.task_id
            )
        )
        or -1
    ) + 1
    row = _build_row(
        task=task, chunk_index=next_index, content=text, section=section, db=db
    )
    milvus_id, collection, model_id = _insert_vector(db, task, row, config)
    chunk = KnowledgeChunk(
        tenant_id=task.tenant_id,
        kb_id=task.kb_id,
        task_id=task.task_id,
        chunk_index=next_index,
        media_type=row["media_type"],
        content_kind=row["content_kind"],
        section=(section or "").strip() or None,
        content=text,
        enabled=True,
        source=CHUNK_SOURCE_MANUAL,
        milvus_id=milvus_id,
        milvus_collection=collection,
        embedding_model_id=model_id or model.id,
    )
    db.add(chunk)
    db.flush()
    _update_task_counts(db, task)
    db.commit()
    db.refresh(chunk)
    return chunk


def update_chunk(
    db: Session,
    *,
    task: KnowledgeImportTask,
    chunk: KnowledgeChunk,
    content: Optional[str] = None,
    enabled: Optional[bool] = None,
    expected_version: Optional[int] = None,
) -> KnowledgeChunk:
    _require_editable(task)
    if expected_version is not None and chunk.version != expected_version:
        raise ChunkError(
            "该切片已被其他人更新，请刷新后重试",
            code="CHUNK_VERSION_CONFLICT",
            status=409,
        )

    new_content = None
    if content is not None:
        new_content = _validate_content(content)
    content_changed = new_content is not None and new_content != chunk.content

    old_id, old_collection = chunk.milvus_id, chunk.milvus_collection
    new_id: Optional[int] = old_id
    new_collection: Optional[str] = old_collection
    new_model_id: Optional[int] = chunk.embedding_model_id

    # 目标状态：先决定最终是否应该有向量，再执行插入/删除。
    will_enable = chunk.enabled if enabled is None else enabled
    needs_vector = will_enable and (content_changed or not chunk.milvus_id)

    if needs_vector:
        model, config = _embedding(db, task)
        text = new_content if new_content is not None else chunk.content
        row = _build_row(
            task=task,
            chunk_index=chunk.chunk_index,
            content=text,
            section=chunk.section,
            db=db,
        )
        new_id, new_collection, new_model_id = _insert_vector(db, task, row, config)
    elif not will_enable and old_id is not None:
        _delete_vector(chunk)
        new_id, new_collection = None, None

    if content_changed and new_content is not None:
        chunk.content = new_content
    if enabled is not None:
        chunk.enabled = enabled
    chunk.milvus_id = new_id
    chunk.milvus_collection = new_collection
    chunk.embedding_model_id = new_model_id
    chunk.version += 1

    # 旧向量最后删：插入失败时旧内容仍然可检索，不把用户数据弄丢。
    if content_changed and old_id is not None and old_id != new_id:
        try:
            milvus_client.delete_by_ids(old_collection, [int(old_id)])
        except Exception:  # noqa: BLE001 - 旧向量清理失败只留下冗余，不影响新内容
            pass

    db.flush()
    _update_task_counts(db, task)
    db.commit()
    db.refresh(chunk)
    return chunk


def delete_chunk(db: Session, *, task: KnowledgeImportTask, chunk: KnowledgeChunk) -> None:
    _require_editable(task)
    if chunk.milvus_id is not None:
        _delete_vector(chunk)
    db.delete(chunk)
    db.flush()
    _update_task_counts(db, task)
    db.commit()
