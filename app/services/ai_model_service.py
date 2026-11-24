"""
AI 模型登记的服务层：增删改查 + 默认模型的唯一性维护。

规则集中在这里，接口层只做参数校验与响应组装：

- **归属隔离**：模型默认只属于登记它的组织，列表 / 详情 / 运行时的解析都按
  「本租户 OR 平台级」过滤（见 `list_models` / `get_visible` / `_tenant_scope`）；
- 大语言模型、视觉模型与重排序模型只允许云厂商（`deploy_type=cloud`），向量模型两种都行；
- 云厂商模型必须选厂商，本地部署不允许带厂商；
- 同一个模型在一个归属内只能登记一次（见 `duplicate_of`，显示名称不参与判定）；
- 每个用途里只能有一个激活的模型，**按归属各算一个**（见 `_clear_other_defaults`）；
- 密钥更新时不传等于不改（前端编辑时拿不到明文，只能拿到脱敏值）；
- 向量模型不支持手动填写模型名：必须来自厂商目录（本地部署则来自本地清单）
  的候选，目录外的名字新建会被拦（见 `validate_payload`）；维度由服务端按
  厂商 + 模型名查目录定（见 `_resolve_dimension`），不接受请求传入。
"""
import logging
from typing import Any, Optional

from sqlalchemy import and_, case, func, or_, select, update
from sqlalchemy.orm import Session

from app.models.ai_model import (
    DEPLOY_TYPE_CLOUD,
    DEPLOY_TYPE_LOCAL,
    MODEL_TYPE_EMBEDDING,
    MODEL_TYPE_LLM,
    PLATFORM_TENANT_ID,
    AiModel,
)
from app.models.knowledge import KnowledgeBase
from app.schemas.ai_model import AiModelCreate, AiModelUpdate
from app.services import model_catalog


log = logging.getLogger(__name__)

# 只有向量模型可以本地部署，其他用途必须走云厂商
LOCAL_CAPABLE_TYPES = (MODEL_TYPE_EMBEDDING,)


class ModelValidationError(ValueError):
    """配置不合法，由接口层转成 400。"""


def validate_payload(payload: AiModelCreate) -> None:
    """建之前先把「用途 × 部署方式 × 厂商」这三者的组合校验一遍。"""
    if (
        payload.deploy_type == DEPLOY_TYPE_LOCAL
        and payload.model_type not in LOCAL_CAPABLE_TYPES
    ):
        raise ModelValidationError("大语言模型、视觉模型与重排序模型只支持云厂商接入")

    if payload.deploy_type == DEPLOY_TYPE_CLOUD:
        if not payload.vendor:
            raise ModelValidationError("云厂商模型必须选择厂商")
        if payload.vendor not in model_catalog.VENDOR_MODELS:
            raise ModelValidationError(f"未知的云厂商：{payload.vendor}")
        if not payload.api_key.strip():
            raise ModelValidationError("云厂商模型必须填写 API Key")
    elif payload.vendor:
        raise ModelValidationError("本地部署的模型不需要选择厂商")

    _reject_unfilled_api_base(payload.api_base)

    # 向量模型不允许手动填写模型名：必须来自厂商目录（本地部署则来自本地清单）
    # 的候选。目录外的名字服务端查不到维度（见 _resolve_dimension），配置出来
    # 的模型也没法保证能调通。其余用途（llm / vlm / rerank）不在此限
    if payload.model_type == MODEL_TYPE_EMBEDDING:
        if payload.deploy_type == DEPLOY_TYPE_LOCAL:
            choices = model_catalog.LOCAL_EMBEDDING_MODELS
        else:
            choices = model_catalog.VENDOR_MODELS.get(payload.vendor, {}).get(
                MODEL_TYPE_EMBEDDING, []
            )
        if not any(c.value == payload.model_name for c in choices):
            raise ModelValidationError(
                "向量模型不支持手动填写，请从厂商目录的候选模型中选择"
            )


