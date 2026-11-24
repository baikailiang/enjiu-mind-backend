"""
技能包（Skill Packs）管理接口。

定位：把「符合 Agent Skills 规范的技能包」**导进来 / 自建出来 / 看得见 / 开关可控**。
本体存对象存储（MinIO/S3），这里只做元数据与编排。

权限与 MCP 一致：
- **读**（列表 / 详情 / 文件清单 / 导出）→ 所有登录用户；
- **写**（导入 / 自建 / 编辑 / 删除 / 启停 / 脚本开关）→ 组织管理员。

⚠️ 静态路径（market / draft / import）必须声明在 `/{pack_id}` 之前，
否则会被路径参数抢先匹配。
"""
import logging
import shutil
from typing import Annotated, Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile, status
from fastapi.responses import Response
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.api.deps import OrgAdminDep, PermissionDep, get_db
from app.models.skill_pack import (
    SKILL_IMPORT_FAILED,
    SKILL_IMPORT_REJECTED,
    SKILL_STATUS_DISABLED,
    SKILL_STATUS_ENABLED,
    SKILL_STATUS_PENDING,
    SkillPack,
    SkillPackFile,
)
from app.schemas.skill_pack import (
    SkillPackAuthoredRequest,
    SkillPackDetailOut,
    SkillPackDraftOut,
    SkillPackDraftRequest,
    SkillPackFileListResponse,
    SkillPackFileOut,
    SkillPackGitImportRequest,
    SkillPackListResponse,
    SkillPackMarketInstallRequest,
    SkillPackMarketItem,
    SkillPackMarketSearchResponse,
    SkillPackOut,
    SkillPackScriptPolicyRequest,
    SkillHubInstallRequest,
    SkillHubMarketItem,
    SkillHubMarketSearchResponse,
)
from app.services import skill_pack_service as svc
from app.services import skill_delivery_service, skillhub_service as skillhub
from app.services.skill_pack_service import SkillManifest, SkillPackError
from app.services.storage import StorageError, get_storage

router = APIRouter(prefix="/skill-packs", tags=["技能包"])
log = logging.getLogger(__name__)


def _queue_delivery_sync(tenant_id: int) -> bool:
    """技能包变化后异步同步到任务/Team 引擎；返回是否成功投递。"""
    try:
        from app.tasks.skill_delivery_tasks import sync_tenant_skills

        sync_tenant_skills.delay(int(tenant_id))
        return True
    except Exception:  # noqa: BLE001
        log.warning("技能交付任务投递失败：tenant=%s", tenant_id, exc_info=True)
        return False

#: 错误码 → HTTP 状态（其余一律 400）
_BAD_REQUEST_CODES = {
    "SKILL_PACK_INVALID", "SKILL_PACK_EMPTY", "SKILL_PACK_BAD_ZIP", "SKILL_PACK_BAD_PATH",
    "SKILL_PACK_TOO_LARGE", "SKILL_FILE_TOO_LARGE", "SKILL_MD_MISSING", "SKILL_MD_NO_FRONTMATTER",
    "SKILL_MD_BAD_YAML", "SKILL_MD_BAD_FRONTMATTER", "SKILL_SOURCE_INVALID", "SKILL_URL_INVALID",
    "SKILL_URL_BLOCKED", "SKILL_DRAFT_NO_INPUT", "SKILL_DRAFT_NO_MODEL", "SKILL_ATTACHMENT_INVALID",
}
_UPSTREAM_CODES = {
    "SKILL_GIT_FAILED", "SKILL_GIT_TIMEOUT", "SKILL_GIT_MISSING", "SKILL_MARKET_DISABLED",
    "SKILL_MARKET_UNAVAILABLE", "SKILL_STORAGE_FAILED", "SKILL_DRAFT_LLM_FAILED",
    "SKILL_DRAFT_ASR_FAILED", "SKILL_DRAFT_ASR_EMPTY",
}


def _http_for_error(exc: SkillPackError) -> HTTPException:
    if exc.code == "SKILL_PACK_EXISTS":
        return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    if exc.code in _UPSTREAM_CODES:
        return HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc))
    if exc.code in _BAD_REQUEST_CODES:
        return HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    return HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


