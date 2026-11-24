"""
知识库管理接口。
"""
import asyncio
import hashlib
import json
import logging
import shutil
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any, AsyncIterator, BinaryIO, Optional

from pydantic import BaseModel, ConfigDict, Field

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    Query,
    UploadFile,
    status,
)
from fastapi.responses import FileResponse, StreamingResponse
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.api.deps import PermissionDep, get_current_active_user, get_db
from app.models.tenant import (
    SCOPE_TYPE_TENANT,
    SCOPE_TYPE_VALUES,
    VISIBILITY_PUBLIC_TENANT,
    VISIBILITY_SCOPE,
)
from app.services import (
    document_map_service,
    knowledge_plaza_service,
    permission_service,
)
from app.core.config import settings
from app.core.request_limits import enforce_rate_limit, get_kb_upload_limiter
from app.models.import_task import (
    IMPORT_STATUS_FAILED,
    IMPORT_STATUS_PROCESSING,
    KnowledgeImportTask,
)
from app.models.knowledge_folder import KnowledgeFolder
from app.models.url_source import UrlPage, UrlSource
from app.models.user import User
from app.schemas.import_task import (
    ImportBatchSummary,
    ImportTask,
    ImportTaskCreateResponse,
    ImportTaskListResponse,
    ImportCapabilitiesResponse,
    SkippedFile,
    UrlConfigOptionsResponse,
    UrlPageListResponse,
    UrlPageResponse,
    UrlSourceResponse,
    UrlSourceUpdate,
    ImportTaskArtifact,
    ImportTaskResultDetail,
)
from app.schemas.knowledge_folder import (
    KnowledgeFolderCreate,
    KnowledgeFolderOut,
    KnowledgeFolderUpdate,
    MoveImportTaskIn,
)
from app.schemas.knowledge_category import (
    KnowledgeCategoryCreate,
    KnowledgeCategoryOut,
    KnowledgeCategoryUpdate,
)
from app.services import knowledge_category_service
from app.schemas.knowledge import (
    DocTrendPoint,
    KnowledgeBase,
    KnowledgeBaseCreate,
    KnowledgeBaseDocStats,
    KnowledgeBaseListResponse,
    KnowledgeBaseStats,
    KnowledgeBaseUpdate,
    ReindexResponse,
)
from app.schemas.knowledge_chunk import (
    ChunkCreateIn,
    ChunkListOut,
    ChunkOut,
    ChunkUpdateIn,
)
from app.schemas.graph import (
    GraphEdgeOut,
    GraphNodeOut,
    KbGraphResponse,
    TaskGraphResponse,
)
from app.services import (
    ai_model_service,
    artifact_service,
    document_formats,
    document_indexer,
    embedding_client,
    import_capabilities,
    import_task_service,
    knowledge_chunk_service,
    knowledge_service,
    milvus_client,
    parsed_store,
    summary_service,
    thinking_params,
    url_crawler,
)
from app.services.storage import StorageUnavailable, build_object_key, get_storage
from app.tasks.import_tasks import (
    cleanup_deleted_task,
    run_import_task,
    run_reindex_task,
    run_url_source,
)

log = logging.getLogger(__name__)

# 上传文件落盘的分块大小。一次导入可能同时上传多个大视频，
# 整份读进内存会把 API 进程撑爆，所以按块拷贝
UPLOAD_CHUNK_SIZE = 1024 * 1024


class UploadLimitExceeded(ValueError):
    """上传流超过服务端单文件字节上限。"""


class _LimitedHashReader:
    """给存储适配器包一层：边写边算 SHA-256，并在实际读到的字节超限时中止。

    不信任 Content-Length / UploadFile.size（可以缺失或撒谎），以真正从流里
    读出的字节数为准；顺带得到内容哈希，供导入去重使用。
    """

    def __init__(self, raw: BinaryIO, max_bytes: int):
        self._raw = raw
        self._max_bytes = max(0, int(max_bytes))
        self._size = 0
        self._hasher = hashlib.sha256()

    @property
    def size(self) -> int:
        return self._size

    @property
    def hexdigest(self) -> str:
        return self._hasher.hexdigest()

    def read(self, size: int = -1) -> bytes:
        requested = size if isinstance(size, int) and size > 0 else UPLOAD_CHUNK_SIZE
        piece = self._raw.read(requested)
        if not piece:
            return piece
        self._size += len(piece)
        if self._max_bytes and self._size > self._max_bytes:
            raise UploadLimitExceeded(
                f"单个文件超过服务端上限 {self._max_bytes // (1024 * 1024)}MB"
            )
        self._hasher.update(piece)
        return piece

    def close(self) -> None:
        close = getattr(self._raw, "close", None)
        if callable(close):
            close()

    def __getattr__(self, name: str):
        return getattr(self._raw, name)


router = APIRouter(prefix="/knowledge", tags=["知识库"])


def _to_schema(
    kb,
    doc_count: int,
    ctx=None,
    *,
    needs_reindex: bool = False,
    db=None,
    plaza_status: Optional[str] = None,
) -> KnowledgeBase:
    """把 ORM 对象转成响应体：真实文档数覆盖恒为 0 的 doc_count 列，
    并按当前用户钥匙包填 can_manage / can_write（前端按钮的显隐依据）。

    needs_reindex 只有编辑接口会传 True（改绑了向量模型且库内已有文档），
    其它读取场景一律 False —— 它是「这次操作的提示」，不是知识库的固有属性。

    can_write 要查成员角色，所以需要 db；不传就留默认 False（调用方都该传）。
    """
    update = {
        "doc_count": doc_count,
        "needs_reindex": needs_reindex,
        "plaza_status": plaza_status,
    }
    if ctx is not None:
        # can_manage / can_write 都要查成员角色，所以需要 db。判定统一走
        # permission_service，保证「按钮看得见」与「接口放得行」永远同一套规则。
        # 不传 db 是兜底路径（调用方现在都传）：退回「owner 或超管」的粗判。
        if db is not None:
            update["can_manage"] = permission_service.can_manage_kb(db, kb, ctx)
            update["can_write"] = permission_service.can_write_kb(db, kb, ctx)
        else:
            update["can_manage"] = ctx.can_manage_row(
                owner_id=getattr(kb, "owner_id", None)
            )
    return KnowledgeBase.model_validate(kb).model_copy(update=update)


def _normalize_scope_input(
    scope_type: Optional[str], scope_id: Optional[int], visibility: Optional[str]
) -> tuple[Optional[str], Optional[int], str]:
    """上传/建库时可选范围入参的归一化：认不出的值回落公开（旧语义）。"""
    vis = permission_service.normalize_visibility(visibility)
    st = str(scope_type or "").strip().lower()
    if st not in SCOPE_TYPE_VALUES:
        st, sid = SCOPE_TYPE_TENANT, None
    else:
        sid = int(scope_id) if scope_id else None
        if st != SCOPE_TYPE_TENANT and sid is None:
            st, sid = SCOPE_TYPE_TENANT, None
    return st, sid, vis


def _kb_or_404(db: Session, kb_id: int, ctx) -> "KnowledgeBase":
    """按 id 取知识库：不存在或无权可见都 404（不向无权用户暴露存在性）。"""
    kb = knowledge_service.get_by_id(db, kb_id)
    if kb is None or not ctx.can_read_row(
        tenant_id=kb.tenant_id,
        visibility=kb.visibility,
        scope_id=kb.scope_id,
        owner_id=kb.owner_id,
    ):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="知识库不存在")
    return kb


def _source_or_404(
    db: Session, kb_id: int, source_id: int, ctx, *, require_manage: bool = False
):
    """URL 来源的归属与权限校验：库不可见 404；写操作要求 owner/editor/超管。"""
    kb = _kb_or_404(db, kb_id, ctx)
    if require_manage and not permission_service.can_write_kb(db, kb, ctx):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="没有该知识库的编辑权限"
        )
    from app.models.url_source import UrlSource

    source = db.scalar(
        select(UrlSource).where(UrlSource.id == source_id, UrlSource.kb_id == kb_id)
    )
    if source is None:
        raise HTTPException(status_code=404, detail="URL 来源不存在")
    return source


def _task_or_404(db: Session, kb_id: int, task_id: str, ctx) -> KnowledgeImportTask:
    """按 (kb, task) 取导入任务：不存在、跨租户或无权可见统一 404。

    判定顺序与媒体端点 `chat._media_task_visible` 对齐（任务结果 / 原文下载 /
    图片 / Markdown / 任务图谱都从这里过一遍，防止拿到 task_id 就能读内容）：

    1. 任务必须存在且属于该知识库；
    2. 跨租户一律 404；
    3. **本人上传的始终可读**（归属是比可见性标签更强的凭据）；
    4. 任务自带可见性标签（上传时选过范围）时**以任务为准**，覆盖库级设置；
    5. 无任务级标签时才跟随知识库可见性。

    第 4 步以前是漏的：只判「库可见」等于公开库里的「仅自己可见」文档对同
    租户任何人都可读 —— 实测能列出任务、读结果详情、下载原始文件。任务行上
    的 visibility / scope_id 是上传时用户显式选过的范围，优先级高于库级默认，
    漏掉它 PRIVATE 就形同虚设。超管仍在本租户内全可见（`can_read_row` 自带
    该语义，租户判定在最前面，不跨租户）。
    """
    task = import_task_service.get_by_task_id(db, task_id)
    if task is None or task.kb_id != kb_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="导入任务不存在")
    task_tenant = getattr(task, "tenant_id", None)
    if task_tenant is not None and task_tenant != ctx.tenant_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="导入任务不存在")
    if getattr(task, "owner_id", None) == ctx.user_id:
        return task
    # 任务自带可见性标签（上传时选过范围）：以任务为准，覆盖库级设置。
    # 以前这里漏了这一步，导致公开库里的「仅自己可见」文档能被同租户任何人读到。
    if getattr(task, "visibility", None) is not None:
        if ctx.can_read_row(
            tenant_id=task_tenant,
            visibility=task.visibility,
            scope_id=getattr(task, "scope_id", None),
            owner_id=getattr(task, "owner_id", None),
        ):
            return task
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="导入任务不存在")
    # 无任务级标签：跟随知识库
    kb = knowledge_service.get_by_id(db, kb_id)
    kb_visible = kb is not None and ctx.can_read_row(
        tenant_id=kb.tenant_id, visibility=kb.visibility,
        scope_id=kb.scope_id, owner_id=kb.owner_id,
    )
    if not (kb_visible or ctx.is_superuser):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="导入任务不存在")
    return task


def _reject_duplicate_name(
    db: Session, name: str, *, exclude_id: Optional[int] = None,
    tenant_id: Optional[int] = None,
) -> None:
    """名称重复时直接 409。

    `tenant_id` 把查重范围收窄到本租户：知识库名只在组织内唯一。以前不带
    租户，admin 建一个与他租户同名的库会被 409 挡住（跨租户无法重名），还能
    靠「这个名字被占用没有」枚举别的组织有没有某名字的库。

    这里是服务层校验，并发创建同名仍有极小的竞态窗口；真要杜绝需要给
    knowledge_bases.name 加唯一索引（现有数据可能已有重名，得先清理再迁移）。
    """
    if knowledge_service.get_by_name(
        db, name, exclude_id=exclude_id, tenant_id=tenant_id
    ):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"已存在同名知识库「{name}」",
        )


@router.get(
    "",
    response_model=KnowledgeBaseListResponse,
    summary="获取知识库列表",
)
def list_knowledge_bases(
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
    ctx: PermissionDep,
    keyword: Optional[str] = Query(default=None, max_length=100, description="搜索关键词"),
    category: Optional[str] = Query(default=None, max_length=64, description="按分类名称筛选"),
    category_id: Optional[int] = Query(
        default=None, ge=0, description="按分类目录筛选；0 表示未分类"
    ),
    page: int = Query(default=1, ge=1, description="页码"),
    page_size: int = Query(default=20, ge=1, le=100, description="每页数量"),
    sort: str = Query(
        default="updated",
        pattern="^(updated|name|docs)$",
        description="排序：updated 最近更新 / name 名称 / docs 文档数倒序",
    ),
) -> KnowledgeBaseListResponse:
    from sqlalchemy import and_

    category_ids: Optional[list[int]] = None
    uncategorized = category_id == 0
    if category_id and category_id > 0:
        try:
            knowledge_category_service.get_category(db, ctx.tenant_id, category_id)
        except knowledge_category_service.CategoryError as exc:
            raise HTTPException(status_code=exc.status, detail=exc.message) from exc
        category_ids = knowledge_category_service.descendant_ids(
            db, ctx.tenant_id, category_id
        )

    items, total = knowledge_service.list_knowledge_bases(
        db,
        keyword=keyword,
        category=category,
        category_ids=category_ids,
        uncategorized=uncategorized,
        page=page,
        page_size=page_size,
        sort=sort,
        extra_conditions=ctx.kb_read_conditions(knowledge_service.KnowledgeBase),
    )
    doc_counts = knowledge_service.count_docs_by_kb(db, [kb.id for kb in items])
    plaza_statuses = knowledge_plaza_service.status_map(
        db, [kb.id for kb in items]
    )
    return KnowledgeBaseListResponse(
        items=[
            _to_schema(
                kb,
                doc_counts.get(kb.id, 0),
                ctx,
                db=db,
                plaza_status=plaza_statuses.get(kb.id),
            )
            for kb in items
        ],
        total=total,
    )


@router.post(
    "",
    response_model=KnowledgeBase,
    status_code=status.HTTP_201_CREATED,
    summary="创建知识库",
)
def create_knowledge_base(
    kb_in: KnowledgeBaseCreate,
    db: Annotated[Session, Depends(get_db)],
    user: Annotated[User, Depends(get_current_active_user)],
    ctx: PermissionDep,
) -> KnowledgeBase:
    _reject_duplicate_name(db, kb_in.name, tenant_id=ctx.tenant_id)
    # 可见范围入参归一化：认不出的值回落全校公开（旧客户端不传 = 旧行为）
    kb_in.scope_type, kb_in.scope_id, kb_in.visibility = _normalize_scope_input(
        kb_in.scope_type, kb_in.scope_id, kb_in.visibility
    )
    if kb_in.visibility == "SCOPE" and not kb_in.scope_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="指定组织可见时必须选择范围组织（scope_id）",
        )
    try:
        category = knowledge_category_service.resolve_category(
            db, ctx.tenant_id, kb_in.category_id
        )
        kb = knowledge_service.create(db, kb_in=kb_in, tenant_id=ctx.tenant_id)
        if category is not None:
            knowledge_category_service.set_kb_category(db, kb, category)
    except knowledge_category_service.CategoryError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.message) from exc
    except ai_model_service.ModelValidationError as exc:
        # 向量模型必选、且必须是启用中的向量模型（见 _validate_embedding_model）
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
        ) from exc
    # 打上当前用户的钥匙包标签：租户 + 所有者 + 范围 + 可见性
    kb.tenant_id = ctx.tenant_id
    kb.owner_id = user.id
    kb.scope_type = kb_in.scope_type
    kb.scope_id = kb_in.scope_id
    kb.visibility = kb_in.visibility
    db.commit()
    db.refresh(kb)
    # 刚创建，还没有任何文档
    return _to_schema(kb, 0, ctx, db=db)


@router.get(
    "/stats",
    response_model=KnowledgeBaseStats,
    summary="获取知识库概览统计",
)
def get_knowledge_base_stats(
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
    ctx: PermissionDep,
) -> KnowledgeBaseStats:
    """列表接口分页后，概览数字不能再由前端按当前页汇总，统一走这里。

    统计范围与列表同口径：按当前用户的钥匙包过滤（租户 + 可见性），
    不再把全平台（含其他租户）的数字汇总给前端。
    注意：本路由必须声明在 `/{kb_id}` 之前，否则 "stats" 会被当成 kb_id 解析。
    """
    stats = knowledge_service.get_stats(
        db, extra_conditions=ctx.kb_read_conditions(knowledge_service.KnowledgeBase)
    )
    return KnowledgeBaseStats(
        kb_total=stats.kb_total,
        doc_total=stats.doc_total,
        doc_today=stats.doc_today,
        total_size=stats.total_size,
        last_updated_at=stats.last_updated_at,
        doc_trend=[DocTrendPoint(date=d, count=c) for d, c in stats.doc_trend],
    )


