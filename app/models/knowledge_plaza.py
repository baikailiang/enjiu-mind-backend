"""知识广场：发布状态、关注、互动、文档热度与治理审计。"""
from datetime import datetime
from typing import Optional

from sqlalchemy import (
    BigInteger,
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

PLAZA_STATUS_PUBLISHED = "published"
PLAZA_STATUS_HIDDEN = "hidden"
PLAZA_STATUS_PENDING = "pending"

PLAZA_REACTION_LIKE = "like"
PLAZA_REACTION_FAVORITE = "favorite"


class KnowledgePlazaEntry(Base):
    """知识库的广场发布信息；文件与权限仍以 knowledge_bases 为准。"""

    __tablename__ = "knowledge_plaza_entries"
    __table_args__ = (
        UniqueConstraint("kb_id", name="uq_knowledge_plaza_kb"),
        Index("ix_knowledge_plaza_tenant_status", "tenant_id", "status"),
        Index("ix_knowledge_plaza_published", "published_at"),
        Index("ix_knowledge_plaza_featured", "featured_weight"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    kb_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default=PLAZA_STATUS_HIDDEN, index=True
    )
    summary: Mapped[str] = mapped_column(Text, nullable=False, default="")
    tags_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    desktop_kind: Mapped[Optional[str]] = mapped_column(String(16))
    desktop_course: Mapped[Optional[str]] = mapped_column(String(128))
    desktop_about: Mapped[Optional[str]] = mapped_column(Text)
    desktop_quote_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    publication_revision: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    cover_storage_key: Mapped[Optional[str]] = mapped_column(
        String(512), nullable=True, comment="广场封面 MinIO key"
    )
    cover_mime: Mapped[Optional[str]] = mapped_column(
        String(128), nullable=True
    )
    cover_updated_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime, nullable=True
    )
    featured_weight: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    published_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    published_by: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    view_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    follow_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    like_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    favorite_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    comment_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now(), nullable=False
    )


class KnowledgePlazaAuthorFollow(Base):
    __tablename__ = "knowledge_plaza_author_follows"
    __table_args__ = (Index("ix_plaza_author_followers", "tenant_id", "author_id"),)

    tenant_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    author_id: Mapped[int] = mapped_column(Integer, primary_key=True)


class KnowledgePlazaFollow(Base):
    __tablename__ = "knowledge_plaza_follows"
    __table_args__ = (
        UniqueConstraint("user_id", "kb_id", name="uq_knowledge_plaza_follow"),
        Index("ix_knowledge_plaza_follow_kb", "kb_id"),
        Index("ix_knowledge_plaza_follow_user", "tenant_id", "user_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    user_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    kb_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False
    )


class KnowledgePlazaAudit(Base):
    """广场发布、下架、审核等治理动作。"""

    __tablename__ = "knowledge_plaza_audit"
    __table_args__ = (
        Index("ix_knowledge_plaza_audit_tenant", "tenant_id", "created_at"),
        Index("ix_knowledge_plaza_audit_kb", "kb_id", "created_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    kb_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    action: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    actor_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    reason: Mapped[str] = mapped_column(String(500), nullable=False, default="")
    before_status: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    after_status: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False, index=True
    )


class KnowledgePlazaReaction(Base):
    """用户对广场知识库的点赞 / 收藏。"""

    __tablename__ = "knowledge_plaza_reactions"
    __table_args__ = (
        UniqueConstraint(
            "user_id", "kb_id", "kind", name="uq_knowledge_plaza_reaction"
        ),
        Index("ix_knowledge_plaza_reaction_kb", "kb_id", "kind"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    user_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    kb_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False
    )


class KnowledgePlazaComment(Base):
    """广场知识库评论。"""

    __tablename__ = "knowledge_plaza_comments"
    __table_args__ = (
        Index("ix_knowledge_plaza_comment_kb", "kb_id", "created_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    kb_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    user_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    content: Mapped[str] = mapped_column(String(2000), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False
    )


class KnowledgePlazaDocStat(Base):
    """广场热门文档曝光/查看计数。"""

    __tablename__ = "knowledge_plaza_doc_stats"
    __table_args__ = (
        UniqueConstraint("kb_id", "task_id", name="uq_knowledge_plaza_doc_stat"),
        Index("ix_knowledge_plaza_doc_stat_hot", "view_count", "updated_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    kb_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    task_id: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    view_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now(), nullable=False
    )


class KnowledgePlazaView(Base):
    """用户浏览记录，用于个性化推荐。"""

    __tablename__ = "knowledge_plaza_views"
    __table_args__ = (
        UniqueConstraint("user_id", "kb_id", name="uq_knowledge_plaza_view"),
        Index("ix_knowledge_plaza_view_user", "tenant_id", "user_id", "last_viewed_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    user_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    kb_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    view_count: Mapped[int] = mapped_column(BigInteger, nullable=False, default=1)
    last_viewed_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False
    )
