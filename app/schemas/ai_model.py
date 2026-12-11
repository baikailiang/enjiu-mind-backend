"""
AI 模型登记相关的 Pydantic Schema。

密钥只进不出：请求体里可以带 `api_key`，响应里一律只给脱敏后的 `api_key_masked`，
避免密钥经接口回流到浏览器、日志或前端状态里。
"""
from datetime import datetime
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator

ModelType = Literal["embedding", "llm", "vlm", "rerank"]
DeployType = Literal["local", "cloud"]



def mask_api_key(api_key: str) -> str:
    """脱敏密钥：只保留末尾 4 位，看得出「配过没配过、是不是这一把」就够了。"""
    key = (api_key or "").strip()
    if not key:
        return ""
    if len(key) <= 4:
        return "*" * len(key)
    return f"{'*' * 8}{key[-4:]}"


class AiModelBase(BaseModel):
    # 字段名以 model_ 开头（model_type / model_name），与 pydantic 的保护命名空间
    # 撞车会刷一堆 UserWarning；这里显式放开，字段名沿用业务叫法不改
    model_config = ConfigDict(protected_namespaces=())

    name: str = Field(min_length=1, max_length=64, description="显示名称")
    model_type: ModelType = Field(description="用途：embedding/llm/vlm/rerank")
    deploy_type: DeployType = Field(description="部署方式：local/cloud")
    vendor: str = Field(default="", max_length=32, description="云厂商标识，本地部署留空")
    model_name: str = Field(min_length=1, max_length=128, description="调用时传的模型名")
    api_base: str = Field(min_length=1, max_length=255, description="接口地址")
    # 注意没有 dimension：向量维度是模型的物理属性，由服务端按厂商 + 模型名查
    # 目录算出来（见 ai_model_service._resolve_dimension），不接受请求传入。
    # 响应体里会带上它，那是给界面展示用的只读值
    enabled: bool = Field(default=True, description="是否启用")
    is_default: bool = Field(default=False, description="是否设为该用途下激活的模型")
    remark: str = Field(default="", max_length=255, description="备注")

    @field_validator("name", "model_name", "api_base", "vendor", "remark")
    @classmethod
    def _strip(cls, value: str) -> str:
        return value.strip()

    @field_validator("api_base")
    @classmethod
    def _drop_trailing_slash(cls, value: str) -> str:
        # 末尾斜杠不影响调用（拼路径的地方都会 rstrip），但会让「同一个地址」在
        # 重复登记的判定里变成两个不同的值，所以进库前先规整掉
        return value.rstrip("/") or value


class AiModelCreate(AiModelBase):
    """新建。云厂商模型必须带密钥，本地部署的可以留空。

    **归属由服务端按请求者决定**，不接受从请求体指定（一律落当前组织）。
    """

    api_key: str = Field(default="", max_length=512, description="接口密钥")
    #: 向量维度：只对「本地部署的向量模型」生效——学校自建的模型维度无法从厂商
    #: 目录查，必须由登记人给出；云厂商模型以目录为准，这里的值会被忽略。
    #: 留空则运行时回落 EMBEDDING_DIM。
    dimension: Optional[int] = Field(
        default=None, ge=1, le=32768, description="向量维度（仅本地向量模型有效）"
    )


class AiModelUpdate(BaseModel):
    """更新。只传要改的字段；`api_key` 不传表示不改动原有密钥。

    `dimension` 只对「本地部署的向量模型」生效（学校自建模型需要明确维度）；
    云厂商模型换名时由服务端按目录重算，目录里查不到则保留原值。

    也没有 `tenant_id`：归属在创建时定了就不再改 —— 改归属
    等于把一条带密钥的记录搬进别的组织（或反向），语义上是「这条模型换主人了」，
    应该走删除重建，不该是一次普通的字段编辑。
    """

    model_config = ConfigDict(protected_namespaces=())

    name: Optional[str] = Field(default=None, min_length=1, max_length=64)
    model_name: Optional[str] = Field(default=None, min_length=1, max_length=128)
    api_base: Optional[str] = Field(default=None, min_length=1, max_length=255)
    api_key: Optional[str] = Field(default=None, max_length=512)
    enabled: Optional[bool] = None
    is_default: Optional[bool] = None
    remark: Optional[str] = Field(default=None, max_length=255)
    dimension: Optional[int] = Field(default=None, ge=1, le=32768)


    @field_validator("name", "model_name", "api_base", "remark")
    @classmethod
    def _strip(cls, value: Optional[str]) -> Optional[str]:
        return value.strip() if value is not None else None

    @field_validator("api_base")
    @classmethod
    def _drop_trailing_slash(cls, value: Optional[str]) -> Optional[str]:
        # 与 AiModelBase 同一个理由：末尾斜杠会让重复判定漏掉
        return (value.rstrip("/") or value) if value is not None else None