@router.get(
    "/categories",
    response_model=list[KnowledgeCategoryOut],
    summary="列出知识库分类目录",
)
def list_knowledge_categories(
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
    ctx: PermissionDep,
) -> list[KnowledgeCategoryOut]:
    rows = knowledge_category_service.list_categories(db, ctx.tenant_id)
    counts = knowledge_category_service.kb_counts(db, ctx.tenant_id)
    return [
        KnowledgeCategoryOut.model_validate(row).model_copy(
            update={"kb_count": counts.get(row.id, 0)}
        )
        for row in rows
    ]


@router.post(
    "/categories",
    response_model=KnowledgeCategoryOut,
    status_code=status.HTTP_201_CREATED,
    summary="新建知识库分类",
)
def create_knowledge_category(
    payload: KnowledgeCategoryCreate,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
    ctx: PermissionDep,
) -> KnowledgeCategoryOut:
    try:
        category = knowledge_category_service.create_category(
            db, ctx.tenant_id, name=payload.name, parent_id=payload.parent_id
        )
    except knowledge_category_service.CategoryError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.message) from exc
    return KnowledgeCategoryOut.model_validate(category)


@router.patch(
    "/categories/{category_id}",
    response_model=KnowledgeCategoryOut,
    summary="重命名 / 移动知识库分类",
)
def update_knowledge_category(
    category_id: int,
    payload: KnowledgeCategoryUpdate,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
    ctx: PermissionDep,
) -> KnowledgeCategoryOut:
    try:
        category = knowledge_category_service.update_category(
            db,
            ctx.tenant_id,
            category_id,
            name=payload.name,
            parent_id=payload.parent_id,
            parent_id_set="parent_id" in payload.model_fields_set,
            sort_order=payload.sort_order,
        )
    except knowledge_category_service.CategoryError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.message) from exc
    return KnowledgeCategoryOut.model_validate(category)


@router.delete(
    "/categories/{category_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="删除空知识库分类",
)
def delete_knowledge_category(
    category_id: int,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
    ctx: PermissionDep,
) -> None:
    try:
        knowledge_category_service.delete_category(db, ctx.tenant_id, category_id)
    except knowledge_category_service.CategoryError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.message) from exc


class KnowledgePlazaPublishBody(BaseModel):
    summary: str = Field(default="", max_length=1000)
    tags: list[str] = Field(default_factory=list, max_length=10)
    featured_weight: int = Field(default=0, ge=0, le=100)


class KnowledgePlazaAdminUnpublishBody(BaseModel):
    reason: str = Field(min_length=1, max_length=500)


class KnowledgePlazaSubmitReviewBody(BaseModel):
    summary: str = Field(default="", max_length=1000)
    tags: list[str] = Field(default_factory=list, max_length=10)
    featured_weight: int = Field(default=0, ge=0, le=100)
    note: str = Field(default="", max_length=500)


class KnowledgePlazaReviewBody(BaseModel):
    reason: str = Field(default="", max_length=500)


class KnowledgePlazaCommentBody(BaseModel):
    content: str = Field(min_length=1, max_length=2000)


@router.get("/plaza", summary="知识广场列表")
def list_knowledge_plaza(
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
    ctx: PermissionDep,
    keyword: Optional[str] = Query(default=None, max_length=100),
    category_id: Optional[int] = Query(default=None, ge=1),
    sort: str = Query(
        default="recommended",
        pattern="^(recommended|latest|popular)$",
    ),
    following: bool = Query(default=False),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=12, ge=1, le=50),
) -> dict[str, Any]:
    try:
        items, total = knowledge_plaza_service.list_plaza(
            db,
            ctx=ctx,
            keyword=keyword,
            category_id=category_id,
            sort=sort,
            page=page,
            page_size=page_size,
            following_only=following,
        )
        featured = knowledge_plaza_service.featured(db, ctx=ctx)
    except knowledge_plaza_service.PlazaError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    return {
        "items": items,
        "total": total,
        "featured": featured,
        "page": page,
        "page_size": page_size,
        "can_moderate": knowledge_plaza_service.can_moderate(ctx),
    }


@router.get("/plaza/topics", summary="知识广场热门专题")
def list_knowledge_plaza_topics(
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
    ctx: PermissionDep,
    limit: int = Query(default=8, ge=1, le=20),
) -> dict[str, Any]:
    return {"items": knowledge_plaza_service.list_topics(db, ctx=ctx, limit=limit)}


@router.get("/plaza/audit", summary="知识广场治理记录")
def list_knowledge_plaza_audit(
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
    ctx: PermissionDep,
    limit: int = Query(default=100, ge=1, le=200),
) -> dict[str, Any]:
    try:
        rows = knowledge_plaza_service.list_audit(db, ctx=ctx, limit=limit)
    except knowledge_plaza_service.PlazaError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    return {"items": rows}


@router.get("/plaza/topics/aggregated", summary="跨库专题聚合")
def list_knowledge_plaza_aggregated_topics(
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
    ctx: PermissionDep,
    limit: int = Query(default=12, ge=1, le=30),
) -> dict[str, Any]:
    return {
        "items": knowledge_plaza_service.aggregate_topics(
            db, ctx=ctx, limit=limit
        )
    }


@router.get("/plaza/documents", summary="广场热门文档")
def list_knowledge_plaza_documents(
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
    ctx: PermissionDep,
    limit: int = Query(default=8, ge=1, le=20),
) -> dict[str, Any]:
    return {
        "items": knowledge_plaza_service.list_hot_documents(
            db, ctx=ctx, limit=limit
        )
    }


@router.get("/plaza/documents/search", summary="广场内文档全文搜索")
def search_knowledge_plaza_documents(
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
    ctx: PermissionDep,
    keyword: str = Query(min_length=1, max_length=100),
    limit: int = Query(default=20, ge=1, le=50),
) -> dict[str, Any]:
    return {
        "items": knowledge_plaza_service.search_documents(
            db, ctx=ctx, keyword=keyword, limit=limit
        )
    }


@router.post("/plaza/documents/{task_id}/view", summary="记录文档查看")
def record_knowledge_plaza_document_view(
    task_id: str,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
    ctx: PermissionDep,
    kb_id: int = Query(ge=1),
) -> dict[str, Any]:
    kb = _kb_or_404(db, kb_id, ctx)
    try:
        view_count = knowledge_plaza_service.record_doc_view(
            db, kb=kb, ctx=ctx, task_id=task_id
        )
    except knowledge_plaza_service.PlazaError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    return {"task_id": task_id, "view_count": view_count}


@router.get("/plaza/recommendations", summary="知识广场个性化推荐")
def list_knowledge_plaza_recommendations(
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
    ctx: PermissionDep,
    limit: int = Query(default=6, ge=1, le=20),
) -> dict[str, Any]:
    return {
        "items": knowledge_plaza_service.recommendations(
            db, ctx=ctx, limit=limit
        )
    }


@router.get("/plaza/review-queue", summary="广场发布审核队列")
def list_knowledge_plaza_review_queue(
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
    ctx: PermissionDep,
    limit: int = Query(default=50, ge=1, le=100),
) -> dict[str, Any]:
    try:
        rows = knowledge_plaza_service.review_queue(db, ctx=ctx, limit=limit)
    except knowledge_plaza_service.PlazaError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    return {"items": rows}


@router.post("/{kb_id}/plaza/admin-unpublish", summary="管理员强制下架")
def admin_unpublish_knowledge_plaza(
    kb_id: int,
    payload: KnowledgePlazaAdminUnpublishBody,
    db: Annotated[Session, Depends(get_db)],
    user: Annotated[User, Depends(get_current_active_user)],
    ctx: PermissionDep,
) -> dict[str, Any]:
    kb = _kb_or_404(db, kb_id, ctx)
    try:
        entry = knowledge_plaza_service.admin_unpublish(
            db,
            kb=kb,
            ctx=ctx,
            actor_id=user.id,
            reason=payload.reason,
        )
    except knowledge_plaza_service.PlazaError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    return {"kb_id": kb.id, "status": entry.status}


@router.post("/{kb_id}/plaza/cover", summary="上传知识广场封面")
async def upload_knowledge_plaza_cover(
    kb_id: int,
    db: Annotated[Session, Depends(get_db)],
    user: Annotated[User, Depends(get_current_active_user)],
    ctx: PermissionDep,
    file: UploadFile = File(...),
) -> dict[str, Any]:
    data = await file.read(5 * 1024 * 1024 + 1)
    if not data:
        raise HTTPException(status_code=422, detail="封面内容为空")
    if len(data) > 5 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="封面不能超过 5MB")
    if data.startswith(b"\xff\xd8\xff"):
        mime, suffix = "image/jpeg", "jpg"
    elif data.startswith(b"\x89PNG\r\n\x1a\n"):
        mime, suffix = "image/png", "png"
    elif data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        mime, suffix = "image/webp", "webp"
    else:
        raise HTTPException(status_code=415, detail="封面只支持 JPG、PNG、WebP")
    kb = _kb_or_404(db, kb_id, ctx)
    try:
        entry = knowledge_plaza_service.store_cover(
            db,
            kb=kb,
            ctx=ctx,
            data=data,
            mime=mime,
            extension=suffix,
            actor_id=user.id,
        )
    except knowledge_plaza_service.PlazaError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    return {"kb_id": kb.id, "cover_url": f"/api/v1/knowledge/{kb.id}/plaza/cover"}


@router.delete("/{kb_id}/plaza/cover", summary="删除知识广场封面")
def delete_knowledge_plaza_cover(
    kb_id: int,
    db: Annotated[Session, Depends(get_db)],
    user: Annotated[User, Depends(get_current_active_user)],
    ctx: PermissionDep,
) -> dict[str, Any]:
    kb = _kb_or_404(db, kb_id, ctx)
    try:
        knowledge_plaza_service.delete_cover(
            db, kb=kb, ctx=ctx, actor_id=user.id
        )
    except knowledge_plaza_service.PlazaError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    return {"kb_id": kb.id, "cover_url": None}


@router.get("/{kb_id}/plaza/cover", summary="读取知识广场封面")
def read_knowledge_plaza_cover(
    kb_id: int,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
    ctx: PermissionDep,
) -> FileResponse:
    kb = _kb_or_404(db, kb_id, ctx)
    key = knowledge_plaza_service.cover_key_for(db, kb=kb, ctx=ctx)
    if not key:
        raise HTTPException(status_code=404, detail="封面不存在")
    try:
        path = get_storage().localize(key)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=503, detail="封面存储暂不可用") from exc
    if path is None:
        raise HTTPException(status_code=404, detail="封面不存在")
    entry = knowledge_plaza_service.get_entry(db, kb.id)
    return FileResponse(
        path,
        media_type=(entry.cover_mime if entry is not None else None)
        or "image/jpeg",
    )


@router.get("/{kb_id}/plaza", summary="获取知识库的广场发布信息")
def get_knowledge_plaza_entry(
    kb_id: int,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
    ctx: PermissionDep,
) -> dict[str, Any]:
    kb = _kb_or_404(db, kb_id, ctx)
    entry = knowledge_plaza_service.get_entry(db, kb.id)
    if entry is None:
        return {
            "kb_id": kb.id,
            "status": "hidden",
            "summary": "",
            "tags": [],
            "featured_weight": 0,
            "published_at": None,
            "cover_url": None,
        }
    return {
        "kb_id": kb.id,
        "status": entry.status,
        "summary": entry.summary,
        "tags": knowledge_plaza_service._parse_tags(entry.tags_json),
        "featured_weight": entry.featured_weight,
        "cover_url": (
            f"/api/v1/knowledge/{kb.id}/plaza/cover"
            if entry.cover_storage_key
            else None
        ),
        "published_at": entry.published_at.isoformat()
        if entry.published_at
        else None,
    }


@router.post("/{kb_id}/plaza/publish", summary="发布知识库到知识广场")
def publish_knowledge_base_to_plaza(
    kb_id: int,
    payload: KnowledgePlazaPublishBody,
    db: Annotated[Session, Depends(get_db)],
    user: Annotated[User, Depends(get_current_active_user)],
    ctx: PermissionDep,
) -> dict[str, Any]:
    kb = _kb_or_404(db, kb_id, ctx)
    try:
        entry = knowledge_plaza_service.publish(
            db,
            kb=kb,
            ctx=ctx,
            user_id=user.id,
            summary=payload.summary,
            tags=payload.tags,
            featured_weight=payload.featured_weight,
        )
    except knowledge_plaza_service.PlazaError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    return {
        "kb_id": kb.id,
        "status": entry.status,
        "summary": entry.summary,
        "tags": knowledge_plaza_service._parse_tags(entry.tags_json),
        "featured_weight": entry.featured_weight,
        "published_at": entry.published_at.isoformat()
        if entry.published_at
        else None,
    }


@router.post("/{kb_id}/plaza/unpublish", summary="从知识广场下架")
def unpublish_knowledge_base_from_plaza(
    kb_id: int,
    db: Annotated[Session, Depends(get_db)],
    user: Annotated[User, Depends(get_current_active_user)],
    ctx: PermissionDep,
) -> dict[str, Any]:
    kb = _kb_or_404(db, kb_id, ctx)
    try:
        entry = knowledge_plaza_service.unpublish(
            db, kb=kb, ctx=ctx, actor_id=user.id
        )
    except knowledge_plaza_service.PlazaError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    return {"kb_id": kb.id, "status": entry.status}


@router.post("/{kb_id}/plaza/follow", summary="关注知识广场里的知识库")
def follow_knowledge_plaza(
    kb_id: int,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
    ctx: PermissionDep,
) -> dict[str, Any]:
    kb = _kb_or_404(db, kb_id, ctx)
    try:
        entry = knowledge_plaza_service.follow(db, kb=kb, ctx=ctx)
    except knowledge_plaza_service.PlazaError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    return {"kb_id": kb.id, "is_following": True, "follow_count": entry.follow_count}


@router.delete("/{kb_id}/plaza/follow", summary="取消关注知识广场里的知识库")
def unfollow_knowledge_plaza(
    kb_id: int,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
    ctx: PermissionDep,
) -> dict[str, Any]:
    kb = _kb_or_404(db, kb_id, ctx)
    try:
        entry = knowledge_plaza_service.unfollow(db, kb=kb, ctx=ctx)
    except knowledge_plaza_service.PlazaError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    return {"kb_id": kb.id, "is_following": False, "follow_count": entry.follow_count}


@router.post("/{kb_id}/plaza/view", summary="记录知识广场浏览")
def record_knowledge_plaza_view(
    kb_id: int,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
    ctx: PermissionDep,
) -> dict[str, Any]:
    kb = _kb_or_404(db, kb_id, ctx)
    try:
        entry = knowledge_plaza_service.record_view(db, kb=kb, ctx=ctx)
    except knowledge_plaza_service.PlazaError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    return {"kb_id": kb.id, "view_count": entry.view_count}


@router.post("/{kb_id}/plaza/submit-review", summary="提交广场发布审核")
def submit_knowledge_plaza_review(
    kb_id: int,
    payload: KnowledgePlazaSubmitReviewBody,
    db: Annotated[Session, Depends(get_db)],
    user: Annotated[User, Depends(get_current_active_user)],
    ctx: PermissionDep,
) -> dict[str, Any]:
    kb = _kb_or_404(db, kb_id, ctx)
    try:
        entry = knowledge_plaza_service.submit_review(
            db,
            kb=kb,
            ctx=ctx,
            user_id=user.id,
            summary=payload.summary,
            tags=payload.tags,
            featured_weight=payload.featured_weight,
            note=payload.note,
        )
    except knowledge_plaza_service.PlazaError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    return {"kb_id": kb.id, "status": entry.status}


