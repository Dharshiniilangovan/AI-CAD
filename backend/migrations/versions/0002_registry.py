"""registry: markdown docs, registry items, agents

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-20
"""
from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from pgvector.sqlalchemy import Vector
from sqlalchemy.dialects import postgresql

revision: str = "0002"
down_revision: Union[str, None] = "0001"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# (name, values) for every native enum type created by this migration.
ENUMS: dict[str, tuple[str, ...]] = {
    "markdown_doc_kind": ("agent_prompt", "orchestration", "skill", "other"),
    "registry_item_kind": ("skill", "tool", "mcp_server"),
    "registry_version_status": ("draft", "published", "deprecated"),
    "agent_version_status": ("draft", "testing", "published", "deprecated"),
    "agent_model_tier": ("planner", "worker"),
}


def _enum(name: str) -> postgresql.ENUM:
    # create_type=False: the types are created explicitly below, once each.
    return postgresql.ENUM(*ENUMS[name], name=name, create_type=False)


def _created_at() -> sa.Column:
    return sa.Column(
        "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
    )


def upgrade() -> None:
    bind = op.get_bind()
    for name, values in ENUMS.items():
        postgresql.ENUM(*values, name=name).create(bind, checkfirst=True)

    op.create_table(
        "markdown_docs",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("name", sa.Text(), nullable=False, unique=True),
        sa.Column("kind", _enum("markdown_doc_kind"), nullable=False),
        sa.Column("active_version", sa.Integer(), nullable=True),
        _created_at(),
    )

    op.create_table(
        "markdown_versions",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("doc_id", sa.Uuid(), sa.ForeignKey("markdown_docs.id"), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("content_hash", sa.Text(), nullable=False),
        sa.Column("message", sa.Text(), nullable=False, server_default=""),
        sa.Column("author", sa.Text(), nullable=False, server_default="user"),
        _created_at(),
        sa.UniqueConstraint("doc_id", "version", name="uq_markdown_versions_doc_version"),
        sa.CheckConstraint("version >= 1", name="ck_markdown_versions_version_pos"),
    )
    op.create_index("ix_markdown_versions_doc_id", "markdown_versions", ["doc_id"])

    op.create_table(
        "registry_items",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("kind", _enum("registry_item_kind"), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("description", sa.Text(), nullable=False, server_default=""),
        _created_at(),
        sa.UniqueConstraint("kind", "name", name="uq_registry_items_kind_name"),
    )

    op.create_table(
        "registry_item_versions",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("item_id", sa.Uuid(), sa.ForeignKey("registry_items.id"), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("spec", postgresql.JSONB(), nullable=False),
        sa.Column("changelog", sa.Text(), nullable=False, server_default=""),
        sa.Column(
            "status", _enum("registry_version_status"), nullable=False, server_default="draft"
        ),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("deprecated_at", sa.DateTime(timezone=True), nullable=True),
        _created_at(),
        sa.UniqueConstraint("item_id", "version", name="uq_registry_item_versions_item_version"),
        sa.CheckConstraint("version >= 1", name="ck_registry_item_versions_version_pos"),
    )
    op.create_index("ix_registry_item_versions_item_id", "registry_item_versions", ["item_id"])

    op.create_table(
        "agents",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("name", sa.Text(), nullable=False, unique=True),
        sa.Column("description", sa.Text(), nullable=False, server_default=""),
        sa.Column("domain", sa.Text(), nullable=False, server_default="toothbrush_cad"),
        _created_at(),
    )

    op.create_table(
        "agent_versions",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("agent_id", sa.Uuid(), sa.ForeignKey("agents.id"), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("status", _enum("agent_version_status"), nullable=False, server_default="draft"),
        sa.Column("model_tier", _enum("agent_model_tier"), nullable=False, server_default="worker"),
        sa.Column(
            "prompt_doc_id", sa.Uuid(), sa.ForeignKey("markdown_docs.id"), nullable=False
        ),
        sa.Column("prompt_version", sa.Integer(), nullable=False),
        sa.Column("manifest", postgresql.JSONB(), nullable=False),
        sa.Column(
            "bindings", postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")
        ),
        sa.Column("test_result", postgresql.JSONB(), nullable=True),
        sa.Column(
            "provenance",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("""'{"origin": "human"}'::jsonb"""),
        ),
        sa.Column("manifest_embedding", Vector(768), nullable=True),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("deprecated_at", sa.DateTime(timezone=True), nullable=True),
        _created_at(),
        sa.UniqueConstraint("agent_id", "version", name="uq_agent_versions_agent_version"),
        sa.CheckConstraint("version >= 1", name="ck_agent_versions_version_pos"),
    )
    op.create_index("ix_agent_versions_agent_id", "agent_versions", ["agent_id"])
    op.create_index(
        "ix_agent_versions_manifest_embedding_hnsw",
        "agent_versions",
        ["manifest_embedding"],
        postgresql_using="hnsw",
        postgresql_ops={"manifest_embedding": "vector_cosine_ops"},
    )


def downgrade() -> None:
    op.drop_index("ix_agent_versions_manifest_embedding_hnsw", table_name="agent_versions")
    op.drop_index("ix_agent_versions_agent_id", table_name="agent_versions")
    op.drop_table("agent_versions")
    op.drop_table("agents")
    op.drop_index("ix_registry_item_versions_item_id", table_name="registry_item_versions")
    op.drop_table("registry_item_versions")
    op.drop_table("registry_items")
    op.drop_index("ix_markdown_versions_doc_id", table_name="markdown_versions")
    op.drop_table("markdown_versions")
    op.drop_table("markdown_docs")

    bind = op.get_bind()
    for name, values in reversed(list(ENUMS.items())):
        postgresql.ENUM(*values, name=name).drop(bind, checkfirst=True)
