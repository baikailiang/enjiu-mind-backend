import json
from time import monotonic
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from pydantic import BaseModel, Field, StringConstraints
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session
from uuid import uuid4

from app.api.deps import OrgAdminDep, PermissionDep, get_db
from app.api.v1.endpoints.desktop_plaza import doc_query, document, document_text, IMPORT_STATUS_SUCCESS, KnowledgeImportTask
from app.models.knowledge import KnowledgeBase
from app.models.school_market import SchoolMarketDraft, SchoolMarketRole
from app.models.tenant import DEFAULT_TENANT_ID, Grant, Role
from app.models.user import User
from app.services import school_audit_service as audit, school_connector_runtime, school_market
from app.services.permission_service import visible_kb_ids
from app.services.school_market_access import MEMBERSHIP, role_directory

router = APIRouter(prefix="/school-market", tags=["学校市场"])
Db = Annotated[Session, Depends(get_db)]
Kind = Literal["expert", "skill", "connector"]
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=60)]
ToolName = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_.-]{1,100}$")]


KIND_AUDIT_LABEL = {"expert": "专家", "skill": "技能", "connector": "连接器"}


def _audit_market(db, ctx, category, action, row, *, related_name="", detail=None, result="成功"):
    audit.record(
        db,
        tenant_id=ctx.tenant_id,
        actor_id=ctx.user_id,
        category=category,
        action=action,
        target_type=f"school_{row.kind}",
        target_id=row.slug,
        target_name=row.name,
        related_name=related_name,
        result=result,
        detail=detail or {},
    )


class DraftConfig(BaseModel):
    name: Name
    category: str = Field(default="", max_length=40)
    description: str = Field(default="", max_length=5000)
    instructions: str = Field(default="", max_length=60000)
    skill: str = Field(default="", max_length=49)
    knowledge_base_id: int | None = None
    mode: Literal["mcp", "http"] = "mcp"
    url: str = Field(default="", max_length=1024)
    tools: list[ToolName] = Field(default_factory=list, max_length=50)
    credential: str | None = Field(default=None, max_length=1024)
    clear_credential: bool = False
    query_parameter: str = Field(default="", pattern=r"^[A-Za-z0-9_-]{0,64}$")
    test_query: str = Field(default="", max_length=300)


class CreateInput(BaseModel):
    kind: Kind
    name: Name
    config: DraftConfig | None = None


class EditInput(DraftConfig):
    revision: int = Field(ge=1)


class Revision(BaseModel):
    revision: int = Field(ge=1)


class Assignment(BaseModel):
    enabled: bool


class ConnectorCall(BaseModel):
    version: str = Field(min_length=1, max_length=32)
    tool: Literal["query"]
    arguments: dict = Field(default_factory=dict, max_length=1)


class StatusItem(BaseModel):
    kind: Kind
    slug: str = Field(pattern=r"^school-[a-f0-9]{32}$")
    version: str = Field(default="", max_length=32)


@router.get("/items")
def list_drafts(kind: Kind, db: Db, ctx: OrgAdminDep):
    rows = db.scalars(select(SchoolMarketDraft).where(
        SchoolMarketDraft.tenant_id == ctx.tenant_id, SchoolMarketDraft.kind == kind,
    ).order_by(SchoolMarketDraft.name, SchoolMarketDraft.slug))
    return [school_market.row_view(db, row) for row in rows]


@router.post("/items", status_code=201)
def create(body: CreateInput, db: Db, ctx: OrgAdminDep):
    row = school_market.create(db, ctx, body.kind, body.name, commit=body.config is None)
    if body.config is not None:
        school_market.save(db, ctx, row, {**body.config.model_dump(), "revision": row.revision, "name": body.name})
    _audit_market(db, ctx, audit.CATEGORY_RESOURCE_CONFIG, f"创建{KIND_AUDIT_LABEL[body.kind]}", row)
    return school_market.row_view(db, row)


@router.get("/items/{slug}")
def detail(slug: str, db: Db, ctx: OrgAdminDep):
    row = school_market.draft_for(db, ctx, slug)
    result = school_market.row_view(db, row)
    if row.kind == "skill" and row.package:
        version = next((item for item in school_market.skill_versions(db, row) if item.semver == row.version), None)
        if version is not None and row.revision == row.published_revision:
            result["file_count"] = version.file_count
        else:
            result["file_count"] = school_market.skill_file_count(row)
    return result