@router.post("/{kb_id}/plaza/review/approve", summary="审核通过广场发布")
def approve_knowledge_plaza_review(
    kb_id: int,
    payload: KnowledgePlazaReviewBody,
    db: Annotated[Session, Depends(get_db)],
    user: Annotated[User, Depends(get_current_active_user)],
    ctx: PermissionDep,
) -> dict[str, Any]:
    kb = _kb_or_404(db, kb_id, ctx)
    try:
        entry = knowledge_plaza_service.review_approve(
            db,
            kb=kb,
            ctx=ctx,
            actor_id=user.id,
            note=payload.reason,
        )
    except knowledge_plaza_service.PlazaError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    return {"kb_id": kb.id, "status": entry.status}


@router.post("/{kb_id}/plaza/review/reject", summary="驳回广场发布")
def reject_knowledge_plaza_review(
    kb_id: int,
    payload: KnowledgePlazaReviewBody,
    db: Annotated[Session, Depends(get_db)],
    user: Annotated[User, Depends(get_current_active_user)],
    ctx: PermissionDep,
) -> dict[str, Any]:
    kb = _kb_or_404(db, kb_id, ctx)
    if not payload.reason.strip():
        raise HTTPException(status_code=422, detail="请填写驳回原因")
    try:
        entry = knowledge_plaza_service.review_reject(
            db,
            kb=kb,
            ctx=ctx,
            actor_id=user.id,
            reason=payload.reason,
        )
    except knowledge_plaza_service.PlazaError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    return {"kb_id": kb.id, "status": entry.status}


@router.post("/{kb_id}/plaza/like", summary="点赞广场知识库")
def like_knowledge_plaza(
    kb_id: int,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
    ctx: PermissionDep,
) -> dict[str, Any]:
    kb = _kb_or_404(db, kb_id, ctx)
    try:
        return knowledge_plaza_service.toggle_reaction(
            db, kb=kb, ctx=ctx, kind="like"
        )
    except knowledge_plaza_service.PlazaError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc


@router.post("/{kb_id}/plaza/favorite", summary="收藏广场知识库")
def favorite_knowledge_plaza(
    kb_id: int,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
    ctx: PermissionDep,
) -> dict[str, Any]:
    kb = _kb_or_404(db, kb_id, ctx)
    try:
        return knowledge_plaza_service.toggle_reaction(
            db, kb=kb, ctx=ctx, kind="favorite"
        )
    except knowledge_plaza_service.PlazaError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc


@router.get("/{kb_id}/plaza/comments", summary="广场知识库评论列表")
def list_knowledge_plaza_comments(
    kb_id: int,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
    ctx: PermissionDep,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=50),
) -> dict[str, Any]:
    kb = _kb_or_404(db, kb_id, ctx)
    try:
        items, total = knowledge_plaza_service.list_comments(
            db, kb=kb, ctx=ctx, page=page, page_size=page_size
        )
    except knowledge_plaza_service.PlazaError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    return {"items": items, "total": total, "page": page, "page_size": page_size}


@router.post("/{kb_id}/plaza/comments", summary="发表广场知识库评论")
def create_knowledge_plaza_comment(
    kb_id: int,
    payload: KnowledgePlazaCommentBody,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
    ctx: PermissionDep,
) -> dict[str, Any]:
    kb = _kb_or_404(db, kb_id, ctx)
    try:
        return knowledge_plaza_service.add_comment(
            db, kb=kb, ctx=ctx, content=payload.content
        )
    except knowledge_plaza_service.PlazaError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc


@router.delete(
    "/{kb_id}/plaza/comments/{comment_id}", summary="删除广场知识库评论"
)
def delete_knowledge_plaza_comment(
    kb_id: int,
    comment_id: int,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
    ctx: PermissionDep,
) -> dict[str, Any]:
    kb = _kb_or_404(db, kb_id, ctx)
    try:
        knowledge_plaza_service.delete_comment(
            db, kb=kb, ctx=ctx, comment_id=comment_id
        )
    except knowledge_plaza_service.PlazaError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    return {"kb_id": kb.id, "deleted": True}


@router.get(
    "/{kb_id}",
    response_model=KnowledgeBase,
    summary="获取知识库详情",
)
def get_knowledge_base(
    kb_id: int,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
    ctx: PermissionDep,
) -> KnowledgeBase:
    kb = _kb_or_404(db, kb_id, ctx)
    doc_counts = knowledge_service.count_docs_by_kb(db, [kb.id])
    entry = knowledge_plaza_service.get_entry(db, kb.id)
    return _to_schema(
        kb,
        doc_counts.get(kb.id, 0),
        ctx,
        db=db,
        plaza_status=entry.status if entry is not None else None,
    )


@router.get(
    "/{kb_id}/stats",
    response_model=KnowledgeBaseDocStats,
    summary="获取单个知识库的文档统计汇总",
)
def get_knowledge_base_doc_stats(
    kb_id: int,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
    ctx: PermissionDep,
) -> KnowledgeBaseDocStats:
    kb = _kb_or_404(db, kb_id, ctx)
    stats = knowledge_service.get_doc_stats(db, kb_id)
    # 「最近更新」取两者较晚的一个：改名/改描述会动知识库行，导入文档只会动任务行
    last_activity_at = kb.updated_at
    if stats.last_task_at and stats.last_task_at > last_activity_at:
        last_activity_at = stats.last_task_at
    return KnowledgeBaseDocStats(
        kb_id=kb_id,
        doc_total=stats.doc_total,
        doc_today=stats.doc_today,
        importing=stats.importing,
        failed=stats.failed,
        total_size=stats.total_size,
        last_imported_at=stats.last_imported_at,
        last_activity_at=last_activity_at,
        created_at=kb.created_at,
        doc_trend=[DocTrendPoint(date=d, count=c) for d, c in stats.doc_trend],
    )


@router.put(
    "/{kb_id}",
    response_model=KnowledgeBase,
    summary="编辑知识库",
)
def update_knowledge_base(
    kb_id: int,
    kb_in: KnowledgeBaseUpdate,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
    ctx: PermissionDep,
) -> KnowledgeBase:
    kb = _kb_or_404(db, kb_id, ctx)
    # 管理权限统一走 can_manage_kb（判别 kb.manage），与「成员管理」端点同一套规则：
    # 所有者 / 超管放行。原先这里用 can_manage_row（只看 owner_id），两者在当前
    # 判定链下等价，但各写各的 —— 一旦 kb_write_role 将来认出自定义库角色，
    # 就会出现「按钮看得见、接口不放行」这类不一致。
    if not permission_service.can_manage_kb(db, kb, ctx):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="没有该知识库的管理权限"
        )
    _reject_duplicate_name(
        # 查重按**目标库所属租户**而不是操作者租户：改名时两者通常相同，但一旦
        # 将来放开超管跨租户管理，用 ctx.tenant_id 会把查重范围错落到操作者租户，
        # 漏判目标租户内的重名。kb 已加载，直接用它的归属最准确。
        db, kb_in.name, exclude_id=kb_id,
        tenant_id=getattr(kb, "tenant_id", None) or ctx.tenant_id,
    )
    # 可见范围**不在编辑里处理**：它只在建库时可设、之后不可修改（见
    # `KnowledgeBaseUpdate` 的说明）。请求里带了这三个字段会被忽略。
    # 记下旧模型：update 之后 ORM 对象上就是新值了，重建必要性要靠它来判
    previous_model_id = kb.embedding_model_id
    category_set = "category_id" in kb_in.model_fields_set
    try:
        category = (
            knowledge_category_service.resolve_category(
                db,
                getattr(kb, "tenant_id", None) or ctx.tenant_id,
                kb_in.category_id,
            )
            if category_set
            else None
        )
        kb = knowledge_service.update(db, kb, kb_in)
        if category_set:
            knowledge_category_service.set_kb_category(db, kb, category)
            db.commit()
    except knowledge_category_service.CategoryError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.message) from exc
    except ai_model_service.ModelValidationError as exc:
        # 换绑的向量模型必须是启用中的向量模型（见 _validate_embedding_model）
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
        ) from exc
    doc_counts = knowledge_service.count_docs_by_kb(db, [kb.id])
    # 换了向量模型且库内已有文档 → 告诉前端「需要重建索引」，由它弹确认
    return _to_schema(
        kb,
        doc_counts.get(kb.id, 0),
        ctx,
        db=db,
        needs_reindex=knowledge_service.needs_reindex_after_update(
            db, kb, previous_model_id=previous_model_id
        ),
    )


@router.delete(
    "/{kb_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="删除知识库",
)
def delete_knowledge_base(
    kb_id: int,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
    ctx: PermissionDep,
) -> None:
    kb = _kb_or_404(db, kb_id, ctx)
    # 管理权限统一走 can_manage_kb（判别 kb.manage），与「成员管理」端点同一套规则：
    # 所有者 / 超管放行。原先这里用 can_manage_row（只看 owner_id），两者在当前
    # 判定链下等价，但各写各的 —— 一旦 kb_write_role 将来认出自定义库角色，
    # 就会出现「按钮看得见、接口不放行」这类不一致。
    if not permission_service.can_manage_kb(db, kb, ctx):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="没有该知识库的管理权限"
        )
    knowledge_service.delete(db, kb)
    # 连带清理这个库的文档产物（向量 / 解析文件 / 图谱）。**必须做**：删除是软删，
    # 而向量只按 task 删（没有 delete_by_kb）—— 不清理的话库里已经没人看得见它、
    # 点进去也 404，但「智能问答」仍会按内容自带的权限标签把它召回并当作引用答出来。
    _dispatch_kb_artifact_cleanup(db, kb_id)


def _dispatch_kb_artifact_cleanup(db: Session, kb_id: int) -> None:
    """把某知识库下所有导入任务的产物清理**投递到后台**（删库时调用）。

    只投递、不在这里清：Milvus / Neo4j / 对象存储都是网络调用，一个库几十上百个
    任务，同步清会把删除按钮卡死好几秒。所以复用已有的异步清理任务
    （`import_tasks.cleanup_deleted_task`，与单任务删除同一条通道）。

    两处刻意的取舍：

    - **不做同步兜底**（单任务删除那处有）：量级完全不同 —— 那边是一个任务，
      这边可能上百个，队列不可用时宁可记 error 日志也不卡住请求；
    - **不删任务行**：库是软删，行留着才能反查"删了哪些东西"；清理只需要
      `task_id` 与几个路径，`collect_cleanup_payload` 正好只取这些。
    - 正在解析中的任务**跳过**（worker 正在读它的文件，清掉可能让它失败，
      更糟的是它随后还会写入新向量）。跳过的 task_id 记进日志，便于补清。
    """
    tasks = db.scalars(
        select(KnowledgeImportTask).where(KnowledgeImportTask.kb_id == int(kb_id))
    ).all()
    queued = 0
    skipped: list[str] = []
    failed: list[str] = []
    for task in tasks:
        if task.status == IMPORT_STATUS_PROCESSING:
            skipped.append(task.task_id)
            continue
        payload = import_task_service.collect_cleanup_payload(task)
        try:
            cleanup_deleted_task.delay(payload.to_dict())
            queued += 1
        except Exception:  # noqa: BLE001 - 队列不可用不能拖垮删除请求
            failed.append(task.task_id)
            log.warning(
                "知识库产物清理投递失败：kb_id=%s task_id=%s", kb_id, task.task_id,
                exc_info=True,
            )
    log.info(
        "知识库删除：产物清理已投递 %d / 跳过解析中 %d / 投递失败 %d（kb_id=%s）",
        queued, len(skipped), len(failed), kb_id,
    )
    if skipped or failed:
        # 这两类都不会被清理：列出来便于运维补清（比对日志 grep 这两个标记）
        log.warning(
            "知识库产物清理有遗漏：kb_id=%s 解析中(跳过后需补清)=%s 投递失败=%s",
            kb_id, skipped, failed,
        )


@router.post(
    "/{kb_id}/reindex",
    response_model=ReindexResponse,
    status_code=status.HTTP_202_ACCEPTED,
    summary="按知识库重建索引（用当前向量模型重新向量化）",
)
def reindex_knowledge_base(
    kb_id: int,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
    ctx: PermissionDep,
) -> ReindexResponse:
    """把该库下所有已成功导入的**文档 / 图片**用当前向量模型重新向量化一遍。

    为什么需要它：知识库可以随时改绑向量模型，而向量库里不记录向量出自哪个模型，
    换模型后存量向量与新查询不在同一向量空间 —— 同维度换模型时检索质量**静默**崩溃，
    异维度换模型时旧文档直接搜不到。重建就是「按新模型把存量重算一遍」。

    ⚠️ **整库一次性重建**：重建期间检索结果不完整（异维度时旧集合不再被查询），
    所以这里一次性登记并投递整批，不做「逐个文档慢慢来」。

    ⚠️ **音视频不在本次范围内**：其分段时间轴只存在于解析期的内存里、不落库，
    无法轻量重建。响应里的 `skipped_media` 会带上被跳过的数量，
    前端需据此明示「音视频资料需重新上传或等待二期支持」，避免用户以为重建过了。
    """
    kb = _kb_or_404(db, kb_id, ctx)
    # 管理权限统一走 can_manage_kb（判别 kb.manage），与「成员管理」端点同一套规则：
    # 所有者 / 超管放行。原先这里用 can_manage_row（只看 owner_id），两者在当前
    # 判定链下等价，但各写各的 —— 一旦 kb_write_role 将来认出自定义库角色，
    # 就会出现「按钮看得见、接口不放行」这类不一致。
    if not permission_service.can_manage_kb(db, kb, ctx):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="没有该知识库的管理权限"
        )
    # 同一知识库不允许两个重建批次并行：它们会互相删写同一批 task_id 的向量
    if import_task_service.has_running_reindex(db, kb_id):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="该知识库已有重建任务在执行，请等它结束后再试",
        )

    # 前置校验：向量模型可用 + 向量化链路就绪 —— 别建完任务才失败
    model = ai_model_service.resolve_kb_embedding_model(db, kb_id)
    if model is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="该知识库没有可用的向量模型，请先到「模型中心 → 向量模型」"
            "登记一个并设为默认",
        )
    embedding_config = embedding_client.config_from_model(model)
    if not (
        document_indexer.is_configured(embedding_config)
        and milvus_client.is_configured()
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="向量化链路未就绪（向量模型或向量库未配置），无法重建索引",
        )

    try:
        plan = import_task_service.reindex_knowledge_base(db, kb_id)
    except import_task_service.ReindexError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
        ) from exc

    dispatched = 0
    for task_id in plan.task_ids:
        try:
            run_reindex_task.delay(task_id)
            dispatched += 1
        except Exception:  # noqa: BLE001 - 队列不可用时如实反馈，不静默丢任务
            log.exception("重建索引任务投递失败：task_id=%s", task_id)
            task = import_task_service.get_by_task_id(db, task_id)
            if task is not None:
                import_task_service.mark_failed(
                    db, task, "任务投递失败：消息队列不可用"
                )
    if plan.task_ids and dispatched == 0:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="任务队列不可用，请稍后重试或联系管理员检查 Redis / Celery worker",
        )

    log.info(
        "[重建索引] 已受理 kb_id=%s batch=%s 投递=%s 跳过音视频=%s",
        kb_id, plan.batch_id, dispatched, plan.skipped_media,
    )
    return ReindexResponse(
        batch_id=plan.batch_id,
        total=len(plan.task_ids),
        dispatched=dispatched,
        skipped_media=plan.skipped_media,
    )


