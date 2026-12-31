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
from app.services import skillhub_service as skillhub
from app.services.skill_pack_service import SkillManifest, SkillPackError
from app.services.storage import StorageError, get_storage

router = APIRouter(prefix="/skill-packs", tags=["技能包"])
log = logging.getLogger(__name__)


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



