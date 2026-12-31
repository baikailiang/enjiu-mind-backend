import hashlib
import io
import json
import re
import tarfile
import zipfile
from datetime import datetime, timezone
from time import monotonic
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.secret_box import encrypt_secret
from app.models.connector_market import ConnectorMarketItem, ConnectorMarketVersion
from app.models.expert_market import ExpertMarketItem, ExpertMarketVersion
from app.models.knowledge import KnowledgeBase
from app.models.school_market import (
    SchoolMarketBundledSkill,
    SchoolMarketDraft,
    SchoolMarketEnterpriseUpload,
    SchoolMarketRelease,
    SchoolMarketRole,
)
from app.models.skill_market import SkillMarketItem, SkillMarketVersion, VERSION_STATUS_PUBLISHED
from app.services import connector_market_service, enterprise_pool_client, expert_market_service, skill_market_service
from app.services import expert_package
from app.services import school_connector_runtime
from app.services.permission_service import PermissionContext, visible_kb_ids
from app.services.school_market_access import PREFIX, require_access
from app.services.storage import get_storage

KINDS = ("expert", "skill", "connector")
HTTP_HOST = "school-market.invalid"
BUNDLED_SKILL_RESOURCE_RE = re.compile(r"^resources/[^\\/:*?\"<>|\x00-\x1f]{1,100}\.(md|txt|docx)$")


def draft_for(db: Session, ctx: PermissionContext, slug: str, *, lock=False):
    stmt = select(SchoolMarketDraft).where(
        SchoolMarketDraft.slug == slug, SchoolMarketDraft.tenant_id == ctx.tenant_id,
    )
    row = db.scalar(stmt.with_for_update() if lock else stmt)
    if row is None:
        raise HTTPException(404, "学校能力不存在")
    return row


def row_view(db: Session, row: SchoolMarketDraft):
    config = json.loads(row.config)
    secret = config.pop("credential", "")
    test = config.pop("last_test", None)
    try:
        with db.begin_nested():
            record = db.scalar(select(SchoolMarketEnterpriseUpload).where(
                SchoolMarketEnterpriseUpload.tenant_id == row.tenant_id,
                SchoolMarketEnterpriseUpload.slug == row.slug,
            ))
    except SQLAlchemyError:
        record = None
    if record is None:
        enterprise_status = "not_uploaded"
    elif record.version == row.version:
        enterprise_status = "uploaded" if record.status == "uploaded" else "failed"
    else:
        enterprise_status = "outdated"
    return {
        "slug": row.slug, "kind": row.kind, "name": row.name, "enabled": row.enabled,
        "revision": row.revision, "published_revision": row.published_revision, "version": row.version,
        "has_package": row.package is not None, "has_credential": bool(secret), "config": config, "last_test": test,
        "roles": list(db.scalars(select(SchoolMarketRole.role_id).where(SchoolMarketRole.slug == row.slug))),
        "enterprise_status": enterprise_status,
        "enterprise_version": record.version if record else "",
        "enterprise_pool_id": record.pool_id if record else "",
        "enterprise_uploaded_at": record.uploaded_at.isoformat() if record and record.uploaded_at else None,
        "enterprise_error": record.error_message if record else "",
    }


def create(db: Session, ctx: PermissionContext, kind: str, name: str, *, commit=True):
    row = SchoolMarketDraft(slug=PREFIX + uuid4().hex, tenant_id=ctx.tenant_id, kind=kind, name=name)
    db.add(row)
    db.commit() if commit else db.flush()
    return row


def check_revision(row: SchoolMarketDraft, revision: int):
    if row.revision != revision:
        raise HTTPException(409, "配置已变化，请刷新后重试")


def save(db: Session, ctx: PermissionContext, row: SchoolMarketDraft, values: dict):
    check_revision(row, values.pop("revision"))
    row.name = values.pop("name")
    existing = json.loads(row.config)
    pending_refs = existing.get("pending_skill_refs")
    secret = values.pop("credential", None)
    clear = values.pop("clear_credential", False)
    if row.kind == "connector" and not clear and (secret or existing.get("mode") == values["mode"]):
        values["credential"] = encrypt_secret(secret) if secret else existing.get("credential", "")
    if (row.kind == "connector" and not secret and not clear and existing.get("last_test")
            and all(values.get(key) == existing.get(key) for key in ("mode", "url", "query_parameter", "test_query"))):
        values["last_test"] = existing["last_test"]
    if values.get("skill"):
        skill = draft_for(db, ctx, values["skill"])
        if row.kind != "expert" or skill.kind != "skill":
            raise HTTPException(400, "引用的学校技能无效")
    if values.get("knowledge_base_id") and (
        row.kind != "expert" or values["knowledge_base_id"] not in visible_kb_ids(db, ctx)
    ):
        raise HTTPException(400, "引用的学校知识库不可用")
    if pending_refs is not None:
        values["pending_skill_refs"] = pending_refs
    row.config = json.dumps(values, ensure_ascii=False)
    row.revision += 1
    db.commit()