@router.get(
    "/{kb_id}/reindex/status",
    response_model=ImportBatchSummary,
    summary="查询重建索引批次进度",
)
def get_reindex_status(
    kb_id: int,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
    ctx: PermissionDep,
    batch_id: str = Query(..., description="重建批次标识（reindex 接口返回的 batch_id）"),
) -> ImportBatchSummary:
    """复用导入批次汇总：重建任务与导入任务同表同状态机，聚合口径完全一致。"""
    _kb_or_404(db, kb_id, ctx)
    return ImportBatchSummary.model_validate(
        import_task_service.get_batch_summary(db, kb_id, batch_id)
    )


@router.post(
    "/{kb_id}/documents",
    response_model=ImportTaskCreateResponse,
    status_code=status.HTTP_202_ACCEPTED,
    summary="导入知识文档",
)
def import_knowledge_documents(
    kb_id: int,
    db: Annotated[Session, Depends(get_db)],
    user: Annotated[User, Depends(get_current_active_user)],
    ctx: PermissionDep,
    files: list[UploadFile] = File(default=[], description="上传的文件列表"),
    url: Optional[str] = Form(default=None, description="网页链接"),
    config: str = Form(default="{}", description="解析与索引配置（JSON 字符串）"),
    relative_paths: str = Form(
        default="",
        description="文件夹上传时与 files 一一对应的浏览器相对路径（JSON 数组）",
    ),
) -> ImportTaskCreateResponse:
    """接收上传文件、登记导入任务后立即返回，文档解析在后台异步执行。

    **可见范围只有知识库一个入口**：导入的文档一律跟随所属知识库的可见性
    （任务行不写任何范围标签），所以这里没有 scope/visibility 参数。
    原先那套"逐批指定范围"的入口已移除 —— 它允许指定得比知识库更宽，
    会把一批文档放出库之外。
    """
    kb = _kb_or_404(db, kb_id, ctx)
    # 上传是内容写操作：owner / editor 成员 / 超管；同租户但无写权限的成员只读
    # （"能读"来自可见范围，不是成员身份 —— 已无 viewer 这一档，见 KB_ROLE_EDITOR）
    if not permission_service.can_write_kb(db, kb, ctx):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="没有向该知识库上传文档的权限（需要所有者或编辑者角色）",
        )

    if not files and not (url and url.strip()):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="请至少上传一个文件或输入一个网页链接",
        )

    # 上传是慢请求且占磁盘：按 (租户, 用户) 限制提交频率，避免一次脚本刷爆队列
    enforce_rate_limit(
        f"kb-upload:{int(ctx.tenant_id or 1)}:{int(user.id)}",
        limiter=get_kb_upload_limiter(),
    )
    max_files = max(1, int(settings.KNOWLEDGE_UPLOAD_MAX_FILES or 1))
    if len(files) > max_files:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"单次最多上传 {max_files} 个文件，当前 {len(files)} 个",
        )

    has_url = bool(url and url.strip())
    try:
        parsed_config = json.loads(config or "{}")
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail="config 必须是合法 JSON") from exc
    if not isinstance(parsed_config, dict):
        raise HTTPException(status_code=400, detail="config 必须是 JSON 对象")

    # 一次上传可能同时带文件和链接，两条链路消费的是互不重叠的配置：
    # 按来源各取自己那一份，任何两边都不消费的键直接拒绝，而不是静默忽略。
    try:
        url_config = (
            import_capabilities.split_config(parsed_config, modality="url")
            if has_url
            else {}
        )
        file_config = (
            import_capabilities.split_config(parsed_config, modality="file")
            if files
            else {}
        )
        import_capabilities.reject_unconsumed_keys(
            parsed_config, has_url=has_url, has_files=bool(files)
        )
        if has_url:
            url_config = url_crawler.validate_url_config(url_config)
        file_config = import_capabilities.validate_file_config(file_config)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    file_config_json = json.dumps(file_config, ensure_ascii=False)

    relative_list: Optional[list[str]] = None
    if relative_paths.strip():
        try:
            parsed_paths = json.loads(relative_paths)
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail="relative_paths 必须是合法 JSON") from exc
        if not isinstance(parsed_paths, list) or not all(
            isinstance(item, str) for item in parsed_paths
        ):
            raise HTTPException(status_code=400, detail="relative_paths 必须是字符串数组")
        if len(parsed_paths) != len(files):
            raise HTTPException(
                status_code=400,
                detail="relative_paths 数量必须与上传文件数量一致",
            )
        relative_list = parsed_paths

    url_source: Optional[UrlSource] = None
    parent_task: Optional[KnowledgeImportTask] = None
    batch_id = uuid.uuid4().hex
    if has_url:
        try:
            normalized_url = url_crawler.validate_url(
                url, allow_private_hosts=settings.URL_ALLOW_PRIVATE_HOSTS
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        frequency = str(url_config.get("syncFrequency", "manual"))
        url_source = UrlSource(
            kb_id=kb_id,
            root_url=normalized_url,
            config=json.dumps(url_config, ensure_ascii=False),
            sync_frequency=frequency,
            enabled=True,
            batch_id=batch_id,
            next_sync_at=url_crawler.next_sync_at(frequency),
        )
        db.add(url_source)
        db.flush()
        parent_task = import_task_service.create_url_parent_task(
            db,
            url_source,
            batch_id=batch_id,
        )

    # 存储适配器：local（默认）/ minio 由 STORAGE_TYPE 决定，业务无感知。
    # MinIO 不可用时明确 503（不静默降级，避免数据落错位置）
    try:
        storage = get_storage()
    except StorageUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"文件存储暂不可用：{exc}",
        ) from exc

    tasks = []
    skipped: list[SkippedFile] = []
    # 已写入存储的对象键：任务行还没 commit 就出错时把它们删掉，别留孤儿文件
    written_keys: list[str] = []

    try:
        for file_index, file in enumerate(files):
            filename = file.filename or ""
            folder_parts: list[str] = []
            display_filename = filename
            if relative_list is not None:
                try:
                    folder_parts, display_filename = _parse_upload_relative_path(
                        relative_list[file_index], filename
                    )
                except ValueError as exc:
                    skipped.append(SkippedFile(filename=filename, reason=str(exc)))
                    continue

            reason = document_formats.rejection_reason(filename)
            if reason:
                # 一批里有一个格式不支持，不该让其余文件也进不来——
                # 记下原因跳过，最后在响应里逐个告诉前端
                log.info("跳过不支持的文件：%s（%s）", filename, reason)
                skipped.append(SkippedFile(filename=filename, reason=reason))
                continue

            task_id = uuid.uuid4().hex
            safe_name = Path(display_filename).name
            # 租户隔离的对象键（local 驱动即相对路径，minio 即对象名）
            object_key = build_object_key(
                tenant_id=ctx.tenant_id, kb_id=kb_id,
                task_id=task_id, filename=safe_name,
            )

            max_file_bytes = max(0, int(settings.KNOWLEDGE_UPLOAD_MAX_FILE_BYTES or 0))
            declared_size = int(getattr(file, "size", 0) or 0)
            if max_file_bytes and declared_size > max_file_bytes:
                skipped.append(
                    SkippedFile(
                        filename=filename,
                        reason=(
                            f"文件超过服务端上限 "
                            f"{max_file_bytes // (1024 * 1024)}MB"
                        ),
                    )
                )
                continue

            reader = _LimitedHashReader(file.file, max_file_bytes)
            try:
                # 分块流式写入（不整读内存）：local=分块拷贝到本地规范路径，
                # minio=分片上传到对象存储。reader 以实际读到的字节数校验上限，
                # 同时算出内容哈希，供导入去重使用。
                stored = storage.save_stream(
                    reader, key=object_key,
                    content_type=file.content_type or "",
                )
                written_keys.append(object_key)
                file_size = stored.size
                content_hash = reader.hexdigest
            except UploadLimitExceeded as exc:
                log.info("上传文件超过服务端上限：%s（%s）", filename, exc)
                try:
                    storage.delete(object_key)
                except Exception:  # noqa: BLE001 - 清理失败只记日志
                    log.warning("清理超限的半成品对象失败：%s", object_key, exc_info=True)
                skipped.append(SkippedFile(filename=filename, reason=str(exc)))
                continue
            except Exception as exc:  # noqa: BLE001 - 存储失败逐文件跳过
                log.exception("上传文件写入存储失败：%s", filename)
                try:
                    storage.delete(object_key)
                except Exception:  # noqa: BLE001 - 清理失败只记日志
                    log.warning("清理失败的上传对象失败：%s", object_key, exc_info=True)
                skipped.append(
                    SkippedFile(
                        filename=filename, reason=f"文件保存失败：{type(exc).__name__}"
                    )
                )
                continue

            # 内容去重：同一知识库里已经有相同内容（未失败）时直接跳过，
            # 避免重复向量化、重复生成概览/图谱，也避免检索结果出现两份。
            duplicate = db.scalar(
                select(KnowledgeImportTask)
                .where(
                    KnowledgeImportTask.kb_id == kb_id,
                    KnowledgeImportTask.content_hash == content_hash,
                    KnowledgeImportTask.status != IMPORT_STATUS_FAILED,
                )
                .order_by(KnowledgeImportTask.id.desc())
                .limit(1)
            )
            if duplicate is not None:
                try:
                    storage.delete(object_key)
                except Exception:  # noqa: BLE001 - 清理失败只记日志
                    log.warning("清理重复上传对象失败：%s", object_key, exc_info=True)
                skipped.append(
                    SkippedFile(
                        filename=display_filename,
                        reason=f"内容与已导入文档「{duplicate.filename}」重复，已跳过",
                    )
                )
                continue

            # local 驱动下 source_path 继续记绝对路径（兼容一切旧读取方）；
            # minio 驱动下记对象键（读取统一走 resolve_source_path）
            from app.services.storage.local import LocalStorage

            source_path = (
                storage.local_path(object_key)
                if isinstance(storage, LocalStorage)
                else object_key
            )
            # 只为真正会创建任务的文件建目录，重复/失败文件不会留下空目录
            folder_id = (
                _ensure_upload_folder_chain(db, kb, folder_parts)
                if folder_parts
                else None
            )

            tasks.append(
                import_task_service.create_task(
                    db,
                    kb_id=kb_id,
                    batch_id=batch_id,
                    task_id=task_id,
                    filename=display_filename,
                    file_size=file_size,
                    source_path=source_path,
                    # 解析产物前缀（对象节点 key）：worker 解析完整目录上传到这里
                    output_dir=parsed_store.task_prefix(kb_id=kb_id, task_id=task_id),
                    config=file_config_json,
                    tenant_id=ctx.tenant_id,
                    owner_id=user.id,
                    storage_key=object_key,
                    storage_driver=storage.driver,
                    content_hash=content_hash,
                    folder_id=folder_id,
                )
            )

        # 一个都没登记成功：只有 URL 时允许由 URL 来源任务负责后续抓取。
        if not tasks and url_source is None:
            # 全部因为“内容已存在”被跳过不算失败：返回成功提示，避免用户
            # 看到红色“上传失败”又反复重传。
            if skipped and all("重复" in item.reason for item in skipped):
                db.commit()
                return ImportTaskCreateResponse(
                    message="文件内容已存在，本次未重复导入",
                    batch_id=batch_id,
                    tasks=[],
                    skipped=skipped,
                    progress_url=f"/knowledge/{kb_id}/import-batches/{batch_id}",
                )
            detail = "；".join(f"{s.filename}：{s.reason}" for s in skipped)
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=detail or "没有可导入的文件",
            )

        # 任务全部登记成功后再提交，避免中途报错留下半批记录。
        # 必须先 commit 再投递，否则 worker 可能先跑起来却查不到任务行
        db.commit()
    except Exception:
        # commit 之前出任何问题，把这一批已经写入存储的对象清掉
        db.rollback()
        for key in written_keys:
            try:
                storage.delete(key)
            except Exception:  # noqa: BLE001 - 清理失败只记日志
                log.warning("回滚清理存储对象失败：%s", key, exc_info=True)
        raise

    dispatched, failed = [], []
    if url_source is not None:
        try:
            run_url_source.delay(url_source.id, batch_id)
            dispatched.append(url_source)
        except Exception as exc:  # noqa: BLE001 - queue outage is reported consistently
            log.exception("URL 抓取任务投递失败：source_id=%s", url_source.id)
            import_task_service.fail_url_batch(
                db,
                source_id=url_source.id,
                batch_id=batch_id,
                message=f"任务投递失败：{type(exc).__name__}: {exc}",
            )
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="任务队列不可用，请稍后重试或联系管理员检查 Redis / Celery worker",
            ) from exc
    for task in tasks:
        try:
            run_import_task.delay(task.task_id)
            dispatched.append(task)
        except Exception as exc:  # noqa: BLE001 - 队列不可用时降级为失败任务
            log.exception("导入任务投递失败：task_id=%s", task.task_id)
            import_task_service.mark_failed(
                db, task, f"任务投递失败，消息队列不可用：{type(exc).__name__}: {exc}"
            )
            failed.append(task)

    # 一条都没投出去，说明队列整体不可用：**整批回滚**再报错。
    # 任务行与上传对象都已落库/落存储（commit 在投递之前，见上），直接报 503 会把它们
    # 留成「N 条 failed 任务 + N 个存储孤儿对象」（实测 Redis 挂掉时留下 6 条）——
    # 既污染任务列表，又白占存储，用户还得自己删。部分成功（dispatched 非空）时**不回收**：
    # 那时用户需要知道具体哪几个没提交上去。
    if not dispatched:
        for task in tasks:
            try:
                db.delete(task)
            except Exception:  # noqa: BLE001 - 回滚尽力而为，不能盖住原始的 503
                log.warning("回滚失败任务行出错：task_id=%s", task.task_id, exc_info=True)
        try:
            db.commit()
        except Exception:  # noqa: BLE001
            db.rollback()
            log.warning("回滚失败任务行提交失败", exc_info=True)
        for key in written_keys:
            try:
                storage.delete(key)
            except Exception:  # noqa: BLE001
                log.warning("回滚清理存储对象失败：%s", key, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="任务队列不可用，本次上传已回滚，请稍后重试或联系管理员检查 Redis / Celery worker",
        )

    message = "导入任务已提交，正在后台解析"
    parts: list[str] = []
    if failed:
        parts.append(f"{len(failed)} 个投递失败")
    if skipped:
        parts.append(f"{len(skipped)} 个文件已跳过")
    if url_source is not None:
        parts.append("URL 抓取任务已提交")
    if parts:
        message = f"{len(dispatched)} 个任务已提交，" + "，".join(parts)

    return ImportTaskCreateResponse(
        message=message,
        batch_id=batch_id,
        tasks=[ImportTask.model_validate(t) for t in tasks],
        url_source_id=url_source.id if url_source else None,
        parent_task_id=parent_task.task_id if parent_task else None,
        progress_url=f"/knowledge/{kb_id}/import-batches/{batch_id}",
        skipped=skipped,
    )


@router.get(
    "/{kb_id}/import-capabilities",
    response_model=ImportCapabilitiesResponse,
    summary="获取知识导入能力清单",
)
def list_import_capabilities(
    kb_id: int,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
    ctx: PermissionDep,
) -> ImportCapabilitiesResponse:
    _kb_or_404(db, kb_id, ctx)
    return ImportCapabilitiesResponse(items=import_capabilities.import_capabilities())


@router.get(
    "/{kb_id}/url-config-options",
    response_model=UrlConfigOptionsResponse,
    summary="获取 URL 高级配置支持情况",
)
def list_url_config_options(
    kb_id: int,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
    ctx: PermissionDep,
) -> UrlConfigOptionsResponse:
    _kb_or_404(db, kb_id, ctx)
    return UrlConfigOptionsResponse(items=url_crawler.url_config_options())


