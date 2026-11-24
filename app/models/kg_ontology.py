"""静态本体词表（MySQL 权威源）。

以前本体是 `seed_data.py` 里的代码常量，改一行词表要重建后端镜像；租户也没有
任何自定义词条的位置。这里把它规范成 7 张词表 + 1 张发布记录：

- 标准 / 岗位 / 技能 / 概念四类实体；
- 技能→岗位、概念→标准两条多对多关系；
- 专业大类字典（覆盖度口径）；
- `kg_ontology_release`：一次「DB → Neo4j 静态层投影」的版本指纹。

`tenant_id = 0` 表示**平台级**（全平台共享），非 0 表示某租户自定义。静态层
投影后图节点的 id 也按这个规则区分：平台级直接用 code，租户级用
`t{tenant_id}:{code}`，避免「两租户同 code」撞唯一约束。

沿用仓库约定：不开 DDL 外键（逻辑外键）、每列写中文 comment、TEXT 不写
server_default，默认值交给 ORM 的 `default=`。
"""
from datetime import datetime
from typing import Optional

from sqlalchemy import (
    DateTime,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base_class import Base

#: 平台级词条（全平台共享）
PLATFORM_TENANT_ID = 0

# 标准状态
STANDARD_STATUS_DRAFT = "draft"
STANDARD_STATUS_PUBLISHED = "published"
STANDARD_STATUS_DEPRECATED = "deprecated"
STANDARD_STATUSES = (
    STANDARD_STATUS_DRAFT,
    STANDARD_STATUS_PUBLISHED,
    STANDARD_STATUS_DEPRECATED,
)

# 概念向量状态：none=还没算 / ready=可参与对齐 / stale=算过但模型或文本变了
EMBEDDING_STATE_NONE = "none"
EMBEDDING_STATE_READY = "ready"
EMBEDDING_STATE_STALE = "stale"
EMBEDDING_STATES = (
    EMBEDDING_STATE_NONE,
    EMBEDDING_STATE_READY,
    EMBEDDING_STATE_STALE,
)

# 概念来源
CONCEPT_ORIGIN_SEED = "seed"
CONCEPT_ORIGIN_PROMOTED = "promoted"
CONCEPT_ORIGIN_VALUES = (CONCEPT_ORIGIN_SEED, CONCEPT_ORIGIN_PROMOTED)

# 发布状态
RELEASE_STATUS_PENDING = "pending"
RELEASE_STATUS_PROJECTED = "projected"
RELEASE_STATUS_FAILED = "failed"
RELEASE_STATUSES = (
    RELEASE_STATUS_PENDING,
    RELEASE_STATUS_PROJECTED,
    RELEASE_STATUS_FAILED,
)


class _OntologyMixin:
    """词表公共列（不单独建表，只做列定义复用）。"""

    id: Mapped[int] = mapped_column(
        Integer, primary_key=True, autoincrement=True, comment="主键")
    tenant_id: Mapped[int] = mapped_column(
        Integer, nullable=False, default=PLATFORM_TENANT_ID, index=True,
        comment="租户 id；0=平台级（全平台共享），非 0=租户自定义")
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), comment="创建时间")
    updated_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime, nullable=True, onupdate=func.now(), comment="更新时间")


class KgIndustryStandard(_OntologyMixin, Base):
    """权威标准（人社部 / 教育部 1+X 等）。"""

    __tablename__ = "kg_industry_standard"
    __table_args__ = (
        UniqueConstraint("tenant_id", "code", name="uq_kg_standard_tenant_code"),
        Index("idx_kg_standard_tenant_status", "tenant_id", "status"),
    )

    code: Mapped[str] = mapped_column(
        String(255), nullable=False, comment="稳定编码（投影到图节点 id 的依据）")
    name: Mapped[str] = mapped_column(String(255), nullable=False, comment="标准名称")
    version: Mapped[str] = mapped_column(
        String(64), nullable=False, default="", comment="版本（如 2022年版 / 中级）")
    issuer: Mapped[str] = mapped_column(
        String(255), nullable=False, default="", comment="发布机构")
    source_url: Mapped[str] = mapped_column(
        String(512), nullable=False, default="", comment="权威来源链接")
    effective_date: Mapped[str] = mapped_column(
        String(32), nullable=False, default="", comment="生效日期（原样文本）")
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default=STANDARD_STATUS_PUBLISHED,
        comment="draft / published / deprecated")
    major_categories: Mapped[str] = mapped_column(
        Text, nullable=False, default="[]", comment="适用专业大类（JSON 数组文本）")
    release_id: Mapped[Optional[int]] = mapped_column(
        Integer, nullable=True, comment="最近一次发布记录 id（逻辑外键）")


