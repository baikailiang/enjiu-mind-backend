"""
AI 模型登记的服务层：增删改查 + 默认模型的唯一性维护。

规则集中在这里，接口层只做参数校验与响应组装：

- 大语言模型与视觉模型只允许云厂商（`deploy_type=cloud`），向量模型两种都行；
- 云厂商模型必须选厂商，本地部署不允许带厂商；
- 同一个模型只能登记一次（见 `duplicate_of`，显示名称不参与判定）；
- 每个用途里只能有一个激活的模型（见 `_clear_other_defaults`）；
- 密钥更新时不传等于不改（前端编辑时拿不到明文，只能拿到脱敏值）；
- 向量模型不支持手动填写模型名：必须来自厂商目录（本地部署则来自本地清单）
  的候选，目录外的名字新建会被拦（见 `validate_payload`）；维度由服务端按
  厂商 + 模型名查目录定（见 `_resolve_dimension`），不接受请求传入。
"""
import logging
from typing import Optional

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.models.ai_model import (
    DEPLOY_TYPE_CLOUD,
    DEPLOY_TYPE_LOCAL,
    MODEL_TYPE_EMBEDDING,
    AiModel,
)
from app.models.knowledge import KnowledgeBase
from app.schemas.ai_model import AiModelCreate, AiModelUpdate
from app.services import model_catalog

log = logging.getLogger(__name__)

# 只有向量模型可以本地部署，另外两类必须走云厂商
LOCAL_CAPABLE_TYPES = (MODEL_TYPE_EMBEDDING,)


class ModelValidationError(ValueError):
    """配置不合法，由接口层转成 400。"""


def validate_payload(payload: AiModelCreate) -> None:
    """建之前先把「用途 × 部署方式 × 厂商」这三者的组合校验一遍。"""
    if (
        payload.deploy_type == DEPLOY_TYPE_LOCAL
        and payload.model_type not in LOCAL_CAPABLE_TYPES
    ):
        raise ModelValidationError("大语言模型与视觉模型只支持云厂商接入")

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
    # 的模型也没法保证能调通。另两类（llm / vlm）不在此限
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
    另两类用途没有维度，一律返回 None。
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


def list_models(db: Session, *, model_type: Optional[str] = None) -> tuple[list[AiModel], int]:
    """列出模型，可按用途筛。默认模型排在最前，其余按创建时间倒序。"""
    stmt = select(AiModel)
    if model_type:
        stmt = stmt.where(AiModel.model_type == model_type)
    total: int = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    items = db.scalars(
        stmt.order_by(AiModel.is_default.desc(), AiModel.id.desc())
    ).all()
    return list(items), total


def get_by_id(db: Session, model_id: int) -> Optional[AiModel]:
    return db.get(AiModel, model_id)


def name_taken(
    db: Session, *, model_type: str, name: str, exclude_id: Optional[int] = None
) -> bool:
    """同一用途下显示名是否已被占用。"""
    stmt = select(AiModel.id).where(
        AiModel.model_type == model_type, AiModel.name == name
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
    exclude_id: Optional[int] = None,
) -> Optional[AiModel]:
    """同一个模型是否已经登记过，撞上了就把那条记录返回。

    判定口径与表上的 uq_ai_models_identity 一致：用途 + 部署方式 + 厂商 +
    模型名 + 接口地址。**显示名称不算**——改个显示名称再存一遍，调的还是同一个
    模型，那是重复登记。密钥也不算：同一个接口换把密钥仍然是同一个模型。
    """
    stmt = select(AiModel).where(
        AiModel.model_type == model_type,
        AiModel.deploy_type == deploy_type,
        AiModel.vendor == vendor,
        AiModel.model_name == model_name,
        AiModel.api_base == api_base,
    )
    if exclude_id is not None:
        stmt = stmt.where(AiModel.id != exclude_id)
    return db.scalars(stmt.limit(1)).first()


def _clear_other_defaults(
    db: Session,
    *,
    model_type: str,
    keep_id: Optional[int],
) -> None:
    """把同一用途里其他记录的 is_default 清掉。

    同一个用途下只能有一条激活的模型，设为默认就是把同用途的其他记录让位。
    """
    stmt = (
        update(AiModel)
        .where(AiModel.model_type == model_type, AiModel.is_default.is_(True))
        .values(is_default=False)
        .execution_options(synchronize_session=False)
    )
    if keep_id is not None:
        stmt = stmt.where(AiModel.id != keep_id)
    db.execute(stmt)