@router.get(
    "/{kb_id}/url-sources",
    response_model=list[UrlSourceResponse],
    summary="获取 URL 来源列表",
)
def list_url_sources(
    kb_id: int,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
    ctx: PermissionDep,
) -> list[UrlSourceResponse]:
    _kb_or_404(db, kb_id, ctx)
    sources = db.scalars(
        select(UrlSource).where(UrlSource.kb_id == kb_id).order_by(UrlSource.id.desc())
    ).all()
    return [UrlSourceResponse.model_validate(source) for source in sources]


@router.get(
    "/{kb_id}/url-sources/{source_id}",
    response_model=UrlSourceResponse,
    summary="获取 URL 来源详情",
)
def get_url_source(
    kb_id: int,
    source_id: int,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
    ctx: PermissionDep,
) -> UrlSourceResponse:
    source = _source_or_404(db, kb_id, source_id, ctx)
    return UrlSourceResponse.model_validate(source)


@router.patch(
    "/{kb_id}/url-sources/{source_id}",
    response_model=UrlSourceResponse,
    summary="修改 URL 来源配置",
)
def update_url_source(
    kb_id: int,
    source_id: int,
    source_in: UrlSourceUpdate,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
    ctx: PermissionDep,
) -> UrlSourceResponse:
    source = _source_or_404(db, kb_id, source_id, ctx, require_manage=True)
    if source_in.root_url is not None:
        try:
            source.root_url = url_crawler.validate_url(
                source_in.root_url, allow_private_hosts=settings.URL_ALLOW_PRIVATE_HOSTS
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    if source_in.config is not None:
        try:
            parsed = json.loads(source_in.config)
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail="config 必须是合法 JSON") from exc
        if not isinstance(parsed, dict):
            raise HTTPException(status_code=400, detail="config 必须是 JSON 对象")
        try:
            parsed = url_crawler.validate_url_config(parsed)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        source.config = json.dumps(parsed, ensure_ascii=False)
    if source_in.sync_frequency is not None:
        source.sync_frequency = source_in.sync_frequency
        source.next_sync_at = url_crawler.next_sync_at(source.sync_frequency)
    db.commit()
    db.refresh(source)
    return UrlSourceResponse.model_validate(source)


@router.post(
    "/{kb_id}/url-sources/{source_id}/enable",
    response_model=UrlSourceResponse,
    summary="启用 URL 来源",
)
def enable_url_source(
    kb_id: int,
    source_id: int,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
    ctx: PermissionDep,
) -> UrlSourceResponse:
    source = _source_or_404(db, kb_id, source_id, ctx, require_manage=True)
    source.enabled = True
    db.commit()
    db.refresh(source)
    return UrlSourceResponse.model_validate(source)


@router.post(
    "/{kb_id}/url-sources/{source_id}/disable",
    response_model=UrlSourceResponse,
    summary="禁用 URL 来源",
)
def disable_url_source(
    kb_id: int,
    source_id: int,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
    ctx: PermissionDep,
) -> UrlSourceResponse:
    source = _source_or_404(db, kb_id, source_id, ctx, require_manage=True)
    source.enabled = False
    db.commit()
    db.refresh(source)
    return UrlSourceResponse.model_validate(source)


@router.post(
    "/{kb_id}/url-sources/{source_id}/sync",
    response_model=ImportTaskCreateResponse,
    status_code=status.HTTP_202_ACCEPTED,
    summary="手动同步 URL 来源",
)
def sync_url_source(
    kb_id: int,
    source_id: int,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
    ctx: PermissionDep,
) -> ImportTaskCreateResponse:
    # 写操作（触发抓取）：先按钥匙包与管理权限校验，再走原锁逻辑
    _source_or_404(db, kb_id, source_id, ctx, require_manage=True)
    source = db.scalar(
        select(UrlSource)
        .where(UrlSource.id == source_id, UrlSource.kb_id == kb_id)
        .with_for_update()
    )
    if source is None:
        raise HTTPException(status_code=404, detail="URL 来源不存在")
    if not source.enabled:
        raise HTTPException(status_code=409, detail="URL 来源已禁用")
    if source.active_batch_id:
        raise HTTPException(status_code=409, detail="该 URL 来源已有同步任务正在运行")
    batch_id = uuid.uuid4().hex
    source.next_sync_at = None
    parent_task = import_task_service.create_url_parent_task(
        db,
        source,
        batch_id=batch_id,
    )
    db.commit()
    try:
        run_url_source.delay(source.id, batch_id)
    except Exception as exc:  # noqa: BLE001 - queue failure to caller
        import_task_service.fail_url_batch(
            db,
            source_id=source.id,
            batch_id=batch_id,
            message=f"任务投递失败：{type(exc).__name__}: {exc}",
        )
        raise HTTPException(status_code=503, detail="任务队列不可用") from exc
    return ImportTaskCreateResponse(
        message="URL 同步任务已提交，正在后台抓取",
        batch_id=batch_id,
        tasks=[],
        url_source_id=source.id,
        parent_task_id=parent_task.task_id,
        progress_url=f"/knowledge/{kb_id}/import-batches/{batch_id}",
    )


@router.delete(
    "/{kb_id}/url-sources/{source_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="禁用 URL 来源",
)
def delete_url_source(
    kb_id: int,
    source_id: int,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
    ctx: PermissionDep,
) -> None:
    source = _source_or_404(db, kb_id, source_id, ctx, require_manage=True)
    source.enabled = False
    db.commit()


@router.get(
    "/{kb_id}/url-sources/{source_id}/pages",
    response_model=UrlPageListResponse,
    summary="获取 URL 来源页面",
)
def list_url_pages(
    kb_id: int,
    source_id: int,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
    ctx: PermissionDep,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    status_filter: Optional[str] = Query(default=None, alias="status"),
    keyword: Optional[str] = Query(default=None, max_length=200),
) -> UrlPageListResponse:
    source = _source_or_404(db, kb_id, source_id, ctx)
    filters = [UrlPage.source_id == source_id]
    if status_filter:
        filters.append(UrlPage.status == status_filter)
    if keyword:
        filters.append(UrlPage.canonical_url.contains(keyword))
    stmt = select(UrlPage).where(*filters)
    total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    items = db.scalars(
        stmt.order_by(UrlPage.updated_at.desc()).offset((page - 1) * page_size).limit(page_size)
    ).all()
    page_items = []
    for item in items:
        response = UrlPageResponse.model_validate(item)
        response.has_snapshot = url_crawler.snapshot_exists(source_id, item.content_hash)
        page_items.append(response)
    return UrlPageListResponse(
        items=page_items,
        total=total,
        page=page,
        page_size=page_size,
    )


@router.get(
    "/{kb_id}/url-sources/{source_id}/pages/{page_id}/snapshot",
    summary="获取 URL 页面的原始 HTML 快照",
)
def get_url_page_snapshot(
    kb_id: int,
    source_id: int,
    page_id: int,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
    ctx: PermissionDep,
    download: bool = Query(default=False, description="true 时按附件下载返回"),
) -> FileResponse:
    """返回抓取当时保存的原始 HTML，供引用溯源比对。

    快照来自任意的第三方网站，绝不能在本站源内渲染执行：默认响应带
    `CSP: sandbox`（无脚本、不透明源）；前端展示时再套一层 iframe sandbox
    双保险。带 download=1 时走附件下载，由用户在本地自行打开。
    """
    source = _source_or_404(db, kb_id, source_id, ctx)
    page = db.scalar(
        select(UrlPage).where(UrlPage.id == page_id, UrlPage.source_id == source_id)
    )
    if page is None:
        raise HTTPException(status_code=404, detail="URL 页面不存在")
    if not url_crawler.snapshot_exists(source_id, page.content_hash):
        raise HTTPException(status_code=404, detail="该页面没有已保存的快照")
    # 快照在对象存储里：snapshot_file 会按需取回本地，取不到按 404 处理
    snapshot = url_crawler.snapshot_file(source_id, page.content_hash)
    if snapshot is None:
        raise HTTPException(status_code=404, detail="该页面没有已保存的快照")
    headers = {"Content-Security-Policy": "sandbox"}
    if download:
        headers["Content-Disposition"] = f'attachment; filename="snapshot-{page.id}.html"'
    return FileResponse(snapshot, media_type="text/html", headers=headers)


@router.get(
    "/{kb_id}/import-batches/{batch_id}",
    response_model=ImportBatchSummary,
    summary="获取导入批次进度",
)
def get_import_batch(
    kb_id: int,
    batch_id: str,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
    ctx: PermissionDep,
) -> ImportBatchSummary:
    _kb_or_404(db, kb_id, ctx)
    summary = import_task_service.get_batch_summary(db, kb_id, batch_id)
    if summary["created_at"] is None:
        raise HTTPException(status_code=404, detail="导入批次不存在")
    return ImportBatchSummary.model_validate(summary)


@router.get(
    "/{kb_id}/import-tasks",
    response_model=ImportTaskListResponse,
    summary="获取知识库导入任务列表",
)
def list_knowledge_import_tasks(
    kb_id: int,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
    ctx: PermissionDep,
    page: int = Query(default=1, ge=1, description="页码"),
    page_size: int = Query(default=10, ge=1, le=100, description="每页数量"),
    batch_id: Optional[str] = Query(default=None, max_length=32),
    url_source_id: Optional[int] = Query(default=None, ge=1),
    task_status: Optional[str] = Query(default=None, alias="status"),
    include_parent: bool = Query(default=True),
) -> ImportTaskListResponse:
    """任务列表的可见性 = 知识库可见（钥匙包判定）；另允许「我上传的」始终可见。

    库可见时**还要叠加任务级过滤**：任务上传时选过范围（visibility / scope_id
    有值）的话，它的可见性覆盖库级设置。以前这里不加任务级条件，于是公开库里
    的「仅自己可见」文档会出现在同租户任何人的列表里（文件名 / 元数据泄露）。
    """
    kb = _kb_or_404(db, kb_id, ctx)
    kb_visible = ctx.can_read_row(
        tenant_id=kb.tenant_id, visibility=kb.visibility,
        scope_id=kb.scope_id, owner_id=kb.owner_id,
    )
    extra = None
    if not kb_visible:
        # 库不可见（SCOPE/PRIVATE 挡住了）：仍放行「我自己上传的文档」
        extra = [KnowledgeImportTask.owner_id == ctx.user_id]
    elif not ctx.is_superuser:
        # 库可见且非超管：叠加任务级可见条件 —— 公开/无标签 或 组织范围内 或
        # 本人上传。超管不加（与 can_read_row 对超管的语义一致）。
        from sqlalchemy import and_

        task_visible = or_(
            KnowledgeImportTask.visibility.is_(None),
            KnowledgeImportTask.visibility == VISIBILITY_PUBLIC_TENANT,
        )
        if ctx.org_scopes:
            task_visible = or_(
                task_visible,
                and_(
                    KnowledgeImportTask.visibility == VISIBILITY_SCOPE,
                    KnowledgeImportTask.scope_id.in_(ctx.org_scopes),
                ),
            )
        task_visible = or_(task_visible, KnowledgeImportTask.owner_id == ctx.user_id)
        extra = [task_visible]

    items, total = import_task_service.list_by_kb(
        db,
        kb_id,
        page=page,
        page_size=page_size,
        batch_id=batch_id,
        url_source_id=url_source_id,
        status=task_status,
        include_parent=include_parent,
        extra_conditions=extra,
    )
    return ImportTaskListResponse(
        items=[ImportTask.model_validate(t) for t in items],
        total=total,
        page=page,
        page_size=page_size,
    )


@router.get(
    "/{kb_id}/import-tasks/{task_id}",
    response_model=ImportTask,
    summary="获取单个导入任务",
)
def get_knowledge_import_task(
    kb_id: int,
    task_id: str,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
    ctx: PermissionDep,
) -> ImportTask:
    """解析结果页按 task_id 直接取任务本体（文件名、状态、结果摘要、图谱统计）。

    可见性判定与结果详情 / 原文下载完全一致，都走 `_task_or_404`。
    """
    task = _task_or_404(db, kb_id, task_id, ctx)
    return ImportTask.model_validate(task)


# ── 目录文件夹 ──────────────────────────────────────────────────────────────


def _folder_or_404(db: Session, kb_id: int, folder_id: int) -> KnowledgeFolder:
    folder = db.get(KnowledgeFolder, folder_id)
    if folder is None or folder.kb_id != kb_id:
        raise HTTPException(status_code=404, detail="文件夹不存在")
    return folder


def _require_kb_write(db: Session, kb, ctx) -> None:
    if not permission_service.can_write_kb(db, kb, ctx):
        raise HTTPException(
            status_code=403,
            detail="没有修改该知识库目录的权限（需要所有者或编辑者角色）",
        )


def _folder_parent_id(db: Session, kb_id: int, folder_id: Optional[int]) -> Optional[int]:
    if folder_id is None:
        return None
    _folder_or_404(db, kb_id, folder_id)
    return folder_id


def _folder_name_taken(
    db: Session,
    kb_id: int,
    name: str,
    *,
    parent_id: Optional[int],
    exclude_id: Optional[int] = None,
) -> bool:
    """同一父目录下文件夹名唯一（不区分大小写）。

    不同父目录允许同名（例如不同课程下都有「第一章」），
    否则上传本地目录树时无法保留真实层级。
    """
    stmt = select(KnowledgeFolder.id).where(
        KnowledgeFolder.kb_id == kb_id,
        func.lower(KnowledgeFolder.name) == name.lower(),
    )
    if parent_id is None:
        stmt = stmt.where(KnowledgeFolder.parent_id.is_(None))
    else:
        stmt = stmt.where(KnowledgeFolder.parent_id == parent_id)
    if exclude_id is not None:
        stmt = stmt.where(KnowledgeFolder.id != exclude_id)
    return db.scalar(stmt.limit(1)) is not None


_UPLOAD_FOLDER_MAX_DEPTH = 16
_UPLOAD_FOLDER_NAME_MAX = 128


def _parse_upload_relative_path(raw: str, fallback_name: str) -> tuple[list[str], str]:
    """把浏览器 webkitRelativePath 拆成（目录段, 文件名）。

    只接受相对路径：拒绝绝对路径和 `..`，避免通过上传目录越界。
    """
    text = str(raw or "").replace("\\", "/").strip()
    if text.startswith("/"):
        raise ValueError("相对路径不能以 / 开头")
    parts = [part.strip() for part in text.split("/") if part and part != "."]
    if any(part == ".." for part in parts):
        raise ValueError("相对路径不能包含 ..")
    if not parts:
        parts = [Path(fallback_name).name or "未命名文件"]
    if len(parts) > _UPLOAD_FOLDER_MAX_DEPTH + 1:
        raise ValueError(f"目录层级过深（最多 {_UPLOAD_FOLDER_MAX_DEPTH} 层）")
    file_name = Path(parts[-1]).name or Path(fallback_name).name or "未命名文件"
    folders = []
    for part in parts[:-1]:
        if len(part) > _UPLOAD_FOLDER_NAME_MAX:
            raise ValueError(f"文件夹名过长（最多 {_UPLOAD_FOLDER_NAME_MAX} 字符）")
        folders.append(part)
    return folders, file_name


def _ensure_upload_folder_chain(
    db: Session, kb: Any, folders: list[str]
) -> Optional[int]:
    """按上传相对路径逐级查找/创建目录，返回最深层 folder_id。"""
    parent_id: Optional[int] = None
    for name in folders:
        folder = db.scalar(
            select(KnowledgeFolder)
            .where(
                KnowledgeFolder.kb_id == kb.id,
                KnowledgeFolder.parent_id == parent_id
                if parent_id is not None
                else KnowledgeFolder.parent_id.is_(None),
                func.lower(KnowledgeFolder.name) == name.lower(),
            )
            .order_by(KnowledgeFolder.id.asc())
            .limit(1)
        )
        if folder is None:
            folder = KnowledgeFolder(
                tenant_id=kb.tenant_id,
                kb_id=kb.id,
                parent_id=parent_id,
                name=name,
            )
            try:
                with db.begin_nested():
                    db.add(folder)
                    db.flush()
            except IntegrityError:
                folder = db.scalar(
                    select(KnowledgeFolder)
                    .where(
                        KnowledgeFolder.kb_id == kb.id,
                        KnowledgeFolder.parent_id == parent_id
                        if parent_id is not None
                        else KnowledgeFolder.parent_id.is_(None),
                        func.lower(KnowledgeFolder.name) == name.lower(),
                    )
                    .order_by(KnowledgeFolder.id.asc())
                    .limit(1)
                )
                if folder is None:
                    raise
        parent_id = folder.id
    return parent_id