def _resolve_dimension(
    *,
    model_type: str,
    deploy_type: str,
    vendor: str,
    model_name: str,
) -> Optional[int]:
    """向量维度：从目录里按「厂商 + 模型名」查，查不到返回 None。

    维度决定建向量集合时写进 schema 的那个数字（见 embedding_client），填错的代价
    要到建集合或跑索引时才显形，而且错在离填错的地方很远的一步。它本来就是模型的
    物理属性，由服务端查目录定，不接受请求传入。返回 None 表示目录里没有这个
    模型名——create 已被 validate_payload 拦住（模型名必须在候选里），到不了这；
    update 里查不到（存量目录外模型名、未换名）保留原值。
    另几类用途没有维度，一律返回 None。
    """
    if model_type != MODEL_TYPE_EMBEDDING:
        return None
    dim = model_catalog.dimension_for(model_type, deploy_type, vendor, model_name)
    return dim or None


def _reject_unfilled_api_base(api_base: str) -> None:
    """地址里还留着 `{占位符}` 就别让它进库。

    百炼的向量地址带一段工作空间 ID 要用户自己填（见 model_catalog.VENDOR_API_BASE_VARS）。
    没填就存下来的话，前端看着是一条正常的模型，真去调用才在 worker 里报域名解析失败，
    离出错的地方隔了一整条链路——在这儿拦住，错误信息才落在填错的那个人面前。
    """
    left = api_base.find("{")
    if left == -1:
        return
    right = api_base.find("}", left)
    name = api_base[left + 1 : right] if right != -1 else ""
    raise ModelValidationError(
        f"接口地址里的「{name}」还没填写" if name else "接口地址里还有没填写的占位符"
    )


def _tenant_scope(tenant_id: Optional[int]):
    """模型归属条件：本租户 OR 平台级（超管显式共享出来的那批）。

    `tenant_id` 为 None（调用方没有租户上下文）时**只认平台级** —— 宁可让链路
    查不到模型去回落环境变量，也不能让它随机取到别的组织的记录：那记录里带着
    别人的 API Key 与接口地址。加隔离之前这里是 `db.scalar` 直接取第一条，
    两个组织登记同一厂商同一模型时谁先谁被取到。
    """
    if tenant_id is None:
        return AiModel.tenant_id == PLATFORM_TENANT_ID
    return or_(
        AiModel.tenant_id == int(tenant_id),
        AiModel.tenant_id == PLATFORM_TENANT_ID,
    )


def usable_by(record: AiModel, tenant_id: Optional[int]) -> bool:
    """这条记录能不能被某个租户使用：平台级人人都能用，其余必须同租户。"""
    if int(record.tenant_id) == PLATFORM_TENANT_ID:
        return True
    return tenant_id is not None and int(record.tenant_id) == int(tenant_id)


def _ownership_order(tenant_id: Optional[int]) -> list:
    """「本组织优先于平台级」的排序项，给候选多于一条的解析查询用。

    同一个厂商同一个模型名，本组织登记了一份、平台级也共享了一份时，取哪一份
    必须是**确定的**：本组织那份（用户自己填的接口地址与密钥）优先。

    不加这个排序，`db.scalar` 在没有 ORDER BY 时返回哪一行由存储引擎决定 —— 今天
    取到自己的、明天取到平台的，用户看到的就是「密钥时不时不生效」。平台级本身
    是超管显式共享的，取到它不算越权，但不该靠运气。

    `tenant_id` 为 None 时没有「本组织」可言（此时候选里也只剩平台级），返回空。
    """
    if tenant_id is None:
        return []
    # 0 是平台级哨兵值，直接 ASC 会把它排在前面，所以显式给本租户一个更小的键
    return [case((AiModel.tenant_id == int(tenant_id), 0), else_=1), AiModel.id.asc()]


