"""
AI 模型登记表的 ORM 模型。

这里登记的模型服务于**登记它的那个组织**（`tenant_id`），不是整个平台：

- `embedding` 向量模型：把文本转成向量（入库与检索必须用同一个）。既可以是
  本地部署的（Xinference / TEI / vLLM 之类，走 OpenAI 兼容接口），也可以直接
  用云厂商的向量接口。
- `llm` 大语言模型：理解与生成文字——问答作答、摘要、信息抽取，只接云厂商。
- `vlm` 视觉模型：看懂画面——视频抽帧、文档配图与图表理解，只接云厂商。
- `rerank` 重排序模型：对检索召回结果做二次排序，目前只接阿里云百炼。

**为什么要有归属**：这些记录里带着 API Key 与接口地址。加归属之前任一组织的
管理员新建一条模型，其余组织的列表里就会立刻出现它、并且能用它调模型 —— 相当于
把自家密钥共享给了全平台。现在「组织私有」是默认，「全平台共享」是超管显式勾选
才有的例外（`PLATFORM_TENANT_ID`）。

这张表只负责「登记用户配了哪些模型」，真正调用时的行为仍由 app/services 下
各自的客户端决定（`embedding_client` / `vlm_client` / Haystack 的 generator）。
"""
from datetime import datetime
from typing import Optional

from sqlalchemy import (
    Boolean,
    DateTime,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base_class import Base

# 模型用途
MODEL_TYPE_EMBEDDING = "embedding"
MODEL_TYPE_LLM = "llm"
MODEL_TYPE_VLM = "vlm"
MODEL_TYPE_RERANK = "rerank"
MODEL_TYPES = (
    MODEL_TYPE_EMBEDDING,
    MODEL_TYPE_LLM,
    MODEL_TYPE_VLM,
    MODEL_TYPE_RERANK,
)

# 部署方式：本地部署 / 云厂商。大语言模型与视觉模型只允许 cloud
DEPLOY_TYPE_LOCAL = "local"
DEPLOY_TYPE_CLOUD = "cloud"
DEPLOY_TYPES = (DEPLOY_TYPE_LOCAL, DEPLOY_TYPE_CLOUD)

#: 「平台级」模型的归属哨兵值：全平台所有组织都可见，只有平台超管能维护。
#:
#: 为什么用 0 而不是 NULL：MySQL 的唯一索引里 NULL 互不相等，`(NULL, 用途, 名称)`
#: 可以重复插进去，重名与重复登记在平台级这一档就完全失去数据库兜底。用 0 之后
#: tenant_id 可以做成 NOT NULL，唯一约束在所有方言（含测试用的 SQLite）上口径一致。
#: tenants.id 是自增主键、从 1 开始，0 不是合法租户，不会与真实租户冲突。
#:
#: 附带的好处：迁移时 `DEFAULT 0` 让存量行自动成为平台级 —— 这正是它们原本的语义
#: （加隔离之前登记的模型是全平台共享的），不需要额外的回填判断。
PLATFORM_TENANT_ID = 0


class AiModel(Base):
    """一条模型配置。同一用途下可以登记多个，用 is_default 标出当前生效的那个。

    **归属**：`tenant_id` 决定这条配置属于谁 —— 某个具体租户（只有该组织可见可管），
    或 `PLATFORM_TENANT_ID`（平台级，全平台可见、只有超管可维护）。加这层之前模型
    是全局资源，任一组织管理员新建的模型会立刻出现在所有组织的列表里。
    """

    __tablename__ = "ai_models"
    __table_args__ = (
        # 同一用途下模型显示名不重复，避免列表里两条一模一样看不出区别。
        # 判定范围是**同一归属内**（租户内 / 平台级各算各的）—— 两个组织各自配一个
        # 叫「qwen3.8-max」的模型是正常的，不该互相挡住。
        UniqueConstraint("tenant_id", "model_type", "name", name="uq_ai_models_type_name"),
        # 同一个模型只能登记一次。显示名称不参与判定——改个显示名称存两遍，
        # 调的仍然是同一个部署、同一个接口、同一个模型，那是重复登记不是新模型。
        # 地址算在内是因为两台机器上各跑一个 bge-m3 确实是两回事。
        UniqueConstraint(
            "tenant_id",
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
    # ── 多租户归属 ──────────────────────────────────────────────────────────
    #: 所属租户；`PLATFORM_TENANT_ID`(0) 表示平台级（全平台共享）。
    #: 组织管理员新建时强制落本租户，不能自选；只有超管能显式建平台级。
    tenant_id: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=PLATFORM_TENANT_ID,
        server_default="0",
        index=True,
        comment="所属租户；0=平台级（全平台共享，仅超管可维护）",
    )
    #: 创建人。界面上标出这条是谁配的；用户被删除时由 users.delete_user 置空
    #: （模型本身跟着归属走，不随人消失）。
    owner_id: Mapped[Optional[int]] = mapped_column(
        Integer, nullable=True, index=True, comment="创建人（用户删除后置空）"
    )
    #: 企业端模型标识（仅企业端同步的平台模型使用，本地模型为空）
    external_model_id: Mapped[Optional[str]] = mapped_column(
        String(64), nullable=True, index=True, comment="企业端模型标识"
    )
    # 注：`visibility` / `scope_id` 两列（迁移 0032 加入）曾承载本组织内的
    # 「组织内可见性」三档，该配置项已整体移除，故这里不再映射。库里的列保留
    # 未删（不做破坏性 DDL），只是不再读写。
    name: Mapped[str] = mapped_column(
        String(64), nullable=False, comment="显示名称，用户自己起的"
    )

    model_type: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        index=True,
        comment="用途：embedding/llm/vlm/rerank",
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