@router.get(
    "/{kb_id}/folders",
    response_model=list[KnowledgeFolderOut],
    summary="列出知识库目录文件夹",
)
def list_knowledge_folders(
    kb_id: int,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
    ctx: PermissionDep,
) -> list[KnowledgeFolderOut]:
    _kb_or_404(db, kb_id, ctx)
    rows = db.scalars(
        select(KnowledgeFolder)
        .where(KnowledgeFolder.kb_id == kb_id)
        .order_by(KnowledgeFolder.sort_order.asc(), KnowledgeFolder.id.asc())
    ).all()
    return [KnowledgeFolderOut.model_validate(row) for row in rows]


@router.post(
    "/{kb_id}/folders",
    response_model=KnowledgeFolderOut,
    status_code=status.HTTP_201_CREATED,
    summary="新建目录文件夹",
)
def create_knowledge_folder(
    kb_id: int,
    payload: KnowledgeFolderCreate,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
    ctx: PermissionDep,
) -> KnowledgeFolderOut:
    kb = _kb_or_404(db, kb_id, ctx)
    _require_kb_write(db, kb, ctx)
    parent_id = _folder_parent_id(db, kb_id, payload.parent_id)
    name = payload.name.strip()
    if _folder_name_taken(db, kb_id, name, parent_id=parent_id):
        raise HTTPException(status_code=409, detail="文件夹名称已存在")
    folder = KnowledgeFolder(
        tenant_id=kb.tenant_id,
        kb_id=kb_id,
        parent_id=parent_id,
        name=name,
    )
    db.add(folder)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail="文件夹名称已存在") from exc
    db.refresh(folder)
    return KnowledgeFolderOut.model_validate(folder)


@router.patch(
    "/{kb_id}/folders/{folder_id}",
    response_model=KnowledgeFolderOut,
    summary="重命名 / 移动目录文件夹",
)
def update_knowledge_folder(
    kb_id: int,
    folder_id: int,
    payload: KnowledgeFolderUpdate,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
    ctx: PermissionDep,
) -> KnowledgeFolderOut:
    kb = _kb_or_404(db, kb_id, ctx)
    _require_kb_write(db, kb, ctx)
    folder = _folder_or_404(db, kb_id, folder_id)

    if payload.name is not None:
        folder.name = payload.name.strip()
    next_parent_id = folder.parent_id
    if "parent_id" in payload.model_fields_set:
        if payload.parent_id == folder.id:
            raise HTTPException(status_code=400, detail="文件夹不能移动到自身")
        parent_id = _folder_parent_id(db, kb_id, payload.parent_id)
        # 防止把父文件夹移到自己的子目录下
        cursor = parent_id
        while cursor is not None:
            if cursor == folder.id:
                raise HTTPException(status_code=400, detail="不能移动到自己的子文件夹")
            parent = db.get(KnowledgeFolder, cursor)
            cursor = parent.parent_id if parent is not None else None
        folder.parent_id = parent_id
        next_parent_id = parent_id
    if payload.sort_order is not None:
        folder.sort_order = payload.sort_order
    if _folder_name_taken(
        db, kb_id, folder.name, parent_id=next_parent_id, exclude_id=folder.id
    ):
        raise HTTPException(status_code=409, detail="文件夹名称已存在")
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail="文件夹名称已存在") from exc
    db.refresh(folder)
    return KnowledgeFolderOut.model_validate(folder)


@router.delete(
    "/{kb_id}/folders/{folder_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="删除空目录文件夹",
)
def delete_knowledge_folder(
    kb_id: int,
    folder_id: int,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
    ctx: PermissionDep,
) -> None:
    kb = _kb_or_404(db, kb_id, ctx)
    _require_kb_write(db, kb, ctx)
    folder = _folder_or_404(db, kb_id, folder_id)
    has_child = db.scalar(
        select(func.count()).select_from(KnowledgeFolder).where(
            KnowledgeFolder.parent_id == folder.id
        )
    )
    has_task = db.scalar(
        select(func.count()).select_from(KnowledgeImportTask).where(
            KnowledgeImportTask.folder_id == folder.id
        )
    )
    if int(has_child or 0) or int(has_task or 0):
        raise HTTPException(status_code=409, detail="文件夹非空，请先移动其中内容")
    db.delete(folder)
    db.commit()


@router.patch(
    "/{kb_id}/import-tasks/{task_id}/move",
    response_model=ImportTask,
    summary="移动文档到目录文件夹",
)
def move_knowledge_import_task(
    kb_id: int,
    task_id: str,
    payload: MoveImportTaskIn,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
    ctx: PermissionDep,
) -> ImportTask:
    kb = _kb_or_404(db, kb_id, ctx)
    _require_kb_write(db, kb, ctx)
    task = _task_or_404(db, kb_id, task_id, ctx)
    task.folder_id = _folder_parent_id(db, kb_id, payload.folder_id)
    if payload.sort_order is not None:
        task.sort_order = payload.sort_order
    db.commit()
    db.refresh(task)
    return ImportTask.model_validate(task)


@router.get(
    "/{kb_id}/import-tasks/{task_id}/chunks",
    response_model=ChunkListOut,
    summary="列出导入任务的分块",
)
def list_knowledge_chunks(
    kb_id: int,
    task_id: str,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
    ctx: PermissionDep,
    page: int = Query(default=1, ge=1, description="页码"),
    page_size: int = Query(default=20, ge=1, le=100, description="每页数量"),
    keyword: str = Query(default="", max_length=200, description="搜索分块正文"),
    enabled: Optional[bool] = Query(default=None, description="只看启用/禁用"),
    source: Optional[str] = Query(default=None, description="auto/manual"),
) -> ChunkListOut:
    """分块列表；文档/图片可编辑，音视频只读。"""
    task = _task_or_404(db, kb_id, task_id, ctx)
    kb = knowledge_service.get_by_id(db, kb_id)
    can_write = bool(kb is not None and permission_service.can_write_kb(db, kb, ctx))
    editable = knowledge_chunk_service.is_editable(task) and can_write
    items, total = knowledge_chunk_service.list_chunks(
        db,
        task=task,
        page=page,
        page_size=page_size,
        keyword=keyword,
        enabled=enabled,
        source=source,
    )
    return ChunkListOut(
        items=[ChunkOut.model_validate(item) for item in items],
        total=total,
        page=page,
        page_size=page_size,
        editable=editable,
        read_only_reason=(
            None
            if editable
            else (
                knowledge_chunk_service.read_only_reason(task)
                or "没有编辑该知识库内容的权限"
            )
        ),
    )


@router.get(
    "/{kb_id}/import-tasks/{task_id}/chunks/by-index/{chunk_index}",
    response_model=ChunkOut,
    summary="按切片序号读取完整分块",
)
def get_knowledge_chunk_by_index(
    kb_id: int,
    task_id: str,
    chunk_index: int,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
    ctx: PermissionDep,
) -> ChunkOut:
    """引用溯源「查看完整切片」：来源 payload 只带预览，这里按需取全文。

    已停用的切片也允许读取（历史回答引用过的证据），但不参与检索。
    """
    task = _task_or_404(db, kb_id, task_id, ctx)
    try:
        chunk = knowledge_chunk_service.get_chunk_by_index(
            db, task, chunk_index
        )
    except knowledge_chunk_service.ChunkError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.message) from exc
    return ChunkOut.model_validate(chunk)


@router.post(
    "/{kb_id}/import-tasks/{task_id}/chunks",
    response_model=ChunkOut,
    status_code=status.HTTP_201_CREATED,
    summary="新增自定义分块",
)
def create_knowledge_chunk(
    kb_id: int,
    task_id: str,
    body: ChunkCreateIn,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
    ctx: PermissionDep,
) -> ChunkOut:
    task = _task_or_404(db, kb_id, task_id, ctx)
    kb = _kb_or_404(db, kb_id, ctx)
    if not permission_service.can_write_kb(db, kb, ctx):
        raise HTTPException(status_code=403, detail="没有编辑该知识库内容的权限")
    try:
        chunk = knowledge_chunk_service.create_chunk(
            db, task=task, content=body.content, section=body.section
        )
    except knowledge_chunk_service.ChunkError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.message) from exc
    return ChunkOut.model_validate(chunk)


@router.patch(
    "/{kb_id}/import-tasks/{task_id}/chunks/{chunk_id}",
    response_model=ChunkOut,
    summary="编辑分块或启用/禁用",
)
def update_knowledge_chunk(
    kb_id: int,
    task_id: str,
    chunk_id: int,
    body: ChunkUpdateIn,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
    ctx: PermissionDep,
) -> ChunkOut:
    task = _task_or_404(db, kb_id, task_id, ctx)
    kb = _kb_or_404(db, kb_id, ctx)
    if not permission_service.can_write_kb(db, kb, ctx):
        raise HTTPException(status_code=403, detail="没有编辑该知识库内容的权限")
    try:
        chunk = knowledge_chunk_service.get_chunk(db, task, chunk_id)
        chunk = knowledge_chunk_service.update_chunk(
            db,
            task=task,
            chunk=chunk,
            content=body.content,
            enabled=body.enabled,
            expected_version=body.version,
        )
    except knowledge_chunk_service.ChunkError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.message) from exc
    return ChunkOut.model_validate(chunk)


@router.delete(
    "/{kb_id}/import-tasks/{task_id}/chunks/{chunk_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="删除分块",
)
def delete_knowledge_chunk(
    kb_id: int,
    task_id: str,
    chunk_id: int,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
    ctx: PermissionDep,
) -> None:
    task = _task_or_404(db, kb_id, task_id, ctx)
    kb = _kb_or_404(db, kb_id, ctx)
    if not permission_service.can_write_kb(db, kb, ctx):
        raise HTTPException(status_code=403, detail="没有编辑该知识库内容的权限")
    try:
        chunk = knowledge_chunk_service.get_chunk(db, task, chunk_id)
        knowledge_chunk_service.delete_chunk(db, task=task, chunk=chunk)
    except knowledge_chunk_service.ChunkError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.message) from exc


@router.get(
    "/{kb_id}/import-tasks/{task_id}/result",
    response_model=ImportTaskResultDetail,
    summary="获取导入任务结果详情",
)
def get_import_task_result(
    kb_id: int,
    task_id: str,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
    ctx: PermissionDep,
) -> ImportTaskResultDetail:
    """任务结束后的产物清单：分块/向量数量、使用的模型、图片列表与配图 OCR 内容。"""
    task = _task_or_404(db, kb_id, task_id, ctx)

    result = task.result or {}
    # 旧数据/脏数据兜底：数量取不到留空，模型条目逐个校验形状
    chunk_count = result.get("chunk_count")
    vector_count = result.get("vector_count")
    models = [
        {"purpose": str(item.get("purpose", "")), "model": str(item.get("model", ""))}
        for item in result.get("models") or []
        if isinstance(item, dict)
    ]
    # 内容总结后置任务的状态摘要（旧任务没有这个键，按 None 处理）
    summary_info = result.get("summary") if isinstance(result.get("summary"), dict) else None

    markdown_file = import_task_service.task_markdown_file(task)
    markdown_text = ""
    if markdown_file is not None:
        try:
            markdown_text = markdown_file.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            log.warning("结果详情读取 Markdown 失败：%s", markdown_file, exc_info=True)

    warning = result.get("warning")
    map_row = document_map_service.get_map(db, task.task_id)
    return ImportTaskResultDetail(
        task_id=task.task_id,
        task_type=task.task_type,
        warning=str(warning) if warning else None,
        chunk_count=int(chunk_count) if isinstance(chunk_count, (int, float)) else None,
        vector_count=int(vector_count) if isinstance(vector_count, (int, float)) else None,
        models=models,
        images=[Path(p).name for p in task.image_paths],
        has_markdown=markdown_file is not None,
        has_source=import_task_service.task_source_available(task),
        is_transcript=document_formats.is_audio(task.filename)
        or document_formats.is_video(task.filename),
        ocr_items=import_task_service.extract_picture_texts(markdown_text),
        # 知识概览：列本体 + 状态摘要（弹窗打开时实时取，避开列表缓存）
        summary=task.summary,
        key_points_structured=task.key_points_structured,
        summary_status=str(summary_info.get("status")) if summary_info else None,
        summary_error=(
            str(summary_info.get("error"))
            if summary_info and summary_info.get("error")
            else None
        ),
        # 按需生成的三种产物（知识总结 / 知识图解 / 思维导图）：
        # 只有生成成功过的才带 content，没生成过的键不存在，前端据此显示生成入口
        artifacts=artifact_service.read_artifacts(task),
        # 切分质量摘要：由本轮切分写入 result，旧任务没有这个键则为 None
        chunk_quality=(
            result.get("chunk_quality")
            if isinstance(result.get("chunk_quality"), dict)
            else None
        ),
        map_status=map_row.status if map_row is not None else None,
        suggested_questions=document_map_service.suggest_questions(task, map_row),
    )


@router.post(
    "/{kb_id}/import-tasks/{task_id}/artifacts/{kind}",
    response_model=ImportTaskArtifact,
    summary="按需生成知识总结 / 知识图解 / 思维导图",
)
def generate_import_task_artifact(
    kb_id: int,
    task_id: str,
    kind: str,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
    ctx: PermissionDep,
) -> ImportTaskArtifact:
    """生成一种后置产物。**只生成一次**：已有成功缓存就直接返回，不再调用大模型。

    这三种产物体积大、耗 Token，所以不放在解析阶段自动跑，改由用户在结果详情里
    手动触发。同步执行（与图谱构建端点同一套做法）——一次调用几十秒，前端给加载态。

    失败与跳过**不写缓存**，用户可以直接重试；只有生成成功的才落库。
    """
    if kind not in artifact_service.ARTIFACT_KINDS:
        raise HTTPException(status_code=400, detail=f"未知的产物类型：{kind}")
    task = _task_or_404(db, kb_id, task_id, ctx)

    # 生成产物是内容写动作（要花大模型 Token），只读成员不能触发。
    # _task_or_404 只校验「可见」，这里补上「可写」，否则只有读权限的用户能靠烧 Token
    # 把库里的文档全生成一遍总结。
    kb = _kb_or_404(db, kb_id, ctx)
    if not permission_service.can_write_kb(db, kb, ctx):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="没有该知识库的编辑权限，无法生成内容",
        )

    # 幂等：生成过就直接回缓存。重复点、多端同时点，都只花一次 Token
    cached = artifact_service.read_cached(task, kind)
    if cached is not None:
        return ImportTaskArtifact(**cached)

    markdown_text = ""
    markdown_file = import_task_service.task_markdown_file(task)
    if markdown_file is not None:
        try:
            markdown_text = markdown_file.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            log.warning("产物生成读取 Markdown 失败：%s", markdown_file, exc_info=True)

    outcome = artifact_service.generate_artifact(
        db,
        task_id=task.task_id,
        filename=task.filename,
        markdown=markdown_text,
        kind=kind,
        tenant_id=ctx.tenant_id,
    )
    if outcome.status == summary_service.SUMMARY_STATUS_BUILT:
        artifact_service.store_artifact(task, outcome)
        db.commit()
    return ImportTaskArtifact(**outcome.to_dict())