def list_models(
    db: Session, ctx: Any = None, *, model_type: Optional[str] = None
) -> tuple[list[AiModel], int]:
    """列出当前用户可见的模型，可按用途筛。默认模型排在最前，其余按创建时间倒序。

    `ctx`（PermissionContext）决定归属过滤：本租户的模型 + 平台级共享的模型。
    不传 ctx 时只返回平台级（不传就不该看到别家的）。
    """
    stmt = select(AiModel)
    if ctx is not None:
        stmt = stmt.where(and_(*ctx.model_read_conditions(AiModel)))
    else:
        stmt = stmt.where(AiModel.tenant_id == PLATFORM_TENANT_ID)
    if model_type:
        stmt = stmt.where(AiModel.model_type == model_type)
    total: int = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    items = db.scalars(
        stmt.order_by(AiModel.is_default.desc(), AiModel.id.desc())
    ).all()
    return list(items), total


def get_by_id(db: Session, model_id: int) -> Optional[AiModel]:
    """按主键取记录。**不含归属过滤**，调用方必须自己再过 `get_visible`。"""
    return db.get(AiModel, model_id)


def get_visible(db: Session, model_id: int, ctx: Any) -> Optional[AiModel]:
    """按主键取一条**当前用户可见**的记录，不可见一律返回 None。

    详情 / 编辑 / 删除 / 设为默认都走它，让「看不看得见」只有一处口径。返回 None
    的调用方请回 404 而不是 403 —— 403 等于告诉对方「这个 id 是存在的，只是不归
    你」，`ai_models.id` 是自增整数可以直接枚举，那就成了跨组织的探测工具。
    （同样的口径见 `workflow_engine.executors.knowledge._check_kb`。）
    """
    if ctx is None:
        return None
    return db.scalar(
        select(AiModel).where(
            AiModel.id == model_id,
            and_(*ctx.model_read_conditions(AiModel)),
        )
    )


def name_taken(
    db: Session,
    *,
    model_type: str,
    name: str,
    tenant_id: int,
    exclude_id: Optional[int] = None,
) -> bool:
    """**同一归属内**、同一用途下显示名是否已被占用。

    两个组织各配一个叫「qwen3.8-max」的模型是正常的，不该互相挡住；平台级与
    租户内也各算各的。
    """
    stmt = select(AiModel.id).where(
        AiModel.model_type == model_type,
        AiModel.name == name,
        AiModel.tenant_id == int(tenant_id),
    )
    if exclude_id is not None:
        stmt = stmt.where(AiModel.id != exclude_id)
    return db.scalar(stmt) is not None


def duplicate_of(
    db: Session,
    *,
    model_type: str,
    deploy_type: str,
    vendor: str,
    model_name: str,
    api_base: str,
    tenant_id: int,
    exclude_id: Optional[int] = None,
) -> Optional[AiModel]:
    """同一个模型在**同一归属内**是否已经登记过，撞上了就把那条记录返回。

    判定口径与表上的 uq_ai_models_identity 一致：归属 + 用途 + 部署方式 + 厂商 +
    模型名 + 接口地址。**显示名称不算**——改个显示名称再存一遍，调的还是同一个
    模型，那是重复登记。密钥也不算：同一个接口换把密钥仍然是同一个模型。
    """
    stmt = select(AiModel).where(
        AiModel.model_type == model_type,
        AiModel.deploy_type == deploy_type,
        AiModel.vendor == vendor,
        AiModel.model_name == model_name,
        AiModel.api_base == api_base,
        AiModel.tenant_id == int(tenant_id),
    )
    if exclude_id is not None:
        stmt = stmt.where(AiModel.id != exclude_id)
    return db.scalars(stmt.limit(1)).first()



