"""
AI 模型登记相关的 Pydantic Schema。

密钥只进不出：请求体里可以带 `api_key`，响应里一律只给脱敏后的 `api_key_masked`，
避免密钥经接口回流到浏览器、日志或前端状态里。
"""
from datetime import datetime
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator

ModelType = Literal["embedding", "llm", "vlm"]
DeployType = Literal["local", "cloud"]
Visibility = Literal["PUBLIC_TENANT", "SCOPE", "PRIVATE"]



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
    model_type: ModelType = Field(description="用途：embedding/llm/vlm")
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
    # 租户内的可见性三档，取值与知识库一致。留空按 PUBLIC_TENANT（本组织公开）处理
    visibility: Optional[Visibility] = Field(
        default=None, description="可见性：PUBLIC_TENANT/SCOPE/PRIVATE；留空=本组织公开"
    )
    scope_id: Optional[int] = Field(
        default=None, description="范围组织 ID，仅 visibility=SCOPE 时有意义"
    )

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

    **归属由服务端按请求者决定**，不接受从请求体指定 —— 组织管理员一律落本组织，
    只有平台超管能通过 `share_platform=true` 建平台级（全平台共享）的模型。
    把归属做成请求参数就等于让任何一个有 `model.create` 的账号都能往别的组织
    塞一条带自己密钥的模型。
    """

    api_key: str = Field(default="", max_length=512, description="接口密钥")
    share_platform: bool = Field(
        default=False,
        description="仅平台超管有效：true=建成平台级（全平台所有组织共享），false=本组织私有（默认）",
    )


class AiModelUpdate(BaseModel):
    """更新。只传要改的字段；`api_key` 不传表示不改动原有密钥。

    同样没有 `dimension`：换了模型名，服务端会按目录重算维度；目录里查不到
    （存量的目录外模型名、未换名）则保留原值。

    也没有 `tenant_id` / `share_platform`：归属在创建时定了就不再改 —— 改归属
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
    visibility: Optional[Visibility] = None
    scope_id: Optional[int] = None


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
    visibility: Optional[str] = None
    scope_id: Optional[int] = None
    #: 当前请求者能不能改 / 删这一条 —— **归属与权限码都算过**的结果。
    #: 前端据此渲染按钮，不必自己把「平台级只有超管能改」这条规则再实现一遍。
    can_manage: bool = False
    # 思考深度能力（只有 llm 类有）。给前端把「调不了」的档位置灰用，
    # 结构见 thinking_params.describe：{adjustable, levels, note}
    thinking: Optional[dict] = None

    model_config = ConfigDict(from_attributes=True, protected_namespaces=())

    @classmethod
    def from_orm_model(cls, record, ctx=None) -> "AiModel":
        """从 ORM 记录转响应体，顺手把密钥脱敏、把归属摊平成 scope。

        顺带带上「思考深度能力」——前端据此把该模型调不了的档位置灰。
        只有 llm 类需要（向量/视觉模型没有思考深度这个概念）。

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
            visibility=getattr(record, "visibility", None),
            scope_id=getattr(record, "scope_id", None),
            can_manage=can_manage,
            thinking=thinking,
        )



class AiModelListResponse(BaseModel):
    """按用途分组返回，前端三个 Tab 各取一组。"""

    items: list[AiModel]
    total: int
