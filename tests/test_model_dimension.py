"""向量维度与模型名的口径：维度由服务端查目录定，向量模型不支持手填。

向量模型（embedding）的模型名必须来自厂商目录（本地部署则来自本地清单）的
候选——目录外的名字新建直接被拦（见 validate_payload）。维度是模型的物理
属性，服务端按厂商 + 模型名查目录就有（见 _resolve_dimension），请求里不带
也不认 dimension 字段。存量的目录外模型（手动填写还在的年代登记的）没换名
时可以照常编辑，维度保留原值——集合 schema 按原维度建，静默改掉会让记录
与向量库集合对不上。
"""
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.models.ai_model import (
    DEPLOY_TYPE_LOCAL,
    MODEL_TYPE_EMBEDDING,
    MODEL_TYPE_LLM,
    AiModel,
)
from app.schemas.ai_model import AiModelCreate, AiModelUpdate
from app.services import ai_model_service, model_catalog

# 本文件测的是「维度从哪来」这一条口径，归属不是重点，统一挂 1 号租户。
# `create` 的 tenant_id 是必填的：模型是组织私有资源，不给归属就不该落库。
# 跨租户可见性与改删的隔离另有专门用例（tests/test_model_tenant_scope.py）。
TENANT_ID = 1


@pytest.fixture()
def db():
    """只建 ai_models 这一张表的内存库：本文件测的就是这一处的规则。"""
    engine = create_engine("sqlite://")
    AiModel.__table__.create(engine)
    try:
        with Session(engine) as session:
            yield session
    finally:
        engine.dispose()


def embedding_payload(**overrides) -> AiModelCreate:
    data = {
        "name": "通义文本向量",
        "model_type": MODEL_TYPE_EMBEDDING,
        "deploy_type": "cloud",
        "vendor": "qwen",
        "model_name": "text-embedding-v3",
        "api_base": "https://example.com/v1",
        "api_key": "sk-test",
    }
    data.update(overrides)
    return AiModelCreate(**data)


def test_validate_payload_accepts_manual_model_name():
    """手填的向量模型名（目录里查不到）不再被拦。"""
    ai_model_service.validate_payload(
        embedding_payload(model_name="我自己起的名字")
    )
    # 目录里的候选照常放行
    ai_model_service.validate_payload(embedding_payload())


def test_create_takes_dimension_from_catalog(db: Session):
    """目录里有这个模型：维度取目录里的值。"""
    choice = model_catalog.VENDOR_MODELS["qwen"][MODEL_TYPE_EMBEDDING][0]
    record = ai_model_service.create(
        db, embedding_payload(model_name=choice.value, name="目录里的向量模型"),
        tenant_id=TENANT_ID,
    )
    assert record.dimension == choice.dimension
    assert record.dimension > 0


def test_local_model_dimension_from_request(db: Session):
    """本地向量模型的维度由登记人填写；不查厂商目录。"""
    record = ai_model_service.create(
        db,
        embedding_payload(
            name="本地向量模型", deploy_type=DEPLOY_TYPE_LOCAL, vendor="",
            model_name="my-local-embedding", api_base="http://127.0.0.1:9997/v1",
            api_key="", dimension=768,
        ),
        tenant_id=TENANT_ID,
    )
    assert record.dimension == 768


def test_local_model_dimension_can_be_updated(db: Session):
    record = ai_model_service.create(
        db,
        embedding_payload(
            name="本地向量模型", deploy_type=DEPLOY_TYPE_LOCAL, vendor="",
            model_name="my-local-embedding", api_base="http://127.0.0.1:9997/v1",
            api_key="", dimension=768,
        ),
        tenant_id=TENANT_ID,
    )
    updated = ai_model_service.update_model(db, record, AiModelUpdate(dimension=512))
    assert updated.dimension == 512


def test_dimension_out_of_range_rejected():
    with pytest.raises(ValueError):
        embedding_payload(dimension=0)
    with pytest.raises(ValueError):
        embedding_payload(dimension=40000)