def _get_pack(db: Session, pack_id: int, tenant_id: Optional[int]) -> SkillPack:
    pack = db.scalar(select(SkillPack).where(SkillPack.id == pack_id, SkillPack.tenant_id == tenant_id))
    if pack is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="技能包不存在")
    return pack


def _risk_levels(db: Session, pack_ids: list[int]) -> dict[int, str]:
    """一次性算出多个技能包的风险等级（避免 N+1）。"""
    if not pack_ids:
        return {}
    rows = db.execute(
        select(SkillPackFile.pack_id, SkillPackFile.kind, SkillPackFile.risk_flags).where(
            SkillPackFile.pack_id.in_(pack_ids)
        )
    ).all()
    out: dict[int, str] = {pid: "low" for pid in pack_ids}
    for pack_id, kind, flags_json in rows:
        flags = []
        if flags_json:
            try:
                import json as _json

                flags = list(_json.loads(flags_json))
            except Exception:  # noqa: BLE001
                flags = []
        if {"network", "shell_exec"}.issubset(set(flags)):
            out[pack_id] = "high"
        elif flags or kind == "script":
            if out.get(pack_id) != "high":
                out[pack_id] = "medium"
    return out


def _to_out(pack: SkillPack, risk_level: str) -> SkillPackOut:
    import json as _json

    try:
        meta = _json.loads(pack.metadata_json or "{}")
    except Exception:  # noqa: BLE001
        meta = {}
    if not isinstance(meta, dict):
        meta = {}
    return SkillPackOut(
        id=pack.id,
        name=pack.name,
        display_name=pack.display_name or pack.name,
        description=pack.description or "",
        version=pack.version,
        source_type=pack.source_type,
        source_url=pack.source_url,
        license=pack.license,
        compatibility=pack.compatibility,
        metadata={str(k): str(v) for k, v in meta.items()},
        allowed_tools=pack.allowed_tools or "",
        scripts_enabled=bool(pack.scripts_enabled),
        status=pack.status,
        script_count=pack.script_count,
        file_count=pack.file_count,
        risk_level=risk_level,
        requires_authorization=str(meta.get(skillhub.META_AUTH_KEY, "")).lower() in ("1", "true", "yes"),
        owner_id=pack.owner_id,
        created_at=pack.created_at,
        updated_at=pack.updated_at,
    )


def _read_skill_md(pack: SkillPack) -> str:
    prefix = pack.storage_prefix or svc.pack_storage_prefix(pack.tenant_id, pack.name)
    try:
        with get_storage().open(f"{prefix}/SKILL.md") as handle:
            return handle.read().decode("utf-8", errors="replace")
    except StorageError:
        return ""
    except OSError:
        return ""


def _authored_files(manifest: SkillManifest, extra: Optional[dict[str, bytes]] = None) -> dict[str, bytes]:
    files: dict[str, bytes] = {"SKILL.md": manifest.to_skill_md().encode("utf-8")}
    if extra:
        for rel, data in extra.items():
            if rel and rel != "SKILL.md":
                files[rel] = data
    return files


def _merge_optional(current: Optional[str], incoming: Optional[str]) -> Optional[str]:
    """部分更新语义：None = 客户端没提交该字段 → 沿用旧值；空串 = 显式清空。"""
    if incoming is None:
        return current
    text = incoming.strip()
    return text or None


# ── 列表 / 详情 / 文件 / 导出 ───────────────────────────────────────────────


