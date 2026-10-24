"""RAG 智能问答会话与消息表。

纯新增两张表，不改动任何既有表：
- `rag_conversations`：个人会话（tenant_id + owner_id 隔离，固定知识库范围）
- `rag_messages`：问题与回答（assistant 流式开始先建行，结束后原地更新）

沿用项目约定：不开 DDL 外键、TEXT 列不写 server_default。

Revision ID: 0037_rag_conversations
Revises: 0036_skill_packs
Create Date: 2026-10-20
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0037_rag_conversations"
down_revision: str = "0036_skill_packs"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "rag_conversations",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True, comment="主键"),
        sa.Column("tenant_id", sa.Integer(), nullable=False, comment="所属租户"),
        sa.Column("owner_id", sa.Integer(), nullable=False, comment="所有者（用户 id）"),
        sa.Column("client_conversation_id", sa.String(length=64), nullable=True, comment="前端首条消息幂等键"),
        sa.Column("title", sa.String(length=100), nullable=False, server_default="", comment="会话标题"),
        sa.Column("kb_id", sa.Integer(), nullable=True, comment="固定检索范围；空表示全部知识库"),
        sa.Column("kb_name_snapshot", sa.String(length=128), nullable=True, comment="知识库名称快照"),
        sa.Column("doc_ids_json", sa.Text(), nullable=True, comment="固定文档范围（task_id JSON 数组）"),
        sa.Column("turn_count", sa.Integer(), nullable=False, server_default="0", comment="用户提问轮数"),
        sa.Column("last_message_at", sa.DateTime(), nullable=True, comment="最后一条消息时间"),
        sa.Column("is_deleted", sa.Boolean(), nullable=False, server_default=sa.false(), comment="是否已删除"),
        sa.Column("deleted_at", sa.DateTime(), nullable=True, comment="删除时间"),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now(), comment="创建时间"),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now(), comment="更新时间"),
        sa.UniqueConstraint(
            "tenant_id", "owner_id", "client_conversation_id", name="uq_rag_conversation_client"
        ),
        comment="RAG 智能问答会话",
    )
    op.create_index(
        "ix_rag_conversations_owner_time",
        "rag_conversations",
        ["tenant_id", "owner_id", "is_deleted", "last_message_at"],
    )
    op.create_index("ix_rag_conversations_kb", "rag_conversations", ["kb_id"])

    op.create_table(
        "rag_messages",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True, comment="主键"),
        sa.Column("conversation_id", sa.Integer(), nullable=False, comment="所属会话"),
        sa.Column("tenant_id", sa.Integer(), nullable=False, comment="所属租户（冗余隔离）"),
        sa.Column("role", sa.String(length=16), nullable=False, comment="user / assistant"),
        sa.Column("content", sa.Text(), nullable=False, comment="问题或回答正文"),
        sa.Column("status", sa.String(length=16), nullable=False, comment="streaming/completed/empty/failed/stopped"),
        sa.Column("sources_json", sa.Text(), nullable=True, comment="assistant 引用源快照（JSON 数组）"),
        sa.Column("cited_indices_json", sa.String(length=255), nullable=True, comment="实际引用角标序号（JSON 数组）"),
        sa.Column("client_message_id", sa.String(length=64), nullable=True, comment="用户消息幂等键"),
        sa.Column("reply_to_id", sa.Integer(), nullable=True, comment="assistant 对应的 user 消息 id"),
        sa.Column("retrieval_query", sa.String(length=2000), nullable=True, comment="实际用于检索的问题"),
        sa.Column("rewrite_status", sa.String(length=16), nullable=True, comment="skipped/success/failed"),
        sa.Column("model_name", sa.String(length=128), nullable=True, comment="作答模型快照"),
        sa.Column("prompt_tokens", sa.Integer(), nullable=True, comment="输入 token"),
        sa.Column("completion_tokens", sa.Integer(), nullable=True, comment="输出 token"),
        sa.Column("elapsed_ms", sa.Integer(), nullable=True, comment="本轮耗时"),
        sa.Column("finish_reason", sa.String(length=32), nullable=True, comment="模型结束原因"),
        sa.Column("error_message", sa.String(length=500), nullable=True, comment="失败原因（面向用户）"),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now(), comment="创建时间"),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now(), comment="更新时间"),
        sa.UniqueConstraint("conversation_id", "client_message_id", name="uq_rag_message_client"),
        sa.UniqueConstraint("conversation_id", "reply_to_id", name="uq_rag_message_reply"),
        comment="RAG 智能问答消息",
    )
    op.create_index(
        "ix_rag_messages_conversation_id", "rag_messages", ["conversation_id", "id"]
    )
    op.create_index(
        "ix_rag_messages_conversation_status", "rag_messages", ["conversation_id", "status"]
    )


def downgrade() -> None:
    op.drop_index("ix_rag_messages_conversation_status", table_name="rag_messages")
    op.drop_index("ix_rag_messages_conversation_id", table_name="rag_messages")
    op.drop_table("rag_messages")
    op.drop_index("ix_rag_conversations_kb", table_name="rag_conversations")
    op.drop_index("ix_rag_conversations_owner_time", table_name="rag_conversations")
    op.drop_table("rag_conversations")