class ArtifactGenerateRequest(BaseModel):
    """按需生成的选项：用哪个深度思考模型、思考多深。两项都可选。"""

    # 字段名以 model_ 开头（model_id），与 pydantic 的保护命名空间撞车会刷
    # UserWarning；这里显式放开，字段名沿用业务叫法不改
    model_config = ConfigDict(protected_namespaces=())

    model_id: Optional[int] = Field(
        default=None, ge=1, description="模型中心「深度思考」记录的 id；不传用默认记录"
    )
    thinking: Optional[str] = Field(
        default=None, description="思考深度：off / fast / normal / deep；不传按 off"
    )


def _sse_event(event: str, data: dict) -> str:
    """SSE 帧。与 chat.py 的同名工具保持一致，前端可用同一个解析器。"""
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


@router.post(
    "/{kb_id}/import-tasks/{task_id}/artifacts/{kind}/stream",
    summary="流式生成知识总结 / 知识图解 / 思维导图（SSE）",
)
async def stream_import_task_artifact(
    kb_id: int,
    task_id: str,
    kind: str,
    options: ArtifactGenerateRequest,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
    ctx: PermissionDep,
) -> StreamingResponse:
    """流式产出一种后置产物。

    事件：`delta`（增量文本）→ `done`（含最终清洗后的完整内容与 cached 标记）；
    出错走 `error`。

    **只生成一次**：命中缓存时不调模型，把已有内容一次性推完再发 done——
    前端因此只需要一套消费逻辑，不用区分「首次生成」和「读缓存」。
    落库在流结束后用新 Session 完成（依赖注入的 Session 生命周期到不了流内部）。
    """
    if kind not in artifact_service.ARTIFACT_KINDS:
        raise HTTPException(status_code=400, detail=f"未知的产物类型：{kind}")
    task = _task_or_404(db, kb_id, task_id, ctx)

    # 同同步版：流式生成同样烧 Token，只读成员不能触发（判定要在进流之前做完）。
    kb = _kb_or_404(db, kb_id, ctx)
    if not permission_service.can_write_kb(db, kb, ctx):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="没有该知识库的编辑权限，无法生成内容",
        )

    cached = artifact_service.read_cached(task, kind)
    log.info(
        "[产物] 收到流式生成请求 task_id=%s kind=%s 文件=%s 命中缓存=%s",
        task.task_id, kind, task.filename, cached is not None,
    )
    if cached is not None:
        content = str(cached.get("content") or "")

        async def cached_stream() -> AsyncIterator[str]:
            yield _sse_event("delta", {"text": content})
            yield _sse_event("done", {"cached": True, "content": content,
                                      "model": cached.get("model")})

        return StreamingResponse(
            cached_stream(), media_type="text/event-stream",
            headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"},
        )

    # ── 进入流之前把所有 DB 读取做完 ──
    markdown_text = ""
    markdown_file = import_task_service.task_markdown_file(task)
    if markdown_file is not None:
        try:
            markdown_text = markdown_file.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            log.warning("产物流式生成读取 Markdown 失败：%s", markdown_file, exc_info=True)

    filename = task.filename
    task_key = task.task_id
    log.info(
        "[产物] 正文就绪 task_id=%s kind=%s 路径=%s 字符数=%d",
        task_key, kind, markdown_file, len(markdown_text),
    )

    if not markdown_text.strip():
        async def empty_stream() -> AsyncIterator[str]:
            yield _sse_event("error", {"message": "这个任务找不到可用的正文：解析产物已不在磁盘上，无法生成。请重新导入该文档。"})

        return StreamingResponse(
            empty_stream(), media_type="text/event-stream",
            headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"},
        )

    try:
        llm = artifact_service.resolve_llm(
            db, options.model_id, tenant_id=ctx.tenant_id
        )
    except Exception as exc:  # noqa: BLE001 - 模型未配置属环境未就绪
        message = f"未生成：{exc}"

        async def no_llm_stream() -> AsyncIterator[str]:
            yield _sse_event("error", {"message": message})

        return StreamingResponse(
            no_llm_stream(), media_type="text/event-stream",
            headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"},
        )

    # 思考参数各家不一样，翻译必须带上厂商与模型名。
    # 映射数据在 model_catalog.THINKING_PROFILES，逻辑在 thinking_params。
    extra_body = thinking_params.thinking_body(
        options.thinking, vendor=llm.provider, model=llm.model
    )
    log.info(
        "[产物] 模型已解析 task_id=%s kind=%s model=%s api_base=%s "
        "思考深度=%s 生成参数=%s 提示词输入字符数=%d",
        task_key, kind, llm.model, llm.api_base,
        options.thinking or thinking_params.THINKING_DEFAULT, extra_body,
        len(markdown_text),
    )
    messages = artifact_service.build_messages(filename, markdown_text, kind)

    # 延迟导入：与 chat.py 同一套做法，避开模块级循环依赖
    from app.core.workflow_engine.executors.llm import chat_completion

    async def persist(raw: str) -> Optional[str]:
        """清洗 + 落库，返回最终内容；清洗后为空返回 None。

        流内不能用依赖注入的 Session（它的生命周期到不了这里），另开一个写库。
        **同步 ORM 操作必须走 to_thread**，否则会阻塞事件循环，导致前端
        收不到后续的 done 事件、界面一直卡在「生成中」。
        """
        content = artifact_service.clean_output(kind, raw)
        if not content:
            return None

        def _write_db() -> None:
            from app.db.session import SessionLocal
            with SessionLocal() as write_db:  # type: ignore[call-arg]
                row = write_db.get(KnowledgeImportTask, task.id)
                if row is not None:
                    artifact_service.store_artifact(row, artifact_service.ArtifactOutcome(
                        kind=kind,
                        status=summary_service.SUMMARY_STATUS_BUILT,
                        content=content,
                        model=llm.model,
                        generated_at=time.strftime("%Y-%m-%dT%H:%M:%S"),
                    ))
                    write_db.commit()

        await asyncio.to_thread(_write_db)
        return content

    async def event_stream() -> AsyncIterator[str]:
        queue: asyncio.Queue[str] = asyncio.Queue()
        chunks: list[str] = []
        producer: Optional[asyncio.Task] = None
        raw = ""
        started = time.monotonic()
        first_delta_at: Optional[float] = None
        logged_at = 0
        logged_wait = False

        def emit(delta: str) -> None:
            queue.put_nowait(delta)

        log.info("[产物] 开始流式调用 task_id=%s kind=%s", task_key, kind)
        try:
            try:
                producer = asyncio.create_task(chat_completion(
                    llm, messages,
                    temperature=summary_service.SUMMARY_TEMPERATURE,
                    timeout=float(settings.SUMMARY_TIMEOUT),
                    stream=True,
                    emit_delta=emit,
                    extra_body=extra_body,
                ))
                while True:
                    if producer.done() and queue.empty():
                        break
                    try:
                        delta = await asyncio.wait_for(queue.get(), timeout=15)
                    except asyncio.TimeoutError:
                        waited = time.monotonic() - started
                        # 等了很久还一个字都没有：大概率是模型在输出思考过程
                        # （reasoning_content 被 _absorb 记了日志），不是链路卡死。
                        # 这条 warning 让「前端一直转圈」在日志里有对应记录。
                        if first_delta_at is None and waited >= 60 and not logged_wait:
                            logged_wait = True
                            log.warning(
                                "[产物] 已等待 %.0fs 仍未收到任何增量 task_id=%s kind=%s"
                                "（模型可能还在思考，或上游被网关缓冲）",
                                waited, task_key, kind,
                            )
                        yield ": ping\n\n"   # 心跳，防中间层掐连接
                        continue
                    if delta:
                        if first_delta_at is None:
                            first_delta_at = time.monotonic()
                            log.info(
                                "[产物] 收到首个增量 task_id=%s kind=%s 首字耗时=%.1fs",
                                task_key, kind, first_delta_at - started,
                            )
                        chunks.append(delta)
                        # 每攒够 2000 字记一条进度，方便判断「在动」还是「卡死」
                        total = sum(len(c) for c in chunks)
                        if total - logged_at >= 2000:
                            logged_at = total
                            log.info(
                                "[产物] 生成中 task_id=%s kind=%s 已收到=%d 字 耗时=%.1fs",
                                task_key, kind, total, time.monotonic() - started,
                            )
                        yield _sse_event("delta", {"text": delta})

                _text, _usage, _finish = await producer
                producer = None
                raw = "".join(chunks)
            except asyncio.CancelledError:
                raise
            except Exception as stream_exc:  # noqa: BLE001
                # 流式被掐断是常见故障：网关/代理对长连接不友好、上游抖动，
                # httpx 报 ReadError 就是这一类。此时**退回一次性请求**再试一把——
                # 拿不到逐字效果，但至少能把结果给出来，比直接报错强。
                log.warning(
                    "产物流式生成失败，退回一次性请求：task_id=%s kind=%s 已收到=%d 字 耗时=%.1fs 原因=%s",
                    task_key, kind, sum(len(c) for c in chunks),
                    time.monotonic() - started, stream_exc,
                )
                if producer is not None and not producer.done():
                    producer.cancel()
                producer = None
                try:
                    raw, _usage2, _finish2 = await chat_completion(
                        llm, messages,
                        temperature=summary_service.SUMMARY_TEMPERATURE,
                        timeout=float(settings.SUMMARY_TIMEOUT),
                        stream=False,
                        extra_body=extra_body,
                    )
                except Exception as param_exc:  # noqa: BLE001
                    # 兜底第三把：某些模型（如阿里云直供的 glm-5.3 / kimi-k3）
                    # 不接受 enable_thinking=false，会直接 400。这时把生成参数摘掉
                    # 再试一次 —— 拿不到用户要的思考档位，但至少能出结果。
                    if not extra_body:
                        log.exception(
                            "产物生成中断（已重试）：task_id=%s kind=%s 耗时=%.1fs",
                            task_key, kind, time.monotonic() - started,
                        )
                        yield _sse_event("error", {
                            "message": "生成中断，请重试", "detail": str(param_exc)})
                        return
                    log.warning(
                        "带生成参数调用失败，摘掉参数再试一次：task_id=%s kind=%s 原因=%s",
                        task_key, kind, param_exc,
                    )
                    try:
                        raw, _usage2, _finish2 = await chat_completion(
                            llm, messages,
                            temperature=summary_service.SUMMARY_TEMPERATURE,
                            timeout=float(settings.SUMMARY_TIMEOUT),
                            stream=False,
                        )
                    except Exception as retry_exc:  # noqa: BLE001
                        log.exception(
                            "产物生成中断（已重试）：task_id=%s kind=%s 耗时=%.1fs",
                            task_key, kind, time.monotonic() - started,
                        )
                        yield _sse_event("error", {
                            "message": "生成中断，请重试", "detail": str(retry_exc)})
                        return
                # 一次性补齐增量，前端不用为降级路径写第二套逻辑
                yield _sse_event("delta", {"text": raw})

            # 模型的增量推完了，但清洗 + 落库还要一两秒。先发一个信号，
            # 让前端把「正在生成」换成「正在整理」—— 否则这段时间界面一直
            # 显示「生成中」却没有任何新内容，看着像卡住了。
            yield _sse_event("finalizing", {})
            content = await persist(raw)
            if content is None:
                yield _sse_event("error", {"message": "生成结果为空，请重试"})
                return

            log.info(
                "[产物] 生成完成 %s task_id=%s kind=%s 原始=%d 字 清洗后=%d 字 总耗时=%.1fs",
                filename, task_key, kind, len(raw), len(content),
                time.monotonic() - started,
            )
            yield _sse_event("done", {"cached": False, "content": content, "model": llm.model})
        except asyncio.CancelledError:
            # 客户端断开：取消上游请求，静默收尾
            log.warning(
                "[产物] 客户端断开，生成中止 task_id=%s kind=%s 已收到=%d 字 耗时=%.1fs",
                task_key, kind, sum(len(c) for c in chunks),
                time.monotonic() - started,
            )
            raise
        except Exception as exc:  # noqa: BLE001 - 流内异常降级成 error 事件
            log.exception(
                "[产物] 生成中断 task_id=%s kind=%s 已收到=%d 字 耗时=%.1fs",
                task_key, kind, sum(len(c) for c in chunks),
                time.monotonic() - started,
            )
            yield _sse_event("error", {"message": "生成中断，请重试", "detail": str(exc)})
        finally:
            if producer is not None and not producer.done():
                producer.cancel()

    return StreamingResponse(
        event_stream(), media_type="text/event-stream",
        headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"},
    )


@router.get(
    "/{kb_id}/import-tasks/{task_id}/graph",
    response_model=TaskGraphResponse,
    summary="获取任务抽取的知识图谱",
)
def get_import_task_graph(
    kb_id: int,
    task_id: str,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
    ctx: PermissionDep,
) -> TaskGraphResponse:
    """一份文档抽取出的实体与关系，供前端可视化预览。

    节点 = 本任务抽取出的实体 + 这些实体关系指向的静态本体概念（对齐桥梁的另一端，
    否则 RESOLVED_TO 会因为没有端点而被前端丢掉）。

    未开启图谱构建或还没抽完的任务返回空图（nodes/edges 为空数组），
    kg 字段带任务结果里的图谱摘要（状态/数量/失败原因）。
    """
    task = _task_or_404(db, kb_id, task_id, ctx)

    from app.services.knowledge_graph.store import GraphError, get_graph

    try:
        graph = get_graph()
        all_nodes = graph.all_nodes(tenant_id=ctx.tenant_id, limit=1000)
        # 本任务 provenance 引入的节点（props.task_id 标记）
        task_nodes = [n for n in all_nodes if n.get("task_id") == task.task_id]
        node_uids = {f"{n['label']}:{n['id']}" for n in task_nodes}
        edges = [
            GraphEdgeOut(source=e["source"], target=e["target"], type=e["type"],
                         properties={k: v for k, v in e.items()
                                     if k not in ("source", "target", "type")})
            for e in graph.all_rels(tenant_id=ctx.tenant_id, limit=2000)
            if e.get("task_id") == task.task_id
            or (e["source"] in node_uids and e["target"] in node_uids)
        ]
        # 边的另一端也必须给出来：对齐关系（RESOLVED_TO）指向的是静态本体概念，
        # 而本体节点不带 task_id（写入时只 MATCH 不 SET），只按 task_id 挑节点会把
        # 它们漏掉。端点缺失的边在前端会被 ReactFlow **静默丢弃** ——
        # 表现就是「接口说有 N 条关系，画布上却少几条」，用户永远看不到对标那一层。
        referenced = {e.source for e in edges} | {e.target for e in edges}
        extra_uids = referenced - node_uids
        graph_nodes = task_nodes + [
            n for n in all_nodes if f"{n['label']}:{n['id']}" in extra_uids
        ]
        nodes = [
            GraphNodeOut(uid=f"{n['label']}:{n['id']}", label=n["label"],
                         name=str(n.get("name") or n["id"]),
                         properties={k: v for k, v in n.items()
                                     if k not in ("label", "id", "embedding")})
            for n in graph_nodes
        ]
    except GraphError as exc:
        log.warning(
            "读取任务图谱失败：kb_id=%s task_id=%s", kb_id, task_id, exc_info=True
        )
        raise HTTPException(
            status_code=503,
            detail="图存储暂时不可用，请稍后重试；若仍失败，请联系管理员。",
        ) from exc

    result = task.result or {}
    kg = result.get("kg") if isinstance(result.get("kg"), dict) else None
    return TaskGraphResponse(
        task_id=task.task_id,
        kb_id=task.kb_id,
        filename=task.filename,
        nodes=nodes,
        edges=edges,
        kg=kg,
    )