class KgJobRole(_OntologyMixin, Base):
    """岗位（稳定职业分类骨架，不直接吃招聘网站的实时岗位）。"""

    __tablename__ = "kg_job_role"
    __table_args__ = (
        UniqueConstraint("tenant_id", "code", name="uq_kg_role_tenant_code"),
        Index("idx_kg_role_tenant_level", "tenant_id", "level"),
    )

    code: Mapped[str] = mapped_column(
        String(255), nullable=False, comment="稳定编码（投影到图节点 id 的依据）")
    name: Mapped[str] = mapped_column(String(255), nullable=False, comment="岗位名称")
    level: Mapped[str] = mapped_column(
        String(16), nullable=False, default="L2", comment="等级 L1/L2/L3")
    description: Mapped[str] = mapped_column(
        Text, nullable=False, default="", comment="岗位描述")
    major_categories: Mapped[str] = mapped_column(
        Text, nullable=False, default="[]", comment="适用专业大类（JSON 数组文本）")
    market_source: Mapped[str] = mapped_column(
        String(255), nullable=False, default="", comment="市场数据来源")
    review_due_date: Mapped[str] = mapped_column(
        String(32), nullable=False, default="", comment="下次复核日期（原样文本）")
    release_id: Mapped[Optional[int]] = mapped_column(
        Integer, nullable=True, comment="最近一次发布记录 id（逻辑外键）")


class KgRequiredSkill(_OntologyMixin, Base):
    """标准要求的技能（标准 -[:MANDATES]-> 技能）。"""

    __tablename__ = "kg_required_skill"
    __table_args__ = (
        UniqueConstraint("tenant_id", "code", name="uq_kg_skill_tenant_code"),
        Index("idx_kg_skill_tenant_standard", "tenant_id", "standard_code"),
    )

    code: Mapped[str] = mapped_column(
        String(255), nullable=False, comment="稳定编码（投影到图节点 id 的依据）")
    name: Mapped[str] = mapped_column(String(255), nullable=False, comment="技能名称")
    competency_level: Mapped[str] = mapped_column(
        String(16), nullable=False, default="L2", comment="等级 L1/L2/L3")
    standard_code: Mapped[str] = mapped_column(
        String(255), nullable=False, default="", comment="所属标准 code（逻辑外键）")
    release_id: Mapped[Optional[int]] = mapped_column(
        Integer, nullable=True, comment="最近一次发布记录 id（逻辑外键）")


class KgSkillConcept(_OntologyMixin, Base):
    """对齐锚点概念（知识点的归一化目标）。"""

    __tablename__ = "kg_skill_concept"
    __table_args__ = (
        UniqueConstraint("tenant_id", "code", name="uq_kg_concept_tenant_code"),
        Index("idx_kg_concept_tenant_state", "tenant_id", "embedding_state"),
    )

    code: Mapped[str] = mapped_column(
        String(255), nullable=False, comment="稳定编码（投影到图节点 id 的依据）")
    name: Mapped[str] = mapped_column(String(255), nullable=False, comment="概念名称")
    category: Mapped[str] = mapped_column(
        String(64), nullable=False, default="通用", comment="概念分类")
    embedding_state: Mapped[str] = mapped_column(
        String(16), nullable=False, default=EMBEDDING_STATE_NONE,
        comment="none / ready / stale")
    origin: Mapped[str] = mapped_column(
        String(16), nullable=False, default=CONCEPT_ORIGIN_SEED,
        comment="seed=种子导入 / promoted=人工晋升")
    embedding: Mapped[Optional[str]] = mapped_column(
        Text, nullable=True, comment="概念向量（JSON 数组文本）")
    embedding_model: Mapped[str] = mapped_column(
        String(64), nullable=False, default="", comment="算该向量时的模型名")
    release_id: Mapped[Optional[int]] = mapped_column(
        Integer, nullable=True, comment="最近一次发布记录 id（逻辑外键）")


class KgSkillRoleLink(_OntologyMixin, Base):
    """技能 -[:QUALIFIES]-> 岗位。"""

    __tablename__ = "kg_skill_role_link"
    __table_args__ = (
        UniqueConstraint("tenant_id", "skill_code", "role_code",
                         name="uq_kg_skill_role"),
        Index("idx_kg_skill_role_tenant", "tenant_id"),
    )

    skill_code: Mapped[str] = mapped_column(
        String(255), nullable=False, comment="技能 code（逻辑外键）")
    role_code: Mapped[str] = mapped_column(
        String(255), nullable=False, comment="岗位 code（逻辑外键）")
    release_id: Mapped[Optional[int]] = mapped_column(
        Integer, nullable=True, comment="最近一次发布记录 id（逻辑外键）")