@router.get("", response_model=SkillPackListResponse, summary="技能包列表")
def list_packs(
    db: Annotated[Session, Depends(get_db)],
    ctx: PermissionDep,
    keyword: Optional[str] = Query(default=None, max_length=100),
    source_type: Optional[str] = Query(default=None, max_length=16),
    status_filter: Optional[str] = Query(default=None, alias="status", max_length=16),
) -> SkillPackListResponse:
    stmt = select(SkillPack).where(SkillPack.tenant_id == ctx.tenant_id)
    if keyword:
        like = f"%{keyword.strip()}%"
        stmt = stmt.where(SkillPack.name.like(like) | SkillPack.display_name.like(like) | SkillPack.description.like(like))
    if source_type:
        stmt = stmt.where(SkillPack.source_type == source_type)
    if status_filter:
        stmt = stmt.where(SkillPack.status == status_filter)
    packs = list(db.scalars(stmt.order_by(SkillPack.id.desc())))
    risks = _risk_levels(db, [p.id for p in packs])
    return SkillPackListResponse(
        items=[_to_out(p, risks.get(p.id, "low")) for p in packs], total=len(packs)
    )


@router.get("/delivery/status", summary="技能包交付状态")
async def delivery_status(
    db: Annotated[Session, Depends(get_db)], ctx: OrgAdminDep
) -> dict:
    return await skill_delivery_service.delivery_status(db, ctx.tenant_id)


@router.post("/delivery/sync", status_code=status.HTTP_202_ACCEPTED, summary="同步技能包到引擎")
def sync_delivery(ctx: OrgAdminDep) -> dict:
    if not _queue_delivery_sync(ctx.tenant_id):
        raise HTTPException(status_code=503, detail="任务队列不可用，请稍后重试")
    return {"scheduled": True, "tenant_id": ctx.tenant_id}


@router.get("/{pack_id}", response_model=SkillPackDetailOut, summary="技能包详情")
def get_pack(
    pack_id: int,
    db: Annotated[Session, Depends(get_db)],
    ctx: PermissionDep,
) -> SkillPackDetailOut:
    pack = _get_pack(db, pack_id, ctx.tenant_id)
    base = _to_out(pack, _risk_levels(db, [pack.id]).get(pack.id, "low"))
    return SkillPackDetailOut(**base.model_dump(), body=_read_skill_md(pack))


@router.get("/{pack_id}/files", response_model=SkillPackFileListResponse, summary="技能包文件清单")
def list_pack_files(
    pack_id: int,
    db: Annotated[Session, Depends(get_db)],
    ctx: PermissionDep,
) -> SkillPackFileListResponse:
    pack = _get_pack(db, pack_id, ctx.tenant_id)
    rows = list(db.scalars(select(SkillPackFile).where(SkillPackFile.pack_id == pack.id).order_by(SkillPackFile.path)))
    items = []
    for row in rows:
        flags = []
        if row.risk_flags:
            try:
                import json as _json

                flags = list(_json.loads(row.risk_flags))
            except Exception:  # noqa: BLE001
                flags = []
        items.append(SkillPackFileOut(path=row.path, size=row.size, kind=row.kind, risk_flags=flags))
    return SkillPackFileListResponse(items=items, total=len(items))


@router.get("/{pack_id}/download", summary="导出技能包 zip")
def download_pack(
    pack_id: int,
    db: Annotated[Session, Depends(get_db)],
    ctx: PermissionDep,
) -> Response:
    pack = _get_pack(db, pack_id, ctx.tenant_id)
    files = svc.load_pack_files(db, pack)
    if not files:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="技能包内容为空或存储不可用")
    payload = svc.pack_files_to_zip(pack.name, files)
    return Response(
        content=payload,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{pack.name}.zip"'},
    )


# ── 市场 / 草拟（静态路径，必须在 /{pack_id} 之前）────────────────────────────


@router.get("/market/search", response_model=SkillPackMarketSearchResponse, summary="搜索 skills.sh 市场")
def market_search(
    ctx: OrgAdminDep,
    q: str = Query(..., min_length=1, max_length=100),
    limit: int = Query(default=20, ge=1, le=50),
) -> SkillPackMarketSearchResponse:
    try:
        items = svc.search_market(q, limit=limit)
    except SkillPackError as exc:
        raise _http_for_error(exc) from exc
    return SkillPackMarketSearchResponse(
        items=[SkillPackMarketItem(**item) for item in items], total=len(items), query=q
    )