def _clear_other_defaults(
    db: Session,
    *,
    model_type: str,
    tenant_id: int,
    keep_id: Optional[int],
) -> None:
    """把**同一归属、同一用途**里其他记录的 is_default 清掉。

    同一个用途下只能有一条激活的模型，设为默认就是把同用途的其他记录让位 ——
    但让位范围只限自己这个归属。加租户维度之前这里只按 `model_type` 过滤，
    于是甲组织一设默认，乙组织同用途的默认就被清掉了，乙组织的知识库检索
    会突然发现「默认向量模型」没了。
    """
    stmt = (
        update(AiModel)
        .where(
            AiModel.model_type == model_type,
            AiModel.tenant_id == int(tenant_id),
            AiModel.is_default.is_(True),
        )
        .values(is_default=False)
        .execution_options(synchronize_session=False)
    )
    if keep_id is not None:
        stmt = stmt.where(AiModel.id != keep_id)
    db.execute(stmt)


def create(
    db: Session,
    payload: AiModelCreate,
    *,
    tenant_id: int,
    owner_id: Optional[int] = None,
) -> AiModel:
    """新建一条模型配置。**这个归属内**这一用途还没有激活的模型时，第一条自动激活。"""
    validate_payload(payload)
    scoped_tenant = int(tenant_id)

    # 「这一归属、这一用途下还没有模型，第一条自动激活」
    group = select(AiModel.id).where(
        AiModel.model_type == payload.model_type,
        AiModel.tenant_id == scoped_tenant,
    )
    has_any = db.scalar(select(func.count()).select_from(group.subquery()))
    is_default = payload.is_default or not has_any

    record = AiModel(
        tenant_id=scoped_tenant,
        owner_id=owner_id,
        name=payload.name,
        model_type=payload.model_type,
        deploy_type=payload.deploy_type,
        vendor=payload.vendor,
        model_name=payload.model_name,
        api_base=payload.api_base,
        api_key=payload.api_key.strip(),
        dimension=_resolve_dimension(
            model_type=payload.model_type,
            deploy_type=payload.deploy_type,
            vendor=payload.vendor,
            model_name=payload.model_name,
        ),
        is_default=is_default,
        enabled=payload.enabled,
        remark=payload.remark,
    )
    db.add(record)
    db.flush()
    if is_default:
        _clear_other_defaults(
            db,
            model_type=record.model_type,
            tenant_id=scoped_tenant,
            keep_id=record.id,
        )
    db.commit()
    db.refresh(record)
    log.info(
        "已登记模型：id=%s 归属=%s 用途=%s 部署=%s 厂商=%s 模型=%s",
        record.id,
        "平台级" if scoped_tenant == PLATFORM_TENANT_ID else scoped_tenant,
        record.model_type,
        record.deploy_type,
        record.vendor or "-",
        record.model_name,
    )
    return record