class KgConceptStandardLink(_OntologyMixin, Base):
    """概念 -[:ALIGNS_WITH]-> 标准。"""

    __tablename__ = "kg_concept_standard_link"
    __table_args__ = (
        UniqueConstraint("tenant_id", "concept_code", "standard_code",
                         name="uq_kg_concept_standard"),
        Index("idx_kg_concept_standard_tenant", "tenant_id"),
    )

    concept_code: Mapped[str] = mapped_column(
        String(255), nullable=False, comment="概念 code（逻辑外键）")
    standard_code: Mapped[str] = mapped_column(
        String(255), nullable=False, comment="标准 code（逻辑外键）")
    release_id: Mapped[Optional[int]] = mapped_column(
        Integer, nullable=True, comment="最近一次发布记录 id（逻辑外键）")


class KgSkillConceptLink(_OntologyMixin, Base):
    """技能 -[:REQUIRES_CONCEPT]-> 概念（差距分析的技能级粒度）。

    没有这张表时，岗位要求概念只能按「技能所属标准」整包推导：一个标准下的
    所有概念都会算成该岗位的要求，与具体技能无关。有了直接映射，差距分析
    优先按技能取概念，映射缺失的技能才回退到标准级。
    """

    __tablename__ = "kg_skill_concept_link"
    __table_args__ = (
        UniqueConstraint("tenant_id", "skill_code", "concept_code",
                         name="uq_kg_skill_concept"),
        Index("idx_kg_skill_concept_tenant", "tenant_id"),
    )

    skill_code: Mapped[str] = mapped_column(
        String(255), nullable=False, comment="技能 code（逻辑外键）")
    concept_code: Mapped[str] = mapped_column(
        String(255), nullable=False, comment="概念 code（逻辑外键）")
    release_id: Mapped[Optional[int]] = mapped_column(
        Integer, nullable=True, comment="最近一次发布记录 id（逻辑外键）")


class KgMajorCategory(_OntologyMixin, Base):
    """专业大类 / 专业类字典（覆盖度统计与「暂无对标标准」判断）。"""

    __tablename__ = "kg_major_category"
    __table_args__ = (
        UniqueConstraint("tenant_id", "code", name="uq_kg_major_tenant_code"),
        Index("idx_kg_major_tenant_parent", "tenant_id", "parent_code"),
    )

    code: Mapped[str] = mapped_column(
        String(64), nullable=False, comment="专业大类/专业类编码")
    name: Mapped[str] = mapped_column(
        String(128), nullable=False, comment="专业大类/专业类名称")
    parent_code: Mapped[str] = mapped_column(
        String(64), nullable=False, default="", comment="上级编码（空=顶级）")
    release_id: Mapped[Optional[int]] = mapped_column(
        Integer, nullable=True, comment="最近一次发布记录 id（逻辑外键）")


class KgOntologyRelease(Base):
    """一次 DB → 图库静态层的发布记录（发布/失败都可追溯）。"""

    __tablename__ = "kg_ontology_release"
    __table_args__ = (
        Index("idx_kg_release_tenant_status", "tenant_id", "status", "id"),
    )

    id: Mapped[int] = mapped_column(
        Integer, primary_key=True, autoincrement=True, comment="主键")
    tenant_id: Mapped[int] = mapped_column(
        Integer, nullable=False, default=PLATFORM_TENANT_ID,
        comment="发布范围；0=平台级（平台词条 + 本租户词条）")
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default=RELEASE_STATUS_PENDING,
        comment="pending / projected / failed")
    node_counts: Mapped[str] = mapped_column(
        Text, nullable=False, default="{}", comment="投影节点计数（JSON 文本）")
    rel_counts: Mapped[str] = mapped_column(
        Text, nullable=False, default="{}", comment="投影关系计数（JSON 文本）")
    vector_model: Mapped[str] = mapped_column(
        String(64), nullable=False, default="", comment="本次发布使用的向量模型")
    fingerprint: Mapped[str] = mapped_column(
        String(64), nullable=False, default="", comment="词表内容指纹（漂移检查用）")
    snapshot: Mapped[Optional[str]] = mapped_column(
        Text, nullable=True, default="{}",
        comment="发布时的词表快照（JSON 文本，用于精确比对未发布变更）")
    operator_id: Mapped[Optional[int]] = mapped_column(
        Integer, nullable=True, comment="操作人用户 id")
    error: Mapped[str] = mapped_column(
        Text, nullable=False, default="", comment="失败原因")
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), comment="创建时间")
    updated_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime, nullable=True, onupdate=func.now(), comment="更新时间")