class AiModel(BaseModel):
    """模型响应体。注意没有 `api_key`，只有脱敏后的 `api_key_masked`。"""

    id: int
    name: str
    model_type: ModelType
    deploy_type: DeployType
    vendor: str
    model_name: str
    api_base: str
    api_key_masked: str
    has_api_key: bool
    dimension: Optional[int]
    is_default: bool
    enabled: bool
    remark: str
    created_at: datetime
    updated_at: datetime
    # ── 归属 ────────────────────────────────────────────────────────────────
    #: 所属租户；0 = 平台级（全平台共享）。界面据此决定要不要显示「平台」徽标
    tenant_id: int = 0
    #: "platform"（平台级，只有超管可维护）/ "tenant"（本组织私有）
    scope: Literal["platform", "tenant"] = "tenant"
    owner_id: Optional[int] = None
    #: 当前请求者能不能改 / 删这一条 —— **归属与权限码都算过**的结果。
    #: 前端据此渲染按钮，不必自己把「平台级只有超管能改」这条规则再实现一遍。
    can_manage: bool = False
    # ── 模型模块（企业模型 / 校内授权 / 接入测试）────────────────────────────
    #: 来源：enterprise=企业模型（平台同步）；local=本地模型（本组织自有）
    source: Literal["enterprise", "local"] = "local"
    #: 本组织视角的授权状态：本组织模型为 own；平台模型为
    #: authorized / revoked / none / expired
    authorization_status: Literal[
        "own", "authorized", "revoked", "none", "expired"
    ] = "own"
    authorization_expires_at: Optional[datetime] = None
    authorization_remark: str = ""
    #: 对本组织**实际可用**：启用 + 归属可用（平台模型还要求有效授权）
    effective_enabled: bool = True
    #: 能否启停 / 调整校内角色授权（不含平台模型对学校的授权）
    can_govern: bool = False
    #: 能否发起接入测试
    can_test: bool = False
    #: 最近一次接入测试是否成功；None = 还没测过（只对本地模型有意义）
    last_test_success: Optional[bool] = None
    #: 学校侧启用（企业模型）：与平台全局启停、企业授权互相独立；本地模型为 None
    school_enabled: Optional[bool] = None
    # 思考深度能力（只有 llm 类有）。给前端把「调不了」的档位置灰用，
    # 结构见 thinking_params.describe：{adjustable, levels, note}
    thinking: Optional[dict] = None

    model_config = ConfigDict(from_attributes=True, protected_namespaces=())

    @classmethod
    def from_orm_model(
        cls,
        record,
        ctx=None,
        *,
        source: Optional[str] = None,
        authorization_status: Optional[str] = None,
        authorization_expires_at: Optional[datetime] = None,
        authorization_remark: str = "",
        effective_enabled: Optional[bool] = None,
        can_govern: bool = False,
        can_test: bool = False,
        last_test_success: Optional[bool] = None,
        school_enabled: Optional[bool] = None,
    ) -> "AiModel":
        """从 ORM 记录转响应体，顺手把密钥脱敏、把归属摊平成 scope。

        模型模块的新字段（来源 / 授权 / 实际可用 / 各种 can_*）由调用方按
        当前用户与租户算好后传进来 —— 这里不查库，避免列表 N+1。

        `ctx` 是 PermissionContext：给了就按它算 `can_manage`；不给时**一律 False**
        （安全的默认值，宁可让界面少给几个按钮，也不能因为漏传上下文就把编辑
        按钮亮给无权限的人）。
        """
        from app.models.ai_model import MODEL_TYPE_LLM, PLATFORM_TENANT_ID
        from app.services import thinking_params

        thinking = None
        if record.model_type == MODEL_TYPE_LLM:
            thinking = thinking_params.describe(
                vendor=record.vendor, model=record.model_name
            )
        is_platform = int(record.tenant_id or 0) == PLATFORM_TENANT_ID
        can_manage = bool(ctx.can_manage_model_row(record)) if ctx is not None else False
        if source is None:
            source = "enterprise" if is_platform else "local"
        if authorization_status is None:
            authorization_status = "none" if is_platform else "own"
        if effective_enabled is None:
            effective_enabled = bool(record.enabled) and (
                is_platform or ctx is None or int(record.tenant_id) == int(ctx.tenant_id)
            )
        return cls(
            id=record.id,
            name=record.name,
            model_type=record.model_type,
            deploy_type=record.deploy_type,
            vendor=record.vendor,
            model_name=record.model_name,
            api_base=record.api_base,
            api_key_masked=mask_api_key(record.api_key),
            has_api_key=bool((record.api_key or "").strip()),
            dimension=record.dimension,
            is_default=record.is_default,
            enabled=record.enabled,
            remark=record.remark,
            created_at=record.created_at,
            updated_at=record.updated_at,
            tenant_id=int(record.tenant_id or 0),
            scope="platform" if is_platform else "tenant",
            owner_id=getattr(record, "owner_id", None),
            can_manage=can_manage,
            source=source,
            authorization_status=authorization_status,
            authorization_expires_at=authorization_expires_at,
            authorization_remark=authorization_remark,
            effective_enabled=effective_enabled,
            can_govern=can_govern,
            can_test=can_test,
            last_test_success=last_test_success,
            school_enabled=school_enabled,
            thinking=thinking,
        )


class SchoolStatusUpdate(BaseModel):
    """学校侧启停本组织模型。"""

    enabled: bool


class ModelTestResultOut(BaseModel):
    """一条接入测试记录。"""

    id: int
    model_id: int
    success: bool
    http_status: Optional[int] = None
    latency_ms: int = 0
    error: str = ""
    tested_by: int = 0
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class AiModelDetail(AiModel):
    """详情：在列表字段之上补充授权统计与校内角色授权。

    - 平台模型：`authorized_tenant_count` 是当前有效授权的学校数；
    """

    authorized_tenant_count: Optional[int] = None



class AiModelListResponse(BaseModel):
    """按用途分组返回，前端三个 Tab 各取一组。"""

    items: list[AiModel]
    total: int