def update_model(db: Session, record: AiModel, payload: AiModelUpdate) -> AiModel:
    """更新。`api_key` 不传表示保留原密钥，传空串表示清空。"""
    data = payload.model_dump(exclude_unset=True)

    if data.get("api_base"):
        _reject_unfilled_api_base(data["api_base"])

    # 向量模型换模型名时同样只认目录候选（同 create 的口径）。没换名字的存量
    # 目录外模型（手动填写还在的年代登记的）不拦：它的维度保留原值，其余字段
    # 照常可改
    if (
        record.model_type == MODEL_TYPE_EMBEDDING
        and data.get("model_name")
        and data["model_name"] != record.model_name
    ):
        if record.deploy_type == DEPLOY_TYPE_LOCAL:
            choices = model_catalog.LOCAL_EMBEDDING_MODELS
        else:
            choices = model_catalog.VENDOR_MODELS.get(record.vendor, {}).get(
                MODEL_TYPE_EMBEDDING, []
            )
        if not any(c.value == data["model_name"] for c in choices):
            raise ModelValidationError(
                "向量模型不支持手动填写，请从厂商目录的候选模型中选择"
            )

    # dimension 走单独的口径（目录值 / 查不到保留原值），不进上面那批直拷字段
    for field in ("name", "model_name", "api_base", "enabled", "remark"):
        if field in data and data[field] is not None:
            setattr(record, field, data[field])

    # 换了模型名维度就跟着换：目录里查得到的按目录算（同 create）；查不到
    # （存量的目录外模型名、未换名）保留原值——集合 schema 是按原维度建的，
    # 静默改成别的值会让记录与向量库集合对不上
    if record.model_type == MODEL_TYPE_EMBEDDING:
        resolved = _resolve_dimension(
            model_type=record.model_type,
            deploy_type=record.deploy_type,
            vendor=record.vendor,
            model_name=record.model_name,
        )
        if resolved is not None:
            record.dimension = resolved

    # 密钥：没传就不动；传了（哪怕是空串）就按传的值覆盖
    if "api_key" in data and data["api_key"] is not None:
        new_key = data["api_key"].strip()
        if record.deploy_type == DEPLOY_TYPE_CLOUD and not new_key:
            raise ModelValidationError("云厂商模型必须填写 API Key")
        record.api_key = new_key

    if data.get("is_default"):
        record.is_default = True
        _clear_other_defaults(
            db,
            model_type=record.model_type,
            tenant_id=record.tenant_id,
            keep_id=record.id,
        )
    elif "is_default" in data and data["is_default"] is False:
        record.is_default = False

    db.commit()
    db.refresh(record)
    return record


def set_default(db: Session, record: AiModel) -> AiModel:
    """把某条设为它所在用途里激活的模型。停用状态的不允许激活。"""
    if not record.enabled:
        raise ModelValidationError("已停用的模型不能激活")
    _clear_other_defaults(
        db,
        model_type=record.model_type,
        tenant_id=record.tenant_id,
        keep_id=record.id,
    )
    record.is_default = True
    db.commit()
    db.refresh(record)
    return record


def delete(db: Session, record: AiModel) -> None:
    """删除。删掉激活的那条后，把**同一归属、同一用途**里剩余启用的第一条顶上来。

    同一归属、同一用途里没有别的了就空着，由用户自己再配一个。加租户维度之前
    这里找的是全表同用途的记录，会把别的组织的模型扶成自己组织的默认。
    """
    was_default = record.is_default
    model_type = record.model_type
    tenant_id = int(record.tenant_id)
    db.delete(record)
    db.flush()

    if was_default:
        stmt = select(AiModel).where(
            AiModel.model_type == model_type,
            AiModel.tenant_id == tenant_id,
            AiModel.enabled.is_(True),
        )
        fallback = db.scalars(stmt.order_by(AiModel.id.desc()).limit(1)).first()
        if fallback is not None:
            fallback.is_default = True
    db.commit()



def kb_tenant_id(db: Session, kb_id: Optional[int]) -> Optional[int]:
    """知识库所属租户；查不到返回 None。

    调用链路里凡是以知识库为锚点的模型解析，都用它把租户带下去 —— 任务行、
    检索、图谱抽取这些地方手上都有 kb_id，却都不带租户，这也是原先模型解析
    会落到全表默认记录上的原因之一。

    返回 None 表示「拿不到租户」，下游会退化成只认平台级模型（安全侧的保守
    取值），不会退化成「谁先谁被取到」。
    """
    if not kb_id:
        return None
    kb = db.get(KnowledgeBase, int(kb_id))
    if kb is None or kb.tenant_id is None:
        return None
    return int(kb.tenant_id)


