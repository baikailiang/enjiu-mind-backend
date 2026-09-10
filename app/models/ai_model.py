"""
AI 模型登记表的 ORM 模型。

这里登记的模型服务于整个平台，不只是知识库检索：

- `embedding` 向量模型：把文本、图片等内容转成向量（入库与检索必须用同一个）。
  既可以是本地部署的（Xinference / TEI / vLLM 之类，走 OpenAI 兼容接口），
  也可以直接用云厂商的向量接口；多模态向量模型同样归在这一类。
- `llm` 大语言模型：理解与生成文字——问答作答、摘要、信息抽取，只接云厂商。
- `vlm` 视觉模型：看懂画面——视频抽帧、文档配图与图表理解，只接云厂商。

这张表只负责「登记用户配了哪些模型」，真正调用时的行为仍由 app/services 下
各自的客户端决定（`embedding_client` / `vlm_client` / Haystack 的 generator）。
"""
from datetime import datetime
from typing import Optional

from sqlalchemy import Boolean, DateTime, Integer, String, Text, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base_class import Base

# 模型用途
MODEL_TYPE_EMBEDDING = "embedding"
MODEL_TYPE_LLM = "llm"
MODEL_TYPE_VLM = "vlm"
MODEL_TYPES = (MODEL_TYPE_EMBEDDING, MODEL_TYPE_LLM, MODEL_TYPE_VLM)

# 部署方式：本地部署 / 云厂商。大语言模型与视觉模型只允许 cloud
DEPLOY_TYPE_LOCAL = "local"
DEPLOY_TYPE_CLOUD = "cloud"
DEPLOY_TYPES = (DEPLOY_TYPE_LOCAL, DEPLOY_TYPE_CLOUD)


class AiModel(Base):
    """一条模型配置。同一用途下可以登记多个，用 is_default 标出当前生效的那个。"""

    __tablename__ = "ai_models"
    __table_args__ = (
        # 同一用途下模型显示名不重复，避免列表里两条一模一样看不出区别
        UniqueConstraint("model_type", "name", name="uq_ai_models_type_name"),
        # 同一个模型只能登记一次。显示名称不参与判定——改个显示名称存两遍，
        # 调的仍然是同一个部署、同一个接口、同一个模型，那是重复登记不是新模型。
        # 地址算在内是因为两台机器上各跑一个 bge-m3 确实是两回事。
        UniqueConstraint(
            "model_type",
            "deploy_type",
            "vendor",
            "model_name",
            "api_base",
            name="uq_ai_models_identity",
        ),
    )

    id: Mapped[int] = mapped_column(
        Integer, primary_key=True, autoincrement=True, comment="主键"
    )
    name: Mapped[str] = mapped_column(
        String(64), nullable=False, comment="显示名称，用户自己起的"
    )
    model_type: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        index=True,
        comment="用途：embedding/llm/vlm",
    )
    deploy_type: Mapped[str] = mapped_column(
        String(16), nullable=False, comment="部署方式：local/cloud"
    )
    vendor: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default="",
        comment="云厂商标识（本地部署为空）",
    )
    model_name: Mapped[str] = mapped_column(
        String(128), nullable=False, comment="调用时传给接口的模型名"
    )
    api_base: Mapped[str] = mapped_column(
        String(255), nullable=False, comment="接口地址（选完厂商自动带出，可改）"
    )
    api_key: Mapped[str] = mapped_column(
        Text, nullable=False, default="", comment="接口密钥；响应里一律脱敏后再返回"
    )
    dimension: Mapped[Optional[int]] = mapped_column(
        Integer, nullable=True, comment="向量维度，仅向量模型有意义"
    )
    modality: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default="",
        comment="向量模型吃什么内容：text/multimodal；另两类为空",
    )
    is_default: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, comment="是否为该用途下的默认模型"
    )
    enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, comment="是否启用"
    )
    remark: Mapped[str] = mapped_column(
        String(255), nullable=False, default="", comment="备注"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False, comment="创建时间"
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime,
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
        comment="更新时间",
    )

    def __repr__(self) -> str:
        return (
            f"<AiModel id={self.id} type={self.model_type!r} "
            f"name={self.name!r} vendor={self.vendor!r}>"
        )