@router.post("/skills/import", status_code=201)
def import_skill(db: Db, ctx: OrgAdminDep, file: Annotated[UploadFile, File()],
                 slug: Annotated[str, Form(max_length=49)] = ""):
    row = school_market.import_skill(db, ctx, package_data(file, 24), slug)
    _audit_market(db, ctx, audit.CATEGORY_RESOURCE_CONFIG, "导入技能", row, detail={"version": row.version})
    return school_market.row_view(db, row)


@router.post("/experts/import", status_code=201)
def import_expert(db: Db, ctx: OrgAdminDep, file: Annotated[UploadFile, File()]):
    row = school_market.import_expert(db, ctx, package_data(file, 32))
    _audit_market(db, ctx, audit.CATEGORY_RESOURCE_CONFIG, "导入专家", row, detail={"version": row.version})
    return school_market.row_view(db, row)


@router.get("/items/{slug}/bundled-skills")
def bundled_skills(slug: str, db: Db, ctx: OrgAdminDep):
    row = school_market.draft_for(db, ctx, slug)
    return school_market.list_bundled_skills(db, row)


@router.get("/items/{slug}/bundled-skills/{skill_id}")
def bundled_skill_detail(slug: str, skill_id: str, db: Db, ctx: OrgAdminDep):
    row = school_market.draft_for(db, ctx, slug)
    return school_market.get_bundled_skill(db, row, skill_id)


@router.post("/items/{slug}/bundled-skills", status_code=201)
def upload_bundled_skill(slug: str, db: Db, ctx: OrgAdminDep,
                         revision: Annotated[int, Form(ge=1)],
                         file: Annotated[UploadFile, File()]):
    row = school_market.draft_for(db, ctx, slug, lock=True)
    result = school_market.upload_bundled_skill(db, ctx, row, revision, package_data(file, 24))
    _audit_market(db, ctx, audit.CATEGORY_RESOURCE_CONFIG, "添加随包技能", row)
    return result


@router.put("/items/{slug}/bundled-skills/{skill_id}")
def replace_bundled_skill(slug: str, skill_id: str, db: Db, ctx: OrgAdminDep,
                          revision: Annotated[int, Form(ge=1)],
                          file: Annotated[UploadFile, File()]):
    row = school_market.draft_for(db, ctx, slug, lock=True)
    result = school_market.replace_bundled_skill(db, ctx, row, skill_id, revision, package_data(file, 24))
    _audit_market(db, ctx, audit.CATEGORY_RESOURCE_CONFIG, "更新随包技能", row)
    return result


@router.delete("/items/{slug}/bundled-skills/{skill_id}")
def remove_bundled_skill(slug: str, skill_id: str, db: Db, ctx: OrgAdminDep,
                         revision: Annotated[int, Query(ge=1)]):
    row = school_market.draft_for(db, ctx, slug, lock=True)
    result = school_market.remove_bundled_skill(db, ctx, row, skill_id, revision)
    _audit_market(db, ctx, audit.CATEGORY_RESOURCE_CONFIG, "移除随包技能", row)
    return result


@router.get("/items/{slug}/versions")
def versions(slug: str, db: Db, ctx: OrgAdminDep):
    row = school_market.draft_for(db, ctx, slug)
    return [{"version": item.semver, "published_at": item.published_at, "file_count": item.file_count,
             "is_current": item.semver == row.version} for item in school_market.skill_versions(db, row)]


@router.post("/items/{slug}/versions/{version}/activate")
def activate_version(slug: str, version: Annotated[str, StringConstraints(max_length=32)], body: Revision,
                     db: Db, ctx: OrgAdminDep):
    row = school_market.draft_for(db, ctx, slug, lock=True)
    school_market.activate_skill(db, ctx, row, version, body.revision)
    _audit_market(db, ctx, audit.CATEGORY_RESOURCE_CONFIG, "切换技能版本", row, detail={"version": version})
    return school_market.row_view(db, row)


@router.put("/items/{slug}")
def edit(slug: str, body: EditInput, db: Db, ctx: OrgAdminDep):
    row = school_market.draft_for(db, ctx, slug, lock=True)
    school_market.save(db, ctx, row, body.model_dump())
    _audit_market(db, ctx, audit.CATEGORY_RESOURCE_CONFIG, f"修改{KIND_AUDIT_LABEL[row.kind]}", row)
    return school_market.row_view(db, row)


@router.put("/items/{slug}/package")
def upload(slug: str, db: Db, ctx: OrgAdminDep, revision: Annotated[int, Form(ge=1)],
           file: Annotated[UploadFile, File()]):
    row = school_market.draft_for(db, ctx, slug, lock=True)
    school_market.save_package(db, row, revision, package_data(file, 32 if row.kind == "expert" else 24))
    _audit_market(db, ctx, audit.CATEGORY_RESOURCE_CONFIG, "更新能力包", row)
    return school_market.row_view(db, row)