def get_valid_embedding_model(
    db: Session, model_id: int, *, tenant_id: Optional[int] = None
) -> AiModel:
    """校验一个 id 指向「本租户可用的、启用中的向量模型」，否则抛 ModelValidationError。

    知识库的向量入库走的是文本向量链路（OCR/转写出的文字切块后向量化），
    所以这里只认向量模型这一类。

    **归属**：只能绑本租户的、或平台级的模型。别组织的记录一律按「不存在」处理，
    文案与真不存在时一模一样 —— 建库接口能按 id 逐个试出别的组织配了哪些模型，
    报错分开写就等于把 api_base / 名称泄露出去。
    """
    record = db.get(AiModel, model_id)
    if record is None or record.model_type != MODEL_TYPE_EMBEDDING:
        raise ModelValidationError("向量模型不存在或不是向量模型")
    if not usable_by(record, tenant_id):
        raise ModelValidationError("向量模型不存在或不是向量模型")
    if not record.enabled:
        raise ModelValidationError("该向量模型已停用，请先在模型中心启用")
    return record


def get_default_embedding_model(
    db: Session, *, tenant_id: Optional[int] = None
) -> Optional[AiModel]:
    """默认的向量模型（本租户优先，其次平台级）。"""
    return get_default_model(db, MODEL_TYPE_EMBEDDING, tenant_id=tenant_id)


def resolve_kb_embedding_model(db: Session, kb_id: int) -> Optional[AiModel]:
    """解析一个知识库实际使用的向量模型。

    顺序：知识库显式配置的优先（若该模型已被删除 / 停用 / **不属于本库所属租户**，
    视为未配置直接回落）；没配置就落到本库所属租户的默认向量模型；两者都没有
    返回 None —— 调用方拿到 None 就是「没解析到向量模型」，会如实报错。
    （以前这里写「由调用方按 settings 的 EMBEDDING_* 兜底」，那份环境变量兜底
    早已删除，注释是陈旧描述。）

    归属从知识库自己身上取（`kb.tenant_id`），调用方不用额外传租户 —— 这条路径
    原先会落到全表的默认记录上，意味着甲租户的知识库可能用乙租户登记的向量模型
    （连同乙的 API Key）去入库，向量却写进甲自己的集合。
    """
    kb = db.get(KnowledgeBase, kb_id)
    tenant_id: Optional[int] = kb_tenant_id(db, kb_id)
    if kb is not None and kb.embedding_model_id:
        record = db.get(AiModel, kb.embedding_model_id)
        if (
            record is not None
            and record.enabled
            and record.model_type == MODEL_TYPE_EMBEDDING
            and usable_by(record, tenant_id)
        ):
            return record
    return get_default_embedding_model(db, tenant_id=tenant_id)


def get_default_model(
    db: Session, model_type: str, *, tenant_id: Optional[int] = None
) -> Optional[AiModel]:
    """某个用途下「标记为默认且启用」的那条记录，按归属解析。

    本租户自己的默认优先，其次平台级共享的默认。`tenant_id` 为 None 时**只认
    平台级**：调用方没有租户上下文时，宁可查不到让链路回落环境变量，也不能
    随手取到某个组织登记的那条（那种「谁先谁被取到」正是跨租户读密钥的入口）。
    """
    stmt = select(AiModel).where(
        AiModel.model_type == model_type,
        AiModel.is_default.is_(True),
        AiModel.enabled.is_(True),
        _tenant_scope(tenant_id),
    )
    if tenant_id is None:
        return db.scalars(stmt.limit(1)).first()
    stmt = stmt.order_by(
        case((AiModel.tenant_id == int(tenant_id), 0), else_=1),
        AiModel.id.desc(),
    )
    return db.scalars(stmt.limit(1)).first()


def resolve_agent_model(
    db: Session, model_id: Optional[int], ctx: Any
) -> Optional[AiModel]:
    """任务/文档智能体单次运行使用的模型。

    显式传 id 时校验可见性；不传时使用模型中心的本租户/平台默认模型。
    默认模型也没有就返回 None，由 agent-engine 回落到 YAML/.env。
    """
    if ctx is None:
        return None
    if model_id is None:
        return get_default_model(
            db, MODEL_TYPE_LLM, tenant_id=ctx.tenant_id
        )
    record = get_visible(db, model_id, ctx)
    if (
        record is None
        or record.model_type != MODEL_TYPE_LLM
        or not record.enabled
    ):
        return None
    return record


