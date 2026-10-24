"""工作流运行输入的上传与内容读取端点。

**刻意不挂在 `/workflows` 那个 router 上**：那个 router 带 `enforce_body_size_limit`
（4MB，针对整份 DSL），上传端点继承它会让 5MB 的 PDF 直接 413。这里用独立 router +
独立限流；`BodySizeLimitMiddleware` 对 `POST /workflows/{id}/inputs` 也改用文件上限
（见 app/core/request_limits.py），两道闸都不走 DSL 的 4MB。

路径形状也刻意保持 `/workflows/{workflow_id}/inputs`：
- 不能写成 `/workflows/inputs` —— 会被 `/{workflow_id}` 抢先匹配成 workflow_id="inputs"，
  FastAPI 直接 422；
- 内容读取是 `/workflows/{workflow_id}/inputs/{asset_id}/content`，asset_id 属于
  workflow，按 tenant + workflow 双重过滤。
"""
from __future__ import annotations

from datetime import datetime
from typing import Annotated
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile, status
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session

from app.api.deps import get_current_active_user, get_db
from app.api.v1.endpoints.workflows import get_tenant_context
from app.core import request_limits
from app.core.config import settings
from app.models.user import User
from app.models.workflow_input_asset import WfInputAsset
from app.schemas.workflow import WorkflowInputAssetOut
from app.services import workflow_input_service as assets
from app.services import workflow_service as svc
from app.services.storage import StorageError, get_storage
from app.services.workflow_service import TenantContext

router = APIRouter(prefix="/workflows", tags=["工作流"])

DbDep = Annotated[Session, Depends(get_db)]
UserDep = Annotated[User, Depends(get_current_active_user)]
TenantDep = Annotated[TenantContext, Depends(get_tenant_context)]

_READ_CHUNK = 1024 * 1024


def _enforce_upload_rate_limit(ctx: TenantDep, user: UserDep) -> None:
    # 与运行共用配额会把「传一个大文件」和「跑一次工作流」互相挤掉，单开窗口
    request_limits.enforce_rate_limit(
        f"wf:upload:{ctx.tenant_id}:{user.id}",
        limiter=request_limits.get_upload_limiter(),
    )


async def _read_upload(file: UploadFile, max_bytes: int) -> bytes:
    if file.size is not None and file.size > max_bytes:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=f"文件超过上限 {max_bytes // 1024 // 1024}MB",
        )
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await file.read(_READ_CHUNK)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise HTTPException(
                status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                detail=f"文件超过上限 {max_bytes // 1024 // 1024}MB",
            )
        chunks.append(chunk)
    return b"".join(chunks)


def _asset_out(asset: WfInputAsset) -> WorkflowInputAssetOut:
    data = assets.asset_descriptor(asset)
    prefix = str(getattr(settings, "APP_API_PREFIX", "/api/v1") or "").rstrip("/")
    return WorkflowInputAssetOut(
        **data,
        content_url=f"{prefix}/workflows/{asset.workflow_id}/inputs/{asset.id}/content",
    )


@router.post(
    "/{workflow_id}/inputs",
    response_model=WorkflowInputAssetOut,
    summary="上传运行输入文件（文档 / 图片）",
    dependencies=[Depends(_enforce_upload_rate_limit)],
)
async def upload_workflow_input(
    db: DbDep,
    ctx: TenantDep,
    user: UserDep,
    workflow_id: int,
    kind: Annotated[str, Form(description="document 或 image")],
    file: Annotated[UploadFile, File(description="待上传的文档 / 图片")],
) -> WorkflowInputAssetOut:
    # 先按租户 + 工作流校验：跨租户的 workflow_id 一律 404，不做资产写入
    svc.get_workflow(db, ctx.tenant_id, workflow_id)
    normalized_kind = (kind or "").strip().lower()
    if normalized_kind not in assets.ASSET_KINDS:
        raise HTTPException(status_code=400, detail="kind 只能是 document 或 image")

    data = await _read_upload(file, assets.max_bytes_for_kind(normalized_kind))
    try:
        asset = assets.store_upload(
            db,
            tenant_id=ctx.tenant_id,
            workflow_id=workflow_id,
            uploader_id=user.id,
            kind=normalized_kind,
            filename=file.filename or "file",
            data=data,
        )
    except assets.InputAssetError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except assets.InputAssetStorageError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return _asset_out(asset)


@router.get(
    "/{workflow_id}/inputs/{asset_id}/content",
    summary="读取已上传的运行输入文件",
)
def get_workflow_input_content(
    db: DbDep,
    ctx: TenantDep,
    _user: UserDep,
    workflow_id: int,
    asset_id: int,
    download: bool = Query(default=False, description="true 时强制附件下载"),
) -> StreamingResponse:
    svc.get_workflow(db, ctx.tenant_id, workflow_id)
    row = (
        db.query(WfInputAsset)
        .filter(
            WfInputAsset.id == asset_id,
            WfInputAsset.tenant_id == ctx.tenant_id,
            WfInputAsset.workflow_id == workflow_id,
        )
        .one_or_none()
    )
    # 过期与不存在统一 404：不向调用方泄露「这个 id 曾经存在」
    if row is None or row.expires_at <= datetime.now():
        raise HTTPException(status_code=404, detail="文件不存在或已过期")

    storage = get_storage()
    try:
        handle = storage.open(row.storage_key)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="文件内容已丢失，请重新上传") from exc
    except StorageError as exc:
        raise HTTPException(status_code=503, detail="对象存储不可用，暂时读不到文件") from exc
    except OSError as exc:
        raise HTTPException(status_code=503, detail="文件内容读取失败，请稍后重试") from exc

    def iterator():
        try:
            while True:
                chunk = handle.read(_READ_CHUNK)
                if not chunk:
                    break
                yield chunk
        finally:
            handle.close()

    fallback = quote(row.original_name, safe="")
    disposition = "attachment" if download else "inline"
    return StreamingResponse(
        iterator(),
        media_type=row.content_type,
        headers={
            "Content-Disposition": f"{disposition}; filename*=UTF-8''{fallback}",
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, max-age=300",
        },
    )