def package_data(file: UploadFile, megabytes: int):
    limit = megabytes * 1024 * 1024
    data = file.file.read(limit + 1)
    if not data or len(data) > limit:
        raise HTTPException(413, "文件为空或超过上传上限")
    return data


@router.post("/items/{slug}/test")
def test_connector(slug: str, db: Db, ctx: OrgAdminDep):
    row = school_market.draft_for(db, ctx, slug, lock=True)
    if row.kind != "connector":
        raise HTTPException(400, "只能测试连接器")
    config = json.loads(row.config)
    if not config.get("url"):
        raise HTTPException(400, "请先填写接入地址并保存")
    start = monotonic()
    try:
        if config["mode"] == "http":
            school_connector_runtime.test_query(config)
            tools = ["query"]
        else:
            tools = school_connector_runtime.discover(config["url"])
    except HTTPException as error:
        school_market.record_connector_test(db, row, config, False, str(error.detail), start)
        _audit_market(db, ctx, audit.CATEGORY_RESOURCE_CONFIG, "测试连接器", row, result="失败")
        raise
    result = {**school_market.record_connector_test(db, row, config, True, "连接成功", start), "tools": tools}
    _audit_market(db, ctx, audit.CATEGORY_RESOURCE_CONFIG, "测试连接器", row)
    return result


@router.post("/items/{slug}/upload-enterprise")
def upload_enterprise(slug: str, db: Db, ctx: OrgAdminDep):
    row = school_market.draft_for(db, ctx, slug, lock=True)
    school_market.upload_enterprise(db, ctx, row)
    _audit_market(db, ctx, audit.CATEGORY_RESOURCE_CONFIG, "上传企业端", row, detail={"version": row.version})
    return school_market.row_view(db, row)


@router.post("/items/{slug}/publish")
def publish(slug: str, body: Revision, db: Db, ctx: OrgAdminDep):
    row = school_market.draft_for(db, ctx, slug, lock=True)
    school_market.publish(db, ctx, row, body.revision)
    _audit_market(db, ctx, audit.CATEGORY_RESOURCE_CONFIG, f"发布{KIND_AUDIT_LABEL[row.kind]}", row, detail={"version": row.version})
    return school_market.row_view(db, row)


@router.post("/items/{slug}/disable")
def disable(slug: str, db: Db, ctx: OrgAdminDep):
    row = school_market.draft_for(db, ctx, slug, lock=True)
    school_market.disable(db, ctx, row)
    _audit_market(db, ctx, audit.CATEGORY_RESOURCE_CONFIG, f"停用{KIND_AUDIT_LABEL[row.kind]}", row)
    return school_market.row_view(db, row)


def get_role(db: Session, ctx, role_id: int):
    role = db.scalar(role_directory(ctx.tenant_id).where(Role.id == role_id))
    if role is None:
        raise HTTPException(404, "学校角色不存在")
    return role


@router.put("/items/{slug}/roles/{role_id}")
def authorize_role(slug: str, role_id: int, body: Assignment, db: Db, ctx: OrgAdminDep):
    row = school_market.draft_for(db, ctx, slug, lock=True)
    role = get_role(db, ctx, role_id)
    entry = db.scalar(select(SchoolMarketRole).where(
        SchoolMarketRole.slug == slug, SchoolMarketRole.role_id == role_id,
    ))
    if body.enabled and entry is None:
        db.add(SchoolMarketRole(slug=slug, role_id=role_id))
    elif not body.enabled and entry is not None:
        db.delete(entry)
    else:
        return school_market.row_view(db, row)
    db.commit()
    _audit_market(
        db,
        ctx,
        audit.CATEGORY_OPEN_SCOPE,
        "开放给角色" if body.enabled else "撤回授权",
        row,
        related_name=str(role.name),
        detail={"role_id": role_id, "enabled": bool(body.enabled)},
    )
    return school_market.row_view(db, row)


class RoleInput(BaseModel):
    name: Name


def school_users(tenant: int):
    return select(User).where(func.coalesce(User.tenant_id, DEFAULT_TENANT_ID) == tenant)