@router.post("/market/install", response_model=SkillPackOut, status_code=status.HTTP_201_CREATED, summary="从市场安装")
def market_install(
    payload: SkillPackMarketInstallRequest,
    db: Annotated[Session, Depends(get_db)],
    ctx: OrgAdminDep,
) -> SkillPackOut:
    source = payload.source.strip().strip("/")
    if "/" not in source:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="来源需为 owner/repo 形式")
    repo_url = f"https://github.com/{source}.git"
    tmp_dir = None
    try:
        tmp_dir = svc.clone_repo(repo_url)
        files = svc.select_skill_from_repo(svc.read_tree_files(tmp_dir), payload.skill_name)
        pack, risk = _create(db, ctx, files, source_type="market", source_url=f"https://github.com/{source}")
        return _to_out(pack, risk)
    except SkillPackError as exc:
        svc.record_import(
            db, tenant_id=ctx.tenant_id, source_type="market", source_ref=source,
            operator_id=ctx.user_id, result=SKILL_IMPORT_FAILED, message=str(exc),
        )
        db.commit()
        raise _http_for_error(exc) from exc
    finally:
        if tmp_dir is not None:
            shutil.rmtree(tmp_dir, ignore_errors=True)


@router.get(
    "/market/skillhub/search",
    response_model=SkillHubMarketSearchResponse,
    summary="搜索 SkillHub 市场（skillhub.cn）",
)
def skillhub_market_search(
    ctx: OrgAdminDep,
    q: str = Query(default="", max_length=100, description="关键词；留空取热门"),
    page: int = Query(default=1, ge=1, le=100),
    page_size: int = Query(default=20, ge=1, le=50),
) -> SkillHubMarketSearchResponse:
    try:
        items, total = skillhub.search(q.strip(), page=page, page_size=page_size)
    except SkillPackError as exc:
        raise _http_for_error(exc) from exc
    return SkillHubMarketSearchResponse(
        items=[SkillHubMarketItem(**item) for item in items],
        total=total,
        page=page,
        page_size=page_size,
        query=q,
    )


@router.post(
    "/market/skillhub/install",
    response_model=SkillPackOut,
    status_code=status.HTTP_201_CREATED,
    summary="从 SkillHub 安装（zip 直下，不走 git）",
)
def skillhub_market_install(
    payload: SkillHubInstallRequest,
    db: Annotated[Session, Depends(get_db)],
    ctx: OrgAdminDep,
) -> SkillPackOut:
    """下载 → 归一化 → 落库。

    付费技能**允许安装**，只在 metadata 与响应里标 `requires_authorization=True`：
    能不能真跑起来取决于管理员是否已在该平台拿到授权，这一步不由我们拦。
    """
    namespace = payload.namespace.strip()
    slug = payload.slug.strip()
    ref = f"{namespace}/{slug}"
    history = {"tenant_id": ctx.tenant_id, "source_type": "market",
               "source_ref": ref, "operator_id": ctx.user_id}
    try:
        detail = skillhub.fetch_detail(namespace, slug)  # 尽力而为，失败返回 {}
        files = skillhub.download_pack(namespace, slug)
        # 中文 name（如「喜鹊标书解读」）不合规，用 ASCII slug 兜底，原名另存
        files, renamed_from = skillhub.normalize_import_name(files, fallback=slug)
        meta = skillhub.build_metadata(
            detail, namespace=namespace, slug=slug, renamed_from=renamed_from
        )
        pack, risk = _create(
            db, ctx, files,
            source_type="market",
            source_url=f"https://skillhub.cn/skills/{ref}",
            display_name=payload.display_name or skillhub.display_name_from(detail),
            extra_metadata=meta,
        )
        return _to_out(pack, risk)
    except SkillPackError as exc:
        svc.record_import(db, result=SKILL_IMPORT_FAILED, message=str(exc), **history)
        db.commit()
        raise _http_for_error(exc) from exc


@router.post("/draft", response_model=SkillPackDraftOut, summary="从示例反推技能包草稿")
def draft_from_example(
    payload: SkillPackDraftRequest,
    db: Annotated[Session, Depends(get_db)],
    ctx: OrgAdminDep,
) -> SkillPackDraftOut:
    try:
        manifest = svc.draft_manifest_from_text(
            db, tenant_id=ctx.tenant_id, source_text=payload.source_text, hints=payload.hints
        )
    except SkillPackError as exc:
        raise _http_for_error(exc) from exc
    return _draft_out(manifest, payload.source_text)