def test_local_model_can_be_any_type(db: Session):
    record = ai_model_service.create(
        db,
        AiModelCreate(
            name="本地大模型", model_type=MODEL_TYPE_LLM, deploy_type=DEPLOY_TYPE_LOCAL,
            vendor="", model_name="my-local-llm", api_base="http://127.0.0.1:8000/v1",
        ),
        tenant_id=TENANT_ID,
    )
    assert record.model_type == MODEL_TYPE_LLM
    assert record.dimension is None


def test_client_dimension_ignored_for_catalog_models(db: Session):
    """请求模型里没有 dimension 这个字段：老客户端仍在传也会被静默丢掉。"""
    raw = {
        "name": "老客户端",
        "model_type": MODEL_TYPE_EMBEDDING,
        "deploy_type": "cloud",
        "vendor": "qwen",
        "model_name": "text-embedding-v3",
        "api_base": "https://example.com/v1",
        "api_key": "sk-test",
        "dimension": 999,
    }
    record = ai_model_service.create(db, AiModelCreate(**raw), tenant_id=TENANT_ID)
    # text-embedding-v3 在目录里是 1024 维，不是请求里的 999
    assert record.dimension == 1024


def _legacy_manual_record(db: Session, name: str = "存量手填模型") -> AiModel:
    """直接落一条目录外模型名的存量记录（手动填写还在的年代登记的）。

    显式给 tenant_id：列上的 DEFAULT 0 是**平台级**哨兵值（全平台共享），
    存量语义是「登记它的那个组织的模型」，所以这里必须写成真实租户。
    """
    record = AiModel(
        name=name,
        model_type=MODEL_TYPE_EMBEDDING,
        deploy_type="cloud",
        vendor="qwen",
        model_name="vendor-specific-endpoint-id",
        api_base="https://example.com/v1",
        api_key="sk-test",
        dimension=1536,
        is_default=False,
        enabled=True,
        remark="",
        tenant_id=TENANT_ID,
    )
    db.add(record)
    db.commit()
    return record


def test_update_rederives_dimension_from_new_model_name(db: Session):
    """目录里的模型换成另一个目录模型 → 维度跟着换成新模型的目录值。"""
    record = ai_model_service.create(
        db, embedding_payload(model_name="text-embedding-v3"),
        tenant_id=TENANT_ID,
    )
    assert record.dimension == 1024

    updated = ai_model_service.update_model(
        db,
        record,
        AiModelUpdate(model_name="text-embedding-v2"),
    )
    assert updated.dimension == 1536


def test_update_allows_manual_model_name(db: Session):
    """换模型名时允许目录外的名字；维度查不到时保留原值。"""
    record = ai_model_service.create(db, embedding_payload(), tenant_id=TENANT_ID)
    updated = ai_model_service.update_model(
        db, record, AiModelUpdate(model_name="another-endpoint-id")
    )
    assert updated.model_name == "another-endpoint-id"
    assert updated.dimension == 1024


def test_update_keeps_legacy_dimension_and_allows_other_edits(db: Session):
    """存量的目录外模型名、没换名：其余字段照常可改，维度保留原值。

    集合 schema 是按原维度建的，静默改掉会让记录与向量库集合对不上。
    """
    record = _legacy_manual_record(db)
    updated = ai_model_service.update_model(
        db, record, AiModelUpdate(name="只改显示名", remark="备注也可改")
    )
    assert updated.dimension == 1536
    assert updated.name == "只改显示名"
    assert updated.remark == "备注也可改"


def test_update_ignores_dimension_field_for_catalog_models(db: Session):
    """目录里查得到的模型：更新里塞 dimension 也不作数，仍以目录为准。"""
    record = ai_model_service.create(
        db, embedding_payload(name="更新用"), tenant_id=TENANT_ID
    )
    before = record.dimension
    updated = ai_model_service.update_model(
        db,
        record,
        AiModelUpdate(**{"name": "更新后的名字", "dimension": 999}),
    )
    assert updated.dimension == before
    assert updated.name == "更新后的名字"