def save_package(db: Session, row: SchoolMarketDraft, revision: int, package: bytes):
    check_revision(row, revision)
    try:
        if row.kind == "expert":
            expert_package.parse_expert_package(package)
        elif row.kind == "skill":
            skill_market_service._parse_package(package, slug_override=row.slug, version_override="1.0.0")
        else:
            connector_market_service._parse_package(package, slug_override=row.slug, version_override="1.0.0")
    except (expert_package.ExpertPackageError, skill_market_service.SkillMarketError,
            connector_market_service.ConnectorMarketError) as exc:
        raise HTTPException(400, str(exc)) from exc
    row.package = package
    row.revision += 1
    db.commit()


def import_skill(db: Session, ctx: PermissionContext, data: bytes, slug=""):
    try:
        parsed = skill_market_service._parse_package(data, slug_override="school-import", version_override="1.0.0", allow_wrapped=True)
        normalized = io.BytesIO()
        with zipfile.ZipFile(normalized, "w", zipfile.ZIP_DEFLATED) as archive:
            for path, contents in parsed.files.items():
                archive.writestr(path, contents)
        canonical = normalized.getvalue()
        # Check the exact bytes which will be stored and later published.
        skill_market_service._parse_package(canonical, slug_override="school-import", version_override="1.0.0")
    except skill_market_service.SkillMarketError as exc:
        raise HTTPException(exc.status, exc.message) from exc
    if slug:
        row = draft_for(db, ctx, slug, lock=True)
    else:
        name = parsed.name[:60]
        if db.scalar(select(SchoolMarketDraft.slug).where(
            SchoolMarketDraft.tenant_id == ctx.tenant_id, SchoolMarketDraft.kind == "skill", SchoolMarketDraft.name == name,
        ).limit(1)) is not None:
            raise HTTPException(409, "已有同名技能，请在技能详情中导入新版本")
        row = create(db, ctx, "skill", name, commit=False)
    if row.kind != "skill":
        raise HTTPException(400, "只能为学校技能导入 ZIP")
    if row.package:
        current = skill_market_service._parse_package(row.package, slug_override=row.slug, version_override="1.0.0")
        if current.fingerprint == parsed.fingerprint:
            return row
    row.package = canonical
    config = json.loads(row.config or "{}")
    if not config.get("category") and parsed.category:
        config["category"] = parsed.category[:40]
        row.config = json.dumps(config, ensure_ascii=False)
    row.revision += 1
    db.commit()
    return row


def skill_file_count(row: SchoolMarketDraft):
    return skill_market_service._parse_package(row.package, slug_override=row.slug, version_override="1.0.0").file_count


def record_connector_test(db: Session, row: SchoolMarketDraft, config: dict, success: bool, message: str, start: float):
    result = {"success": success, "message": message, "latency_ms": round((monotonic() - start) * 1000),
              "tested_at": datetime.now(timezone.utc).isoformat()}
    row.config = json.dumps({**config, "last_test": result}, ensure_ascii=False)
    db.commit()
    return result


def _canonical_skill_zip(files: dict[str, bytes]) -> bytes:
    target = io.BytesIO()
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:
        for name in sorted(files):
            info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(info, files[name])
    return target.getvalue()


def _load_bundled_files(content: bytes) -> dict[str, bytes]:
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            return {info.filename: archive.read(info) for info in archive.infolist() if not info.is_dir()}
    except (zipfile.BadZipFile, OSError, ValueError) as exc:
        raise HTTPException(400, "随包技能包内容损坏，请重新上传") from exc


