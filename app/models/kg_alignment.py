"""对齐待复核队列：知识点没能对齐到标准概念时，把候选留在这里等人复核。

**为什么单独建表**：

1. 图 Schema 是严格白名单（11 个 Label / 11 个 Relationship，规范里没定义的一律不发明），
   「待复核」是**流程状态**而不是图里的实体，塞进图里既要破白名单、又没法表达
   「谁复核的、复核成没成」；
2. 候选以前只活在 `AlignmentResult.candidates` 里，而 `build_for_task` 的返回值会随
   `result_json` 一起在任务删除时消失 —— 等于丢掉。这张表让它独立于任务存活；
3. 复核是个有状态的队列（pending → approved / rejected），关系库本来就是干这个的。

租户隔离与其它业务表一致：`tenant_id` 是查询的第一道过滤条件。
"""
from datetime import datetime
from typing import Optional

from sqlalchemy import Boolean, DateTime, Index, Integer, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base_class import Base

# 复核状态
ALIGNMENT_STATUS_PENDING = "pending"
ALIGNMENT_STATUS_APPROVED = "approved"
ALIGNMENT_STATUS_REJECTED = "rejected"
ALIGNMENT_STATUSES = (
    ALIGNMENT_STATUS_PENDING,
    ALIGNMENT_STATUS_APPROVED,
    ALIGNMENT_STATUS_REJECTED,
)


class KgAlignmentCandidate(Base):
    """一条「没对齐上、等人工复核」的知识点。

    `candidates` 是 JSON 文本：`[{"concept_id":..., "concept_name":..., "similarity":...}]`
    （相似度最高的前几个，供复核时直接挑）。存文本而不是拆列，是因为候选个数与
    结构由对齐算法决定，拆成列只会让算法一改就要动表。
    """

    __tablename__ = "kg_alignment_candidates"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    # 归属租户：查询的第一道过滤条件
    tenant_id: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # 来源知识库与导入任务（任务删掉后这条候选仍然保留，只作溯源用）
    kb_id: Mapped[int] = mapped_column(Integer, nullable=False)
    task_id: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    # 没能对齐上的知识点原文
    text: Mapped[str] = mapped_column(Text, nullable=False)
    # 该知识点在图里的节点 id（复核通过/晋升时补 RESOLVED_TO 用）
    kp_node_id: Mapped[str] = mapped_column(
        String(255), nullable=False, default="")
    # 候选概念（JSON 文本，见类文档）
    candidates: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    # 为什么没对齐上：向量服务不可用 / 最高相似度未达阈值 / 概念库为空
    degrade_reason: Mapped[str] = mapped_column(
        String(255), nullable=False, default="")
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default=ALIGNMENT_STATUS_PENDING)
    remark: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    # 复核结论：关联到的概念 id；晋升时是新概念的 id
    resolved_concept_id: Mapped[Optional[str]] = mapped_column(
        String(255), nullable=True)
    # 是否由「晋升」新建概念（否则是通过已有候选）
    promoted: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False)
    reviewer_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    reviewed_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now())
    updated_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime, nullable=True, onupdate=func.now())

    __table_args__ = (
        # 队列页按「租户 + 状态 + 时间倒序」翻页，索引照它建
        Index("idx_kg_align_tenant_status", "tenant_id", "status", "id"),
        Index("idx_kg_align_task", "task_id"),
    )