@router.post("/draft/audio", response_model=SkillPackDraftOut, summary="从录音反推技能包草稿")
def draft_from_audio(
    db: Annotated[Session, Depends(get_db)],
    ctx: OrgAdminDep,
    file: UploadFile = File(..., description="录音 / 视频文件"),
    hints: str = Form(default=""),
) -> SkillPackDraftOut:
    import tempfile
    from pathlib import Path

    suffix = Path(file.filename or "audio").suffix or ".wav"
    payload = file.file.read()
    if not payload:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="上传的文件为空")
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(prefix="skill_draft_", suffix=suffix, delete=False) as handle:
            handle.write(payload)
            tmp_path = Path(handle.name)
        text = svc.transcribe_audio_text(tmp_path)
        manifest = svc.draft_manifest_from_text(db, tenant_id=ctx.tenant_id, source_text=text, hints=hints)
    except SkillPackError as exc:
        raise _http_for_error(exc) from exc
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
    return _draft_out(manifest, text)


def _draft_out(manifest: SkillManifest, source_text: str) -> SkillPackDraftOut:
    return SkillPackDraftOut(
        name=manifest.name,
        description=manifest.description,
        body=manifest.body.strip(),
        skill_md=manifest.to_skill_md(),
        source_text=source_text[:2000],
    )


def _create(
    db: Session,
    ctx,
    files: dict[str, bytes],
    *,
    source_type: str,
    source_url: Optional[str] = None,
    display_name: Optional[str] = None,
    extra_metadata: Optional[dict[str, str]] = None,
) -> tuple[SkillPack, str]:
    """统一落库；返回 (pack, risk_level)。"""
    pack, analysis = svc.create_or_replace_pack(
        db, tenant_id=ctx.tenant_id, owner_id=ctx.user_id, files=files,
        source_type=source_type, source_url=source_url, display_name=display_name,
        extra_metadata=extra_metadata,
    )
    return pack, analysis.risk_level


# ── 导入（zip / git）────────────────────────────────────────────────────────


@router.post("/import", response_model=SkillPackOut, status_code=status.HTTP_201_CREATED, summary="上传 zip 导入")
def import_zip(
    db: Annotated[Session, Depends(get_db)],
    ctx: OrgAdminDep,
    file: UploadFile = File(..., description="技能包 zip"),
) -> SkillPackOut:
    data = file.file.read()
    if not data:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="上传的文件为空")
    try:
        files = svc.unpack_zip_bytes(data)
        pack, risk = _create(db, ctx, files, source_type="zip", source_url=file.filename)
        return _to_out(pack, risk)
    except SkillPackError as exc:
        svc.record_import(
            db, tenant_id=ctx.tenant_id, source_type="zip", source_ref=file.filename,
            operator_id=ctx.user_id, result=SKILL_IMPORT_REJECTED, message=str(exc),
        )
        db.commit()
        raise _http_for_error(exc) from exc


@router.post("/import/git", response_model=SkillPackOut, status_code=status.HTTP_201_CREATED, summary="从 git 仓库导入")
def import_git(
    payload: SkillPackGitImportRequest,
    db: Annotated[Session, Depends(get_db)],
    ctx: OrgAdminDep,
) -> SkillPackOut:
    tmp_dir = None
    try:
        tmp_dir = svc.clone_repo(payload.url, ref=payload.ref)
        files = svc.select_skill_from_repo(svc.read_tree_files(tmp_dir), payload.skill_name)
        pack, analysis = svc.create_or_replace_pack(
            db, tenant_id=ctx.tenant_id, owner_id=ctx.user_id, files=files,
            source_type="git", source_url=payload.url, display_name=payload.display_name,
        )
        return _to_out(pack, analysis.risk_level)
    except SkillPackError as exc:
        svc.record_import(
            db, tenant_id=ctx.tenant_id, source_type="git", source_ref=payload.url,
            operator_id=ctx.user_id, result=SKILL_IMPORT_FAILED, message=str(exc),
        )
        db.commit()
        raise _http_for_error(exc) from exc
    finally:
        if tmp_dir is not None:
            shutil.rmtree(tmp_dir, ignore_errors=True)