@router.get("/audiences")
def audiences(db: Db, ctx: OrgAdminDep):
    memberships = db.execute(select(Grant.role_id, Grant.subject_id).where(
        Grant.tenant_id == ctx.tenant_id, Grant.resource_type == MEMBERSHIP,
        Grant.resource_id == ctx.tenant_id, Grant.subject_type == "user",
    )).all()
    return {
        "roles": [{"id": role.id, "name": role.name,
                   "builtin": role.is_builtin,
                   "members": [user for role_id, user in memberships if role_id == role.id]}
                  for role in db.scalars(role_directory(ctx.tenant_id).order_by(Role.id))],
        "members": [{"id": user.id, "name": user.username}
                    for user in db.scalars(school_users(ctx.tenant_id).where(User.is_active.is_(True)).order_by(User.username))],
        "knowledge": [{"id": knowledge.id, "name": knowledge.name} for knowledge in
                      db.scalars(select(KnowledgeBase).where(KnowledgeBase.id.in_(visible_kb_ids(db, ctx))))],
    }


@router.post("/audiences/roles", status_code=201)
def create_role(body: RoleInput, db: Db, ctx: OrgAdminDep):
    role = Role(tenant_id=ctx.tenant_id, code="school_market_" + uuid4().hex, name=body.name, scope="org")
    db.add(role)
    db.flush()
    db.commit()
    audit.record(
        db,
        tenant_id=ctx.tenant_id,
        actor_id=ctx.user_id,
        category=audit.CATEGORY_ROLE_PERMISSION,
        action="创建角色",
        target_type="role",
        target_id=role.id,
        target_name=role.name,
        detail={"scope": "org"},
    )
    return {"id": role.id, "name": role.name}


@router.put("/audiences/roles/{role_id}/members/{user_id}", status_code=204)
def assign_member(role_id: int, user_id: int, body: Assignment, db: Db, ctx: OrgAdminDep):
    role = get_role(db, ctx, role_id)
    if role.is_builtin or role.tenant_id != ctx.tenant_id:
        raise HTTPException(400, "内置角色由学校成员身份决定")
    member = db.scalar(school_users(ctx.tenant_id).where(User.id == user_id))
    if member is None:
        raise HTTPException(404, "本校成员不存在")
    # Serialize membership updates for the same role.
    db.scalar(select(Role).where(Role.id == role_id).with_for_update())
    fields = dict(tenant_id=ctx.tenant_id, resource_type=MEMBERSHIP, resource_id=ctx.tenant_id,
                  subject_type="user", subject_id=user_id, role_id=role_id)
    stmt = select(Grant).filter_by(**fields)
    existing = db.scalar(stmt)
    changed = False
    if body.enabled:
        if existing is None:
            db.add(Grant(**fields, granted_by=ctx.user_id))
            changed = True
    elif existing is not None:
        db.execute(delete(Grant).filter_by(**fields))
        changed = True
    if changed:
        db.commit()
        audit.record(
            db,
            tenant_id=ctx.tenant_id,
            actor_id=ctx.user_id,
            category=audit.CATEGORY_ROLE_PERMISSION,
            action="委派角色成员" if body.enabled else "移除角色成员",
            target_type="user",
            target_id=member.id,
            target_name=member.username,
            related_name=str(role.name),
            detail={"role_id": role_id, "enabled": bool(body.enabled)},
        )


@router.get("/access/{kind}/{slug}")
def access(kind: Kind, slug: str, db: Db, ctx: PermissionDep, version: str = ""):
    return school_market.runtime(db, ctx, kind, slug, version)[0]


@router.post("/status")
def status(items: Annotated[list[StatusItem], Field(max_length=100)], db: Db, ctx: PermissionDep):
    result = {}
    for item in items:
        try:
            result[item.slug] = school_market.runtime(db, ctx, item.kind, item.slug, item.version)[0]
        except HTTPException as error:
            result[item.slug] = {"reason": error.detail}
    return result


@router.post("/connectors/{slug}/call")
def call(slug: str, body: ConnectorCall, db: Db, ctx: PermissionDep):
    _, conf = school_market.runtime(db, ctx, "connector", slug, body.version)
    if conf.get("mode") != "http":
        raise HTTPException(404, "此连接器没有学校只读查询工具")
    return {"result": school_connector_runtime.query(conf, body.arguments)}


@router.get("/experts/{slug}/knowledge")
def knowledge(slug: str, version: str, db: Db, ctx: PermissionDep):
    allowed, _ = school_market.runtime(db, ctx, "expert", slug, version)
    if not (kb := allowed["knowledge_base_id"]):
        return {"documents": []}
    rows = db.scalars(doc_query(ctx, kb).where(KnowledgeImportTask.status == IMPORT_STATUS_SUCCESS)
                      .order_by(KnowledgeImportTask.task_id).limit(5))
    documents = []
    for row in rows:
        task = document(db, ctx, kb, row.task_id)
        text, _ = document_text(db, task)
        documents.append({"id": row.task_id, "name": row.filename or row.task_id, "text": text[:3000]})
    return {"documents": documents}