def _agent_base_url(record: AiModel) -> str:
    """模型中心的 OpenAI 地址 -> dsh 使用的 Messages 地址。

    DeepSeek 官方的 OpenAI 兼容地址是 /v1，而 dsh 的 deepseek 适配器走
    Anthropic Messages 协议，默认根地址是 /anthropic。直接把 /v1 传给 dsh
    会请求 /v1/messages 并返回 404，所以这里做一次厂商级适配。
    """
    base = (record.api_base or "").strip().rstrip("/")
    if (getattr(record, "vendor", "") or "").strip().lower() == "deepseek" and base in {
        "https://api.deepseek.com",
        "https://api.deepseek.com/v1",
    }:
        return "https://api.deepseek.com/anthropic"
    return base


def agent_model_override(record: Optional[AiModel]) -> Optional[dict[str, Any]]:
    """模型中心记录 -> agent-engine 单次 run 的模型覆盖。

    dsh 的 provider 只负责选择调用适配器；本地/兼容 OpenAI 的模型统一走内置
    deepseek-official 适配器，真正的地址、模型名和密钥来自模型中心记录。
    """
    if record is None:
        return None
    return {
        "provider": "deepseek-official",
        "model": record.model_name,
        "base_url": _agent_base_url(record),
        "api_key": record.api_key,
    }


def resolve_registered_model(
    db: Session,
    model_type: str,
    *,
    tenant_id: Optional[int] = None,
    vendor: object = None,
    model_name: object = None,
) -> Optional[AiModel]:
    """按「厂商 + 模型名」找回模型中心里对应的那条记录，供调用链路取接口地址与密钥。

    存在的意义：**用户是在模型中心把 API Key / 接口地址填进去的，调用时就该用
    这条路填的值**，而不是让用户去改 .env（终端用户不可能去配环境变量）。

    匹配顺序（都只认启用的、**且属于本租户或平台级**的记录）：

    1. 厂商 + 模型名都给 → 精确匹配这两项（导入向导选完模型就是这种，客户端会把
       记录的 vendor/model_name 一起带上）；
    2. 只给了模型名 → 按模型名匹配；
    3. 只给了厂商 → 该厂商下优先默认、其次任意一条启用记录；
    4. 都没给 → 该用途下的默认记录。

    前三条里只要候选多于一条（本组织登记了一份、平台级也共享了一份），一律
    **取本组织那份** —— 见 `_ownership_order`。同一厂商同一模型名在三个归属里
    都登记过的部署并不罕见（平台给一份公共的，各组织再配自己的密钥提高配额），
    不显式排序就等于把「用谁的密钥」交给存储引擎决定。

    查不到返回 None，调用方自行决定回落到环境变量还是报错。
    """
    vendor_key = str(vendor or "").strip()
    name = str(model_name or "").strip()
    order = _ownership_order(tenant_id)
    base = select(AiModel).where(
        AiModel.model_type == model_type,
        AiModel.enabled.is_(True),
        _tenant_scope(tenant_id),
    )
    if vendor_key and name:
        record = db.scalars(
            base.where(
                AiModel.vendor == vendor_key, AiModel.model_name == name
            ).order_by(*order).limit(1)
        ).first()
        if record is not None:
            return record
        # 厂商和模型名对不上（例如目录换代后模型名改了），退一步只按模型名找
    if name:
        record = db.scalars(
            base.where(AiModel.model_name == name).order_by(*order).limit(1)
        ).first()
        if record is not None:
            return record
    if vendor_key:
        record = db.scalars(
            base.where(AiModel.vendor == vendor_key).order_by(
                *order, AiModel.is_default.desc()
            ).limit(1)
        ).first()
        if record is not None:
            return record
    return get_default_model(db, model_type, tenant_id=tenant_id)