# ── 自建 / 编辑 / 附件 ──────────────────────────────────────────────────────


@router.post("", response_model=SkillPackDetailOut, status_code=status.HTTP_201_CREATED, summary="自建技能包")
def create_authored(
    payload: SkillPackAuthoredRequest,
    db: Annotated[Session, Depends(get_db)],
    ctx: OrgAdminDep,
) -> SkillPackDetailOut:
    manifest = SkillManifest(
        name=payload.name.strip(),
        description=payload.description.strip(),
        license=(payload.license or None),
        compatibility=(payload.compatibility or None),
        allowed_tools=(payload.allowed_tools or "").strip(),
        # 用户可能把整份 SKILL.md（含 frontmatter）粘进正文，统一下剥掉再重新生成
        body=svc.strip_frontmatter(payload.body or ""),
    )
    try:
        pack, analysis = svc.create_or_replace_pack(
            db, tenant_id=ctx.tenant_id, owner_id=ctx.user_id,
            files=_authored_files(manifest), source_type="authored",
            display_name=payload.display_name,
        )
    except SkillPackError as exc:
        raise _http_for_error(exc) from exc
    base = _to_out(pack, analysis.risk_level)
    return SkillPackDetailOut(**base.model_dump(), body=_read_skill_md(pack))


@router.put("/{pack_id}", response_model=SkillPackDetailOut, summary="编辑技能包（重新生成 SKILL.md）")
def update_pack(
    pack_id: int,
    payload: SkillPackAuthoredRequest,
    db: Annotated[Session, Depends(get_db)],
    ctx: OrgAdminDep,
) -> SkillPackDetailOut:
    pack = _get_pack(db, pack_id, ctx.tenant_id)
    if payload.name.strip() != pack.name:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="技能包名不可修改（它是包目录名与唯一标识）；如需改名请另存为新技能包",
        )
    # 保留已有附件，只重写 SKILL.md
    existing = svc.load_pack_files(db, pack)
    existing.pop("SKILL.md", None)
    # 未提交（None）= 沿用库里的旧值；提交空串 = 显式清空。
    # 编辑器只渲染部分字段，若这里一律 `payload.x or None`，编辑一次就会把
    # license / compatibility / allowed_tools 抹掉（导入包尤其明显）。
    manifest = SkillManifest(
        name=pack.name,
        description=payload.description.strip(),
        license=_merge_optional(pack.license, payload.license),
        compatibility=_merge_optional(pack.compatibility, payload.compatibility),
        allowed_tools=_merge_optional(pack.allowed_tools, payload.allowed_tools) or "",
        # 详情返回的 body 是整份 SKILL.md，编辑器会原样提交回来；不剥离会每次编辑叠一层 frontmatter
        body=svc.strip_frontmatter(payload.body or ""),
    )
    try:
        pack, analysis = svc.create_or_replace_pack(
            db, tenant_id=ctx.tenant_id, owner_id=ctx.user_id,
            files=_authored_files(manifest, existing), source_type=pack.source_type or "authored",
            # 没提交就沿用；显式清空则回退成包名（display_name 是 NOT NULL，不能置空）
            display_name=(
                pack.display_name
                if payload.display_name is None
                else (payload.display_name.strip() or pack.name)
            ),
            replace=True,
        )
    except SkillPackError as exc:
        raise _http_for_error(exc) from exc
    base = _to_out(pack, analysis.risk_level)
    if pack.status == SKILL_STATUS_ENABLED:
        _queue_delivery_sync(ctx.tenant_id)
    return SkillPackDetailOut(**base.model_dump(), body=_read_skill_md(pack))