def test_non_embedding_model_has_no_dimension(db: Session):
    """另两类用途没有维度这个概念，登记后留空。"""
    record = ai_model_service.create(
        db,
        AiModelCreate(
            name="通义大模型",
            model_type=MODEL_TYPE_LLM,
            deploy_type="cloud",
            vendor="qwen",
            model_name="qwen3.8-max",
            api_base="https://example.com/v1",
            api_key="sk-test",
        ),
        tenant_id=TENANT_ID,
    )
    assert record.dimension is None


@pytest.mark.parametrize(
    "vendor, model_name, expected",
    [
        ("qwen", "text-embedding-v2", 1536),
        ("qwen", "text-embedding-v1", 1536),
        ("qwen", "text-embedding-async-v2", 1536),
        ("qwen", "text-embedding-v4", 1024),
        ("zhipu", "embedding-3", 2048),
        ("zhipu", "embedding-2", 1024),
        ("doubao", "doubao-embedding-vision", 2048),
        ("baidu", "embedding-v1", 384),
    ],
)
def test_catalog_covers_every_embedding_model_the_ui_offers(
    vendor: str, model_name: str, expected: int
):
    """界面上能选到的向量模型，服务端必须都查得到维度。

    这条是这套改动的底线：查不到说明目录与维度表对不上，建集合与索引迟早炸，
    而且炸在离「选模型」很远的一步。
    """
    assert (
        model_catalog.dimension_for(MODEL_TYPE_EMBEDDING, "cloud", vendor, model_name)
        == expected
    )


def test_catalog_offers_only_text_embedding_models():
    """目录里的向量模型一律按文本向量对待（知识库链路只用文本向量）。

    阿里百炼的多模态向量模型（qwen3-vl-embedding / qwen2.5-vl-embedding）已从
    目录下掉；火山的 doubao-embedding-vision 保留——它虽然本身是多模态模型，
    项目里也只走文本向量链路。模态字段已随多模态向量能力一并移除（后端的
    阿里云多模态向量调用同样删掉了），下发给前端的候选里不再有它。
    """
    qwen_choices = model_catalog.VENDOR_MODELS["qwen"][MODEL_TYPE_EMBEDDING]
    values = [c.value for c in qwen_choices]
    assert "qwen3-vl-embedding" not in values
    assert "qwen2.5-vl-embedding" not in values

    # 目录下发的向量候选里不再有 modality（含本地清单那一支）
    embedding_type = next(
        t
        for t in model_catalog.catalog()["model_types"]
        if t["value"] == MODEL_TYPE_EMBEDDING
    )
    for vendor in embedding_type["vendors"]:
        for choice in vendor["models"]:
            assert "modality" not in choice
    for choice in embedding_type["local_models"]:
        assert "modality" not in choice


def test_create_derives_the_documented_dimension(db: Session):
    """挑目录里的模型建记录：写进库的就是该模型文档上的那一档。"""
    record = ai_model_service.create(
        db,
        embedding_payload(
            name="智谱向量",
            vendor="zhipu",
            model_name="embedding-3",
            api_base="https://open.bigmodel.cn/api/paas/v4",
        ),
        tenant_id=TENANT_ID,
    )
    assert record.dimension == 2048


def test_qwen_llm_vlm_carry_bailian_workspace_var():
    """深度思考 / 视觉理解选阿里百炼时，同样带「百炼业务空间 ID」占位符
    （与向量模型同款体验）。"""
    from app.services.model_catalog import vendors_for

    for model_type in ("llm", "vlm"):
        qwen = next(v for v in vendors_for(model_type) if v["value"] == "qwen")
        assert "{WorkspaceId}" in qwen["api_base"]
        var = qwen["api_base_vars"][0]
        assert var["name"] == "WorkspaceId"
        assert "百炼业务空间" in var["label"]