def create(db: Session, payload: AiModelCreate) -> AiModel:
    """新建一条模型配置。这一用途下还没有激活的模型时，第一条自动激活。"""
    validate_payload(payload)

    # 「这一用途下还没有模型，第一条自动激活」
    group = select(AiModel.id).where(AiModel.model_type == payload.model_type)
    has_any = db.scalar(select(func.count()).select_from(group.subquery()))
    is_default = payload.is_default or not has_any

    record = AiModel(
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
            keep_id=record.id,
        )
    db.commit()
    db.refresh(record)
    log.info(
        "已登记模型：id=%s 用途=%s 部署=%s 厂商=%s 模型=%s",
        record.id,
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
        keep_id=record.id,
    )
    record.is_default = True
    db.commit()
    db.refresh(record)
    return record


def delete(db: Session, record: AiModel) -> None:
    """删除。删掉激活的那条后，把同一用途里剩余启用的第一条顶上来。

    同一用途里没有别的了就空着，由用户自己再配一个。
    """
    was_default = record.is_default
    model_type = record.model_type
    db.delete(record)
    db.flush()

    if was_default:
        stmt = select(AiModel).where(
            AiModel.model_type == model_type, AiModel.enabled.is_(True)
        )
        fallback = db.scalars(stmt.order_by(AiModel.id.desc()).limit(1)).first()
        if fallback is not None:
            fallback.is_default = True
    db.commit()


def get_valid_embedding_model(db: Session, model_id: int) -> AiModel:
    """校验一个 id 指向「启用中的向量模型」，否则抛 ModelValidationError。

    知识库的向量入库走的是文本向量链路（OCR/转写出的文字切块后向量化），
    所以这里只认向量模型这一类。
    """
    record = db.get(AiModel, model_id)
    if record is None or record.model_type != MODEL_TYPE_EMBEDDING:
        raise ModelValidationError("向量模型不存在或不是向量模型")
    if not record.enabled:
        raise ModelValidationError("该向量模型已停用，请先在模型中心启用")
    return record


def get_default_embedding_model(db: Session) -> Optional[AiModel]:
    """模型中心里标记为默认、且处于启用状态的向量模型。"""
    return db.scalar(
        select(AiModel).where(
            AiModel.model_type == MODEL_TYPE_EMBEDDING,
            AiModel.is_default.is_(True),
            AiModel.enabled.is_(True),
        )
    )


def resolve_kb_embedding_model(db: Session, kb_id: int) -> Optional[AiModel]:
    """解析一个知识库实际使用的向量模型。

    顺序：知识库显式配置的优先（若该模型已被删除/停用则视为未配置，直接回落）；
    没配置就落到模型中心里默认的向量模型；两者都没有返回 None，由调用方
    按 settings 里的 EMBEDDING_* 环境配置兜底。
    """
    kb = db.get(KnowledgeBase, kb_id)
    if kb is not None and kb.embedding_model_id:
        record = db.get(AiModel, kb.embedding_model_id)
        if (
            record is not None
            and record.enabled
            and record.model_type == MODEL_TYPE_EMBEDDING
        ):
            return record
    return get_default_embedding_model(db)


def get_default_model(db: Session, model_type: str) -> Optional[AiModel]:
    """模型中心里某个用途下「标记为默认且启用」的那条记录。"""
    return db.scalar(
        select(AiModel).where(
            AiModel.model_type == model_type,
            AiModel.is_default.is_(True),
            AiModel.enabled.is_(True),
        )
    )


def resolve_registered_model(
    db: Session,
    model_type: str,
    *,
    vendor: object = None,
    model_name: object = None,
) -> Optional[AiModel]:
    """按「厂商 + 模型名」找回模型中心里对应的那条记录，供调用链路取接口地址与密钥。

    存在的意义：**用户是在模型中心把 API Key / 接口地址填进去的，调用时就该用
    这条路填的值**，而不是让用户去改 .env（终端用户不可能去配环境变量）。

    匹配顺序（都只认启用的记录）：

    1. 厂商 + 模型名都给 → 精确匹配这两项（导入向导选完模型就是这种，客户端会把
       记录的 vendor/model_name 一起带上）；
    2. 只给了模型名 → 按模型名匹配；
    3. 只给了厂商 → 该厂商下优先默认、其次任意一条启用记录；
    4. 都没给 → 该用途下的默认记录。

    查不到返回 None，调用方自行决定回落到环境变量还是报错。
    """
    vendor_key = str(vendor or "").strip()
    name = str(model_name or "").strip()
    base = select(AiModel).where(
        AiModel.model_type == model_type, AiModel.enabled.is_(True)
    )
    if vendor_key and name:
        record = db.scalar(base.where(AiModel.vendor == vendor_key, AiModel.model_name == name))
        if record is not None:
            return record
        # 厂商和模型名对不上（例如目录换代后模型名改了），退一步只按模型名找
    if name:
        record = db.scalar(base.where(AiModel.model_name == name))
        if record is not None:
            return record
    if vendor_key:
        record = db.scalar(
            base.where(AiModel.vendor == vendor_key).order_by(AiModel.is_default.desc(), AiModel.id.asc())
        )
        if record is not None:
            return record
    return get_default_model(db, model_type)