@router.post("/{pack_id}/attachments", response_model=SkillPackDetailOut, summary="上传附件到技能包")
def add_attachment(
    pack_id: int,
    db: Annotated[Session, Depends(get_db)],
    ctx: OrgAdminDep,
    path: str = Form(..., description="包内相对路径，如 references/ref.md"),
    file: UploadFile = File(...),
) -> SkillPackDetailOut:
    pack = _get_pack(db, pack_id, ctx.tenant_id)
    rel = (path or "").replace("\\", "/").strip().lstrip("/")
    if not rel or rel == "SKILL.md" or ".." in rel.split("/"):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="非法或受保护的包内路径")
    data = file.file.read()
    if not data:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="上传的文件为空")
    if len(data) > settings.SKILL_PACK_MAX_FILE_BYTES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"单个附件超过上限（{settings.SKILL_PACK_MAX_FILE_BYTES // 1048576}MB）",
        )

    files = svc.load_pack_files(db, pack)
    files[rel] = data
    try:
        pack, analysis = svc.create_or_replace_pack(
            db, tenant_id=ctx.tenant_id, owner_id=ctx.user_id, files=files,
            source_type=pack.source_type or "authored", source_url=pack.source_url, replace=True,
        )
    except SkillPackError as exc:
        raise _http_for_error(exc) from exc
    base = _to_out(pack, analysis.risk_level)
    if pack.status == SKILL_STATUS_ENABLED:
        _queue_delivery_sync(ctx.tenant_id)
    return SkillPackDetailOut(**base.model_dump(), body=_read_skill_md(pack))


# ── 启停 / 脚本开关 / 删除 ──────────────────────────────────────────────────


@router.post("/{pack_id}/enable", response_model=SkillPackOut, summary="启用技能包")
def enable_pack(
    pack_id: int, db: Annotated[Session, Depends(get_db)], ctx: OrgAdminDep
) -> SkillPackOut:
    pack = _get_pack(db, pack_id, ctx.tenant_id)
    pack.status = SKILL_STATUS_ENABLED
    db.commit()
    db.refresh(pack)
    _queue_delivery_sync(ctx.tenant_id)
    return _to_out(pack, _risk_levels(db, [pack.id]).get(pack.id, "low"))


@router.post("/{pack_id}/disable", response_model=SkillPackOut, summary="停用技能包")
def disable_pack(
    pack_id: int, db: Annotated[Session, Depends(get_db)], ctx: OrgAdminDep
) -> SkillPackOut:
    pack = _get_pack(db, pack_id, ctx.tenant_id)
    pack.status = SKILL_STATUS_DISABLED
    db.commit()
    db.refresh(pack)
    _queue_delivery_sync(ctx.tenant_id)
    return _to_out(pack, _risk_levels(db, [pack.id]).get(pack.id, "low"))


@router.post("/{pack_id}/script-policy", response_model=SkillPackOut, summary="脚本开关（逐技能）")
def set_script_policy(
    pack_id: int,
    payload: SkillPackScriptPolicyRequest,
    db: Annotated[Session, Depends(get_db)],
    ctx: OrgAdminDep,
) -> SkillPackOut:
    pack = _get_pack(db, pack_id, ctx.tenant_id)
    if payload.enabled and pack.script_count == 0:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="该技能包里没有脚本，无需开启")
    pack.scripts_enabled = bool(payload.enabled)
    if pack.status == SKILL_STATUS_PENDING:
        pack.status = SKILL_STATUS_ENABLED if payload.enabled else SKILL_STATUS_PENDING
    db.commit()
    db.refresh(pack)
    return _to_out(pack, _risk_levels(db, [pack.id]).get(pack.id, "low"))


@router.delete("/{pack_id}", status_code=status.HTTP_204_NO_CONTENT, summary="删除技能包")
def delete_pack(
    pack_id: int, db: Annotated[Session, Depends(get_db)], ctx: OrgAdminDep
) -> None:
    pack = _get_pack(db, pack_id, ctx.tenant_id)
    svc.delete_pack_files(pack)
    db.execute(delete(SkillPackFile).where(SkillPackFile.pack_id == pack.id))
    db.delete(pack)
    db.commit()
    _queue_delivery_sync(ctx.tenant_id)