@router.get(
    "/{kb_id}/graph",
    response_model=KbGraphResponse,
    summary="获取知识库的知识图谱",
)
def get_knowledge_base_graph(
    kb_id: int,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
    ctx: PermissionDep,
    limit: int = Query(default=500, ge=1, le=2000, description="最多返回的关系数"),
) -> KbGraphResponse:
    """整个知识库抽取出的图谱子图（按关系数截断）。"""
    # 与其它知识库接口同一道闸：不存在或**无权可见**都 404（不向无权用户暴露存在性）。
    # 以前这里只判「库是否存在」，任何登录用户换个 id 就能读到别人租户的课程图谱
    _kb_or_404(db, kb_id, ctx)

    from app.services.knowledge_graph.store import GraphError, get_graph

    try:
        graph = get_graph()
        prefix = f"kb{kb_id}:"
        all_nodes = graph.all_nodes(tenant_id=ctx.tenant_id, limit=1000)
        all_rels = graph.all_rels(tenant_id=ctx.tenant_id, limit=2000)

        def _is_own(uid: str) -> bool:
            """这条 uid 是不是本知识库的节点（id 形如 `kb7:course:xxx`）。"""
            return uid.split(":", 1)[-1].startswith(prefix)

        edges = [
            GraphEdgeOut(source=e["source"], target=e["target"], type=e["type"],
                         properties={k: v for k, v in e.items()
                                     if k not in ("source", "target", "type")})
            for e in all_rels
            if _is_own(e["source"]) or _is_own(e["target"])
        ][:limit]

        own_uids = {f"{n['label']}:{n['id']}" for n in all_nodes
                    if str(n["id"]).startswith(prefix)}
        # 边的另一端也要给出来（对齐关系指向的静态本体概念不带 kb 前缀），否则前端
        # 对端点缺失的边会**静默丢弃**。但只补**被本库关系引用到**的那些 ——
        # 以前是无条件把全部 129 个概念塞进来，空库打开就是一堵孤点墙。
        referenced = {e.source for e in edges} | {e.target for e in edges}
        keep = own_uids | referenced
        nodes = [
            GraphNodeOut(uid=f"{n['label']}:{n['id']}", label=n["label"],
                         name=str(n.get("name") or n["id"]),
                         properties={k: v for k, v in n.items()
                                     if k not in ("label", "id", "embedding")})
            for n in all_nodes if f"{n['label']}:{n['id']}" in keep
        ][:limit]

        # 截断之后可能把某条边的端点挤掉，再滤一遍，保证端点都在 nodes 里
        node_uids = {n.uid for n in nodes}
        edges = [e for e in edges
                 if e.source in node_uids and e.target in node_uids]
    except GraphError as exc:
        log.warning("读取整库图谱失败：kb_id=%s", kb_id, exc_info=True)
        raise HTTPException(
            status_code=503,
            detail="图存储暂时不可用，请稍后重试；若仍失败，请联系管理员。",
        ) from exc

    return KbGraphResponse(kb_id=kb_id, nodes=nodes, edges=edges)


@router.get(
    "/{kb_id}/import-tasks/{task_id}/result/markdown",
    summary="获取解析后的 Markdown 内容",
)
def get_import_task_markdown(
    kb_id: int,
    task_id: str,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
    ctx: PermissionDep,
) -> FileResponse:
    task = _task_or_404(db, kb_id, task_id, ctx)
    path = import_task_service.task_markdown_file(task)
    if path is None:
        raise HTTPException(status_code=404, detail="该任务没有解析出的 Markdown")
    return FileResponse(path, media_type="text/markdown; charset=utf-8")


@router.get(
    "/{kb_id}/import-tasks/{task_id}/result/images/{index}",
    summary="获取解析产出的图片",
)
def get_import_task_image(
    kb_id: int,
    task_id: str,
    index: int,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
    ctx: PermissionDep,
) -> FileResponse:
    task = _task_or_404(db, kb_id, task_id, ctx)
    path = import_task_service.task_image_file(task, index)
    if path is None:
        raise HTTPException(status_code=404, detail="图片不存在")
    return FileResponse(path)


@router.get(
    "/{kb_id}/import-tasks/{task_id}/result/source",
    summary="下载导入任务的原始文件",
)
def get_import_task_source(
    kb_id: int,
    task_id: str,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
    ctx: PermissionDep,
) -> FileResponse:
    """原始上传件（或 URL 页面/附件的落盘文件），按附件下载、保留原文件名。"""
    task = _task_or_404(db, kb_id, task_id, ctx)
    path = import_task_service.task_source_file(task)
    if path is None:
        raise HTTPException(status_code=404, detail="原始文件不存在")
    return FileResponse(path, filename=task.filename)


@router.delete(
    "/{kb_id}/import-tasks/{task_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="删除知识库导入任务",
)
def delete_knowledge_import_task(
    kb_id: int,
    task_id: str,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
    ctx: PermissionDep,
) -> None:
    """删除一条导入记录，同时清掉它落盘的上传文件与解析产物。不可恢复。

    **删记录是同步的、清理是异步的**：Milvus 向量、图谱数据、对象存储的删除
    都是网络调用，同步做会让这个接口卡好几秒。这里先把任务行删掉（列表立刻
    少一条，用户马上看到结果），再把清理投给 Celery 后台做。
    """
    kb = _kb_or_404(db, kb_id, ctx)

    task = import_task_service.get_by_task_id(db, task_id)
    # 校验归属：不能拿 A 知识库的 id 去删 B 知识库的任务
    if not task or task.kb_id != kb_id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="导入任务不存在",
        )
    # 删除导入记录是**内容写**动作：库的编辑者可以清理库内内容，
    # 本人上传的那条也允许删（含角色被降级成只读的老用户）。
    # 两者都不满足（例如只有读权限的成员） —— 不该能删任何记录。
    if not (
        permission_service.can_write_kb(db, kb, ctx)
        or getattr(task, "owner_id", None) == ctx.user_id
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="没有删除该记录的权限"
        )

    # worker 正在读这些文件，删了会让解析中途炸掉
    if task.status == IMPORT_STATUS_PROCESSING:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="该文档正在解析中，请等待解析结束后再删除",
        )

    # 先删行（快）——列表立刻少一条；清理信息在删行前抓下来
    payload = import_task_service.delete_task_record(db, task)
    try:
        cleanup_deleted_task.delay(payload.to_dict())
        log.info("[删除] 已投递后台清理 task_id=%s", payload.task_id)
    except Exception:  # noqa: BLE001 - broker 不可用时不能让清理一起丢掉
        # 退回同步清理：慢，但至少把文件 / 向量 / 图谱清干净，
        # 否则会留下「记录没了、向量还在」的幽灵数据，检索还能命中
        log.warning(
            "删除任务后台清理投递失败，改为同步清理：task_id=%s",
            payload.task_id, exc_info=True,
        )
        import_task_service.cleanup_task_artifacts(payload)


# ── 知识库成员与角色（owner / 超管可管理；editor 可上传；读权限由可见范围决定）──


class KbMemberOut(BaseModel):
    user_id: int
    username: Optional[str] = None
    role: str


class KbMemberAdd(BaseModel):
    user_id: int = Field(..., ge=1)
    # 默认 editor：成员角色**只表达写权限**，"能不能读"由知识库的可见范围决定，
    # 因此不存在「只读」这一档（2026-10-13 移除 viewer，见 KB_ROLE_EDITOR 说明）。
    role: str = Field(default="editor", description="editor（可上传/编辑内容）")


@router.get(
    "/{kb_id}/members",
    response_model=list[KbMemberOut],
    summary="知识库成员列表",
)
def list_kb_members(
    kb_id: int,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
    ctx: PermissionDep,
) -> list[KbMemberOut]:
    """成员名单只有管理者能看（含用户名，属租户内信息）。

    **成员角色只授予写权限**：`kb_members.role` / `grants` 里的角色只决定
    「能不能上传内容 / 管这个库」（见 `permission_service.has_kb_permission`），
    **读权限由知识库可见性（visibility / scope_id / owner_id）决定**，与本名单
    无关 —— 所以**没有「只读成员」这一档**（2026-10-13 移除 viewer：它只带
    `kb.read`，而读判定从不查成员表，无事可做；"谁能读"由可见范围表达）。
    收回某人权限 = 移除成员，不要引入"降级为只读"这种与移除等价的中间态。
    """
    kb = _kb_or_404(db, kb_id, ctx)
    if not permission_service.can_manage_kb(db, kb, ctx):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="没有该知识库的管理权限")
    from app.models.tenant import Grant, KbMember, Role

    # 一个用户可能同时有旧表记录和新表授权（过渡期双写），也可能有多条 grants
    # （内置角色 + 自定义角色）。这里按 user_id 归并，取**权限最多的那个**作为
    # 「实际生效的角色」—— 客观、且不用猜哪个「更高」。
    codes_by_user: dict[int, set[str]] = {}

    try:
        for uid, code in db.execute(
            select(Grant.subject_id, Role.code)
            .join(Role, Role.id == Grant.role_id)
            .where(
                Grant.subject_type == "user",
                Grant.resource_type == "kb",
                Grant.resource_id == int(kb_id),
            )
        ).all():
            codes_by_user.setdefault(int(uid), set()).add(str(code))
    except Exception:  # noqa: BLE001 - 表未建/查询失败：继续看旧表
        pass

    for row in db.scalars(
        select(KbMember).where(KbMember.kb_id == kb_id)
    ).all():
        codes_by_user.setdefault(int(row.user_id), set()).add(str(row.role))

    if not codes_by_user:
        return []

    def effective(codes: set[str]) -> str:
        # 权限多的优先；一样多时按角色码字典序（稳定，不随查询顺序变）。
        # 按本库所属租户取角色权限：roles 表只在「同租户内」保证 code 唯一，
        # 不带租户会把别家同名角色的权限一起算进来。
        return sorted(
            codes,
            key=lambda c: (
                -len(permission_service.role_permissions(
                    db, c, tenant_id=getattr(kb, "tenant_id", None)
                )),
                c,
            ),
        )[0]

    users = {
        u.id: u.username
        for u in db.scalars(
            select(User).where(User.id.in_(list(codes_by_user)))
        ).all()
    }
    return [
        KbMemberOut(user_id=uid, username=users.get(uid), role=effective(codes))
        for uid, codes in sorted(codes_by_user.items())
    ]


@router.post(
    "/{kb_id}/members",
    response_model=KbMemberOut,
    status_code=status.HTTP_201_CREATED,
    summary="添加/更新知识库成员角色",
)
def add_kb_member(
    kb_id: int,
    body: KbMemberAdd,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
    ctx: PermissionDep,
) -> KbMemberOut:
    """添加 / 更新成员角色。

    **只授予写权限**：`role`（editor / 自定义 kb 角色）只决定写动作
    （能否上传内容 / 管库），**不改变读权限** —— 读由知识库可见性
    （visibility / scope_id / owner_id）决定。要让非公开库的成员读得到，得改
    库的可见性，光加成员没用。
    """
    kb = _kb_or_404(db, kb_id, ctx)
    if not permission_service.can_manage_kb(db, kb, ctx):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="没有该知识库的管理权限")
    from app.models.tenant import KbMember, Role

    # 创建者天然拥有全部权限（has_kb_permission 里 owner_id 一票通过），不该再作为
    # 成员被显式授权：加进来只会让成员列表多出一个「可改角色 / 可移除」的伪成员，
    # 而他的权限其实来自 owner_id、跟这条记录毫无关系 —— 自相矛盾且误导。
    # 放在角色校验之前：这是「这个人该不该被加」的前置判断，与角色合不合法无关。
    # 前端选人下拉已排除他，这里是后端防线（防直接调接口）。
    if getattr(kb, "owner_id", None) is not None and body.user_id == kb.owner_id:
        raise HTTPException(
            status_code=400,
            detail="该用户是知识库创建者，天然拥有全部权限，无需添加为成员",
        )

    # 角色校验改成查表：内置角色 + 本租户自定义角色都合法。
    # 原来只认写死的 KB_ROLE_VALUES（editor/viewer 两档），自定义角色加不进来。
    role_row = db.scalar(
        select(Role).where(
            Role.code == body.role,
            or_(Role.tenant_id.is_(None), Role.tenant_id == (kb.tenant_id or 1)),
        )
    )
    if role_row is None:
        raise HTTPException(status_code=400, detail=f"角色「{body.role}」不存在或不属于本组织")
    # 作用域校验：知识库成员只能用 kb 域角色（org 域角色只承载 model.*，
    # 授到知识库上是死权限，必须挡住）
    if str(getattr(role_row, "scope", "kb") or "kb") != "kb":
        raise HTTPException(status_code=400, detail="该角色不属于知识库作用域")
    if db.get(User, body.user_id) is None:
        raise HTTPException(status_code=404, detail="用户不存在")
    # 跨租户防线：成员必须与本库同租户
    member = db.get(User, body.user_id)
    member_tenant = getattr(member, "tenant_id", None) or 1
    if member_tenant != (kb.tenant_id or 1):
        raise HTTPException(status_code=400, detail="不能添加其他组织的用户为成员")
    # 可见性防线：成员必须是**能读到这个库**的人。
    # 读判定不看成员表（"谁能读"只由可见范围决定），而所有写接口第一步都是
    # `_kb_or_404` —— 给一个看不到这个库的人授成员角色，他的写权限永远用不上
    # （连库详情都 404）。所以「可见范围」就是协作边界：能授权的人只能来自范围内。
    # 附带效果：PRIVATE 库只有创建者能读，而创建者会被上面那条 400 挡住
    # （"创建者天然拥有全部权限，无需添加为成员"），于是 PRIVATE 库自然加不了成员
    # —— 语义上正确（「仅自己可见」的库没有协作面）。
    target_ctx = permission_service.resolve_permission_context(db, member)
    if not target_ctx.can_read_row(
        tenant_id=kb.tenant_id,
        visibility=kb.visibility,
        scope_id=kb.scope_id,
        owner_id=kb.owner_id,
    ):
        raise HTTPException(
            status_code=400,
            detail="该用户看不到这个知识库，添加为成员也不会生效；请先让他处于本库的可见范围内",
        )
    row = db.scalar(
        select(KbMember).where(KbMember.kb_id == kb_id, KbMember.user_id == body.user_id)
    )
    if row is None:
        row = KbMember(kb_id=kb_id, user_id=body.user_id, role=body.role)
        db.add(row)
    else:
        row.role = body.role
    db.commit()
    # 双写：新表 grants 也写一份。过渡期两表并存、读取侧做 union，
    # 写失败不影响旧表已生效的权限（grant_kb_role 内部吞异常）
    permission_service.grant_kb_role(
        db,
        kb_id=kb_id,
        user_id=body.user_id,
        role=body.role,
        tenant_id=int(getattr(kb, "tenant_id", None) or 1),
        granted_by=int(ctx.user_id),
    )
    return KbMemberOut(user_id=body.user_id, username=member.username, role=row.role)


@router.delete(
    "/{kb_id}/members/{user_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="移除知识库成员",
)
def remove_kb_member(
    kb_id: int,
    user_id: int,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
    ctx: PermissionDep,
) -> None:
    """移除成员。

    移除只收回**写权限**；对方的**读权限**由知识库可见性决定，不受成员关系
    影响 —— 公开库移出成员后依然读得到，非公开库本来就读不到。
    """
    kb = _kb_or_404(db, kb_id, ctx)
    if not permission_service.can_manage_kb(db, kb, ctx):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="没有该知识库的管理权限")
    from app.models.tenant import KbMember

    row = db.scalar(
        select(KbMember).where(KbMember.kb_id == kb_id, KbMember.user_id == user_id)
    )
    if row is not None:
        db.delete(row)
        db.commit()
    # **必须两边都清**：读取侧是 union，只清旧表的话新表里的授权还在，
    # 用户被「移除」之后依然有权限。
    # actor 传当前操作者：不传会被记成「被移除者自己撤自己」，审计就失真了。
    permission_service.revoke_kb_role(
        db, kb_id=kb_id, user_id=user_id, actor_id=int(ctx.user_id)
    )