def _bundled_actions(files: dict[str, bytes]) -> list[dict[str, str]]:
    raw = files.get("actions.json")
    if not raw:
        return []
    try:
        items = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return []
    if not isinstance(items, list):
        return []
    actions: list[dict[str, str]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        language = item.get("language")
        if language not in ("javascript", "powershell"):
            language = "powershell"
        actions.append({
            "id": str(item.get("id") or ""),
            "language": language,
            "description": str(item.get("description") or ""),
        })
    return actions


def _bundled_resource_names(files: dict[str, bytes]) -> list[str]:
    return sorted(path[len("resources/"):] for path in files if path.startswith("resources/"))


def _parse_bundled_skill(data: bytes, forced_id: str = ""):
    try:
        pkg = skill_market_service._parse_package(data, slug_override=forced_id, allow_wrapped=True)
    except skill_market_service.SkillMarketError as exc:
        raise HTTPException(exc.status, exc.message) from exc
    skill_id = forced_id or pkg.slug
    if not expert_package.AGENT_RE.fullmatch(skill_id):
        raise HTTPException(400, "技能标识只能包含小写字母、数字和连字符，长度 2–48 位")
    for path in pkg.files:
        if path in ("SKILL.md", "actions.json") or BUNDLED_SKILL_RESOURCE_RE.fullmatch(path):
            continue
        raise HTTPException(400, f"随包技能包含不允许的文件：{path}")
    content = _canonical_skill_zip(pkg.files)
    return pkg, skill_id, content, hashlib.sha256(content).hexdigest()


def _release_bundled_digests(db: Session, row: SchoolMarketDraft):
    if not row.version:
        return None
    release = db.get(SchoolMarketRelease, (row.slug, row.version))
    if release is None:
        return None
    try:
        config = json.loads(release.config)
    except (TypeError, ValueError):
        return {}
    meta = config.get("_bundled_skills")
    if not isinstance(meta, list):
        return None
    return {
        str(item.get("skill_id")): str(item.get("digest") or "")
        for item in meta if isinstance(item, dict)
    }


def _bundled_status(db: Session, row: SchoolMarketDraft, skill: SchoolMarketBundledSkill, digests=None) -> str:
    if digests is None:
        digests = _release_bundled_digests(db, row)
    if digests is None:
        if row.version and row.enabled and row.published_revision == row.revision:
            return "published"
        return "unpublished"
    if skill.skill_id not in digests:
        return "unpublished"
    return "published" if digests[skill.skill_id] == skill.digest else "changed"


def _bundled_view(db: Session, row: SchoolMarketDraft, skill: SchoolMarketBundledSkill,
                  *, detail: bool = False, digests=None) -> dict:
    files = _load_bundled_files(skill.content)
    actions = _bundled_actions(files)
    resources = _bundled_resource_names(files)
    data = {
        "skill_id": skill.skill_id,
        "name": skill.name or skill.skill_id,
        "version": skill.version,
        "tools": json.loads(skill.tools or "[]"),
        "status": _bundled_status(db, row, skill, digests),
        "actions_count": len(actions),
        "resources_count": len(resources),
    }
    if detail:
        data.update({
            "skill_md": files.get("SKILL.md", b"").decode("utf-8-sig", errors="replace"),
            "actions": actions,
            "resources": resources,
            "digest": skill.digest,
            "format_valid": True,
            "execution_verified": False,
        })
    return data


def list_bundled_skills(db: Session, row: SchoolMarketDraft):
    if row.kind != "expert":
        raise HTTPException(400, "只能查看专家的随包技能")
    rows = list(db.scalars(select(SchoolMarketBundledSkill).where(
        SchoolMarketBundledSkill.slug == row.slug,
    ).order_by(SchoolMarketBundledSkill.skill_id)))
    digests = _release_bundled_digests(db, row)
    return [_bundled_view(db, row, skill, digests=digests) for skill in rows]


def get_bundled_skill(db: Session, row: SchoolMarketDraft, skill_id: str):
    if row.kind != "expert":
        raise HTTPException(400, "只能查看专家的随包技能")
    skill = db.get(SchoolMarketBundledSkill, (row.slug, skill_id))
    if skill is None:
        raise HTTPException(404, "随包技能不存在")
    return _bundled_view(db, row, skill, detail=True)


def upload_bundled_skill(db: Session, ctx: PermissionContext, row: SchoolMarketDraft, revision: int, data: bytes):
    if row.kind != "expert":
        raise HTTPException(400, "只能为专家添加随包技能")
    check_revision(row, revision)
    pkg, skill_id, content, digest = _parse_bundled_skill(data)
    existing = db.get(SchoolMarketBundledSkill, (row.slug, skill_id))
    if existing is not None:
        if existing.digest == digest:
            return {"revision": row.revision, "skill_id": skill_id, "repeated": True}
        raise HTTPException(409, f"当前专家已包含标识为「{skill_id}」的技能，请使用替换")
    db.add(SchoolMarketBundledSkill(
        slug=row.slug, skill_id=skill_id, name=(pkg.name or skill_id)[:120],
        version=(pkg.semver or "1.0.0")[:32],
        tools=json.dumps(pkg.allowed_tools, ensure_ascii=False),
        content=content, digest=digest,
    ))
    row.revision += 1
    db.commit()
    return {"revision": row.revision, "skill_id": skill_id, "repeated": False}


def replace_bundled_skill(db: Session, ctx: PermissionContext, row: SchoolMarketDraft,
                          skill_id: str, revision: int, data: bytes):
    if row.kind != "expert":
        raise HTTPException(400, "只能替换专家的随包技能")
    check_revision(row, revision)
    existing = db.get(SchoolMarketBundledSkill, (row.slug, skill_id))
    if existing is None:
        raise HTTPException(404, "随包技能不存在")
    pkg, normalized_id, content, digest = _parse_bundled_skill(data, forced_id=skill_id)
    if existing.digest == digest:
        return {"revision": row.revision, "skill_id": normalized_id, "repeated": True}
    existing.name = (pkg.name or skill_id)[:120]
    existing.version = (pkg.semver or "1.0.0")[:32]
    existing.tools = json.dumps(pkg.allowed_tools, ensure_ascii=False)
    existing.content = content
    existing.digest = digest
    row.revision += 1
    db.commit()
    return {"revision": row.revision, "skill_id": normalized_id, "repeated": False}


def remove_bundled_skill(db: Session, ctx: PermissionContext, row: SchoolMarketDraft,
                         skill_id: str, revision: int):
    if row.kind != "expert":
        raise HTTPException(400, "只能移除专家的随包技能")
    check_revision(row, revision)
    existing = db.get(SchoolMarketBundledSkill, (row.slug, skill_id))
    if existing is None:
        raise HTTPException(404, "随包技能不存在")
    db.delete(existing)
    row.revision += 1
    db.commit()
    return {"revision": row.revision, "skill_id": skill_id}


def import_expert(db: Session, ctx: PermissionContext, data: bytes):
    try:
        pkg = expert_package.parse_expert_package(data)
    except expert_package.ExpertPackageError as exc:
        raise HTTPException(400, exc.message) from exc
    plugin = pkg.plugin
    refs = plugin.get("skillRefs") or []
    if len(refs) > 1:
        raise HTTPException(
            400,
            f"该专家包引用了 {len(refs)} 个独立技能，当前学校端仅支持关联一项学校技能，请整理后再导入",
        )
    row = SchoolMarketDraft(
        slug=PREFIX + uuid4().hex, tenant_id=ctx.tenant_id, kind="expert",
        name=(pkg.display_name or "导入专家")[:120], config="{}", package=data,
        revision=1, published_revision=0, version="", enabled=False,
    )
    config: dict = {"description": pkg.description, "instructions": pkg.agent_md, "category": pkg.category}
    if len(refs) == 1 and isinstance(refs[0], dict):
        ref = refs[0]
        config["pending_skill_refs"] = [{
            "id": str(ref.get("id") or ""),
            "version": str(ref.get("version") or ""),
            "loading": ref.get("loading") if ref.get("loading") in ("required", "on-demand") else "on-demand",
        }]
    row.config = json.dumps(config, ensure_ascii=False)
    db.add(row)
    db.flush()
    for item in plugin.get("skills") or []:
        if isinstance(item, str):
            skill_id, meta = item, {}
        elif isinstance(item, dict):
            skill_id, meta = item.get("id"), item
        else:
            continue
        if not isinstance(skill_id, str) or not skill_id:
            continue
        prefix = f"skills/{skill_id}/"
        skill_files: dict[str, bytes] = {}
        for path, content in pkg.files.items():
            if path == prefix + "SKILL.md":
                skill_files["SKILL.md"] = content
            elif path == prefix + "actions.json":
                skill_files["actions.json"] = content
            elif path.startswith(prefix + "resources/"):
                skill_files["resources/" + path[len(prefix + "resources/"):]] = content
        if "SKILL.md" not in skill_files:
            continue
        normalized = _canonical_skill_zip(skill_files)
        tools = meta.get("tools") if isinstance(meta.get("tools"), list) else []
        db.add(SchoolMarketBundledSkill(
            slug=row.slug, skill_id=skill_id,
            name=str(meta.get("name") or skill_id)[:120],
            version=str(meta.get("version") or "1")[:32],
            tools=json.dumps(tools, ensure_ascii=False),
            content=normalized, digest=hashlib.sha256(normalized).hexdigest(),
        ))
    db.commit()
    db.refresh(row)
    return row


def expert_bundle(db: Session, row: SchoolMarketDraft, config: dict, version: str) -> bytes:
    files: dict[str, bytes] = {}
    if row.package:
        try:
            with tarfile.open(fileobj=io.BytesIO(row.package), mode="r:gz") as archive:
                for member in archive:
                    if not member.isfile():
                        continue
                    name = member.name.replace("\\", "/")
                    while name.startswith("./"):
                        name = name[2:]
                    if name.startswith("skills/"):
                        continue
                    content = archive.extractfile(member)
                    if content:
                        files[name] = content.read()
        except (tarfile.TarError, OSError, EOFError) as exc:
            raise HTTPException(400, "专家包内容损坏，请重新导入") from exc
        if "plugin.json" not in files:
            raise HTTPException(400, "专家包缺少 plugin.json")
        plugin = json.loads(files["plugin.json"])
    else:
        plugin = {"format": "enjiu-expert-1", "agentName": "main", "agents": ["main"], "skills": []}

    bundled = list(db.scalars(select(SchoolMarketBundledSkill).where(
        SchoolMarketBundledSkill.slug == row.slug,
    ).order_by(SchoolMarketBundledSkill.skill_id)))
    skill_meta = []
    skill_tools: list[str] = []
    for skill in bundled:
        skill_files = _load_bundled_files(skill.content)
        tools = json.loads(skill.tools or "[]")
        if not isinstance(tools, list):
            tools = []
        skill_meta.append({
            "id": skill.skill_id, "name": skill.name or skill.skill_id,
            "version": skill.version or "1", "tools": tools,
        })
        skill_tools.extend(tool for tool in tools if isinstance(tool, str))
        for path, content in skill_files.items():
            if path == "SKILL.md":
                files[f"skills/{skill.skill_id}/SKILL.md"] = content
            elif path == "actions.json":
                files[f"skills/{skill.skill_id}/actions.json"] = content
            elif path.startswith("resources/"):
                files[f"skills/{skill.skill_id}/{path}"] = content
    plugin["skills"] = skill_meta
    permissions = plugin.get("permissions")
    if not isinstance(permissions, dict):
        permissions = {}
        plugin["permissions"] = permissions
    existing_tools = permissions.get("tools") if isinstance(permissions.get("tools"), list) else []
    merged_tools: list[str] = []
    for tool in [*existing_tools, *skill_tools]:
        if isinstance(tool, str) and tool not in merged_tools:
            merged_tools.append(tool)
    permissions["tools"] = merged_tools

    refs = plugin.get("skillRefs") or []
    if refs:
        if len(refs) != 1:
            raise HTTPException(
                400,
                f"专家包引用了 {len(refs)} 个独立技能，当前学校端仅支持关联一项学校技能，请调整后再发布",
            )
        if not config.get("skill"):
            ref = refs[0] if isinstance(refs[0], dict) else {}
            name = ref.get("id") or "外部技能"
            raise HTTPException(
                400,
                f"专家包引用了独立技能「{name}」，请先在“引用资源”中绑定对应的学校技能后再发布",
            )
        plugin["skillRefs"] = []

    agent_name = str(plugin.get("agentName") or "main")
    instructions = config.get("instructions", "").strip()
    if instructions:
        files["agents/" + agent_name + ".md"] = instructions.encode()
    if not files.get("agents/" + agent_name + ".md", b"").strip():
        raise HTTPException(400, "请填写专家指令或导入专家包")
    category = (
        str(config.get("category") or "").strip()
        if "category" in config
        else str(plugin.get("category") or plugin.get("profession") or "").strip()
    )[:40]
    plugin.update(
        bundle=row.slug,
        version=version,
        displayName=row.name,
        displayDescription=config.get("description") or plugin.get("displayDescription", ""),
        profession=category,
        category=category,
        resourceId="ex_" + row.slug[7:],
    )
    files["plugin.json"] = json.dumps(plugin, ensure_ascii=False).encode()
    target = io.BytesIO()
    with tarfile.open(fileobj=target, mode="w:gz") as archive:
        for name, value in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(value)
            archive.addfile(info, io.BytesIO(value))
    return target.getvalue()


def connector_bundle(row: SchoolMarketDraft, config: dict, version: str) -> bytes:
    files = {}
    if row.package and config.get("mode") != "http" and not config.get("url"):
        files = connector_market_service._read_zip(row.package)
        plugin = json.loads(files["plugin.json"])
    else:
        mode = config.get("mode")
        url = config.get("url", "").strip()
        if not url:
            raise HTTPException(400, "请填写连接器地址或上传 MCP 连接器包")
        if mode == "http":
            school_connector_runtime.test_query(config)
            # The actual address and school credential never enter the package.
            url = f"https://{HTTP_HOST}/{row.slug}"
        tools = ["query"] if mode == "http" else config.get("tools", [])
        if not tools:
            raise HTTPException(400, "请先发现并勾选 MCP 工具")
        if mode != "http" and not set(tools).issubset(school_connector_runtime.discover(url)):
            raise HTTPException(409, "MCP 开放的工具已变化，请重新发现并勾选")
        plugin = {"description": config.get("description", ""), "extensions": {
            "ai.enjiu": {"displayName": row.name, "allowedTools": tools,
                         "scheduledReadOnly": mode == "http"},
        }}
        files["mcp.json"] = json.dumps({"mcpServers": {"school": {"url": url}}}).encode()
    plugin.update(name=row.slug, version=version)
    plugin["extensions"]["ai.enjiu"]["displayName"] = row.name
    files["plugin.json"] = json.dumps(plugin, ensure_ascii=False).encode()
    result = io.BytesIO()
    with zipfile.ZipFile(result, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, value in files.items():
            archive.writestr(name, value)
    return result.getvalue()


def skill_bundle(row: SchoolMarketDraft, config: dict, version: str):
    raw = row.package
    if not raw:
        raise HTTPException(400, "请先上传技能 ZIP")
    # Validate the original before reading files into memory.
    parsed = skill_market_service._parse_package(raw, slug_override=row.slug, version_override=version)
    target = io.BytesIO()
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as output:
        for path, contents in parsed.files.items():
            if path == "SKILL.md":
                text = contents.decode("utf-8-sig").replace("\r\n", "\n")
                header = skill_market_service._FRONTMATTER_RE.match(text)
                fields, body = (header.group(1), header.group(2) or "") if header else ("", text)
                fields = re.sub(r"(?mi)^(?:name|title|display_name|version):[^\n]*\n?", "", fields)
                name = re.sub(r"[\r\n]+", " ", row.name)
                description = config.get("description", "").strip()
                if description:
                    fields = re.sub(r"(?mi)^description:[^\n]*\n?", "", fields)
                    fields += "\ndescription: " + " ".join(description.splitlines())
                category = (
                    str(config.get("category") or "").strip()
                    if "category" in config
                    else str(parsed.category or "").strip()
                )[:40]
                fields = re.sub(r"(?mi)^category:[^\n]*\n?", "", fields)
                if category:
                    fields += "\ncategory: " + " ".join(category.splitlines())
                contents = (f"---\nname: {name}\nversion: {version}\n{fields.strip()}\n---\n{body}").encode()
            output.writestr(path, contents)
    return target.getvalue()


def market_row(db: Session, row: SchoolMarketDraft):
    model = {"expert": ExpertMarketItem, "skill": SkillMarketItem, "connector": ConnectorMarketItem}[row.kind]
    key = model.bundle if row.kind == "expert" else model.slug
    return db.scalar(select(model).where(model.tenant_id == row.tenant_id, key == row.slug))


def skill_versions(db: Session, row: SchoolMarketDraft):
    if row.kind != "skill":
        raise HTTPException(404, "学校技能不存在")
    market = market_row(db, row)
    if market is None:
        return []
    return list(db.scalars(select(SkillMarketVersion).join(
        SchoolMarketRelease,
        (SchoolMarketRelease.slug == row.slug) & (SchoolMarketRelease.version == SkillMarketVersion.semver),
    ).where(SkillMarketVersion.item_id == market.id, SkillMarketVersion.status == VERSION_STATUS_PUBLISHED)
        .order_by(SkillMarketVersion.id.desc())))


def activate_skill(db: Session, ctx: PermissionContext, row: SchoolMarketDraft, version: str, revision: int):
    check_revision(row, revision)
    if not any(release.semver == version for release in skill_versions(db, row)):
        raise HTTPException(404, "学校技能版本不存在")
    if row.version != version:
        market_row(db, row).latest_version = version
        row.version = version
        db.commit()


def publish(db: Session, ctx: PermissionContext, row: SchoolMarketDraft, revision: int):
    check_revision(row, revision)
    if row.version and row.published_revision == revision:
        if not row.enabled:
            market_row(db, row).status = "published"
            row.enabled = True
            db.commit()
        return
    config = json.loads(row.config)
    version = f"1.0.{revision - 1}"
    if revision > 10000:
        raise HTTPException(409, "发布版本数超过上限")
    if skill_slug := config.get("skill"):
        skill = draft_for(db, ctx, skill_slug)
        if skill.kind != "skill" or not skill.enabled:
            raise HTTPException(409, "请先启用引用的学校技能")
    if kb := config.get("knowledge_base_id"):
        if kb not in visible_kb_ids(db, ctx):
            raise HTTPException(403, "引用的知识库不可用")
    try:
        if row.kind == "expert":
            expert_market_service.publish(db, ctx, expert_bundle(db, row, config, version), managed=True)
        elif row.kind == "connector":
            connector_market_service.publish(db, ctx, connector_bundle(row, config, version), managed=True)
        else:
            skill_market_service.publish(
                db, ctx, skill_bundle(row, config, version),
                slug=row.slug, version=version,
                category=str(config.get("category") or "").strip(),
                managed=True,
            )
    except (expert_market_service.ExpertMarketError, skill_market_service.SkillMarketError,
            connector_market_service.ConnectorMarketError) as exc:
        raise HTTPException(exc.status, exc.message) from exc
    release_config = json.loads(row.config)
    if row.kind == "expert":
        bundled = list(db.scalars(select(SchoolMarketBundledSkill).where(
            SchoolMarketBundledSkill.slug == row.slug,
        ).order_by(SchoolMarketBundledSkill.skill_id)))
        release_config["_bundled_skills"] = [
            {"skill_id": item.skill_id, "digest": item.digest} for item in bundled
        ]
    db.add(SchoolMarketRelease(slug=row.slug, version=version,
                               config=json.dumps(release_config, ensure_ascii=False)))
    row.version = version
    row.published_revision = revision
    row.enabled = True
    db.commit()


def disable(db: Session, ctx: PermissionContext, row: SchoolMarketDraft):
    if row.enabled:
        market_row(db, row).status = "disabled"
        row.enabled = False
        db.commit()


def runtime(db: Session, ctx: PermissionContext, kind: str, slug: str, version: str = ""):
    row = require_access(db, ctx, kind, slug)
    released = db.get(SchoolMarketRelease, (slug, version or row.version))
    if released is None:
        raise HTTPException(404, "学校能力版本不存在")
    config = json.loads(released.config)
    dependencies = []
    if skill := config.get("skill"):
        granted = require_access(db, ctx, "skill", skill)
        dependencies.append({"slug": skill, "version": granted.version})
    if kb := config.get("knowledge_base_id"):
        if kb not in visible_kb_ids(db, ctx) or not db.get(KnowledgeBase, kb):
            raise HTTPException(403, "当前账号无权访问专家引用的知识库")
    return {
        "version": version or row.version, "dependencies": dependencies,
        "knowledge_base_id": config.get("knowledge_base_id"),
        "mode": config.get("mode") if kind == "connector" else None,
    }, config


def _published_package_bytes(db: Session, row: SchoolMarketDraft) -> bytes:
    market = market_row(db, row)
    if market is None:
        raise HTTPException(409, "请先发布当前版本后再上传企业端")
    if row.kind == "expert":
        version = db.scalar(select(ExpertMarketVersion).where(
            ExpertMarketVersion.item_id == market.id,
            ExpertMarketVersion.semver == row.version,
            ExpertMarketVersion.status == "published",
        ))
    elif row.kind == "skill":
        version = db.scalar(select(SkillMarketVersion).where(
            SkillMarketVersion.item_id == market.id,
            SkillMarketVersion.semver == row.version,
            SkillMarketVersion.status == VERSION_STATUS_PUBLISHED,
        ))
    else:
        version = db.scalar(select(ConnectorMarketVersion).where(
            ConnectorMarketVersion.item_id == market.id,
            ConnectorMarketVersion.semver == row.version,
            ConnectorMarketVersion.status == "published",
        ))
    if version is None:
        raise HTTPException(409, "已发布版本不存在，请重新发布后再上传企业端")
    if row.kind == "expert":
        storage_key = version.storage_key
    elif row.kind == "skill":
        scope = "public" if market.tenant_id is None else str(market.tenant_id)
        storage_key = f"skill-market/tenants/{scope}/{market.slug}/{row.version}.zip"
    else:
        scope = "public" if market.tenant_id is None else str(market.tenant_id)
        storage_key = f"connector-market/{scope}/{market.slug}/{row.version}.zip"
    try:
        handle = get_storage().open(storage_key)
        try:
            return handle.read()
        finally:
            handle.close()
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(503, "已发布能力包暂不可用，请稍后重试") from exc


def _enterprise_metadata(db: Session, row: SchoolMarketDraft, config: dict) -> dict:
    metadata: dict = {"version": row.version}
    if row.kind == "expert":
        bundled = list(db.scalars(select(SchoolMarketBundledSkill).where(
            SchoolMarketBundledSkill.slug == row.slug,
        ).order_by(SchoolMarketBundledSkill.skill_id)))
        metadata["bundled_skills"] = [
            {"id": item.skill_id, "name": item.name or item.skill_id, "version": item.version or "1"}
            for item in bundled
        ]
        metadata["knowledge_base_excluded"] = bool(config.get("knowledge_base_id"))
    elif row.kind == "connector":
        mode = config.get("mode") or "mcp"
        metadata["mode"] = mode
        metadata["tools"] = list(config.get("tools") or []) if mode == "mcp" else ["query"]
        if mode == "http":
            metadata["runtime"] = "school-http"
    return metadata


def _save_enterprise_record(
    db: Session,
    *,
    tenant_id: int,
    slug: str,
    version: str,
    digest: str,
    pool_id: str,
    status: str,
    error_message: str = "",
) -> None:
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    record = db.scalar(select(SchoolMarketEnterpriseUpload).where(
        SchoolMarketEnterpriseUpload.tenant_id == tenant_id,
        SchoolMarketEnterpriseUpload.slug == slug,
    ))
    if record is None:
        record = SchoolMarketEnterpriseUpload(tenant_id=tenant_id, slug=slug)
        db.add(record)
    record.version = version
    record.digest = digest
    record.pool_id = pool_id
    record.status = status
    record.error_message = error_message[:500]
    record.uploaded_at = now if status == "uploaded" else None
    record.updated_at = now
    db.commit()


def upload_enterprise(db: Session, ctx: PermissionContext, row: SchoolMarketDraft) -> SchoolMarketDraft:
    if not row.enabled or not row.version or row.published_revision != row.revision:
        raise HTTPException(409, "请先发布当前版本后再上传企业端")
    config = json.loads(row.config)
    if row.kind == "expert" and config.get("skill"):
        raise HTTPException(409, "专家引用了独立学校技能，暂不支持上传企业端")
    if not enterprise_pool_client.configured():
        raise HTTPException(503, "尚未配置企业端公共池接口")
    package = _published_package_bytes(db, row)
    digest = hashlib.sha256(package).hexdigest()
    metadata = _enterprise_metadata(db, row, config)
    try:
        result = enterprise_pool_client.upload_capability(
            kind=row.kind,
            name=row.name,
            description=str(config.get("description") or ""),
            category=str(config.get("category") or "").strip()[:40],
            tags=[],
            version=row.version,
            origin_slug=row.slug,
            metadata=metadata,
            package=package,
        )
    except HTTPException as exc:
        _save_enterprise_record(
            db,
            tenant_id=row.tenant_id,
            slug=row.slug,
            version=row.version,
            digest=digest,
            pool_id="",
            status="failed",
            error_message=str(exc.detail),
        )
        raise
    except Exception as exc:  # noqa: BLE001
        _save_enterprise_record(
            db,
            tenant_id=row.tenant_id,
            slug=row.slug,
            version=row.version,
            digest=digest,
            pool_id="",
            status="failed",
            error_message="上传失败，请稍后重试",
        )
        raise HTTPException(502, "上传企业端公共池失败，请稍后重试") from exc
    pool_id = str(result.get("id") or "")
    if not pool_id:
        _save_enterprise_record(
            db, tenant_id=row.tenant_id, slug=row.slug, version=row.version,
            digest=digest, pool_id="", status="failed", error_message="企业端未返回公共池标识",
        )
        raise HTTPException(502, "企业端未返回公共池标识")
    _save_enterprise_record(
        db,
        tenant_id=row.tenant_id,
        slug=row.slug,
        version=row.version,
        digest=digest,
        pool_id=pool_id,
        status="uploaded",
    )
    db.commit()
    return row
