"""designs, design_versions and artifacts

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-20
"""
from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0004"
down_revision: Union[str, None] = "0003"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

KINDS = ("step", "iges")


def upgrade() -> None:
    bind = op.get_bind()
    postgresql.ENUM(*KINDS, name="artifact_kind").create(bind, checkfirst=True)

    op.create_table(
        "designs",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("created_by", sa.Text(), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
    )
    op.create_table(
        "design_versions",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("design_id", sa.Uuid(), sa.ForeignKey("designs.id"), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("parent_version", sa.Integer(), nullable=True),
        sa.Column("spec", postgresql.JSONB(), nullable=False),
        sa.Column("spec_sha256", sa.Text(), nullable=False),
        sa.Column("metrics", postgresql.JSONB(), nullable=False),
        sa.Column("features", postgresql.JSONB(), nullable=False),
        sa.Column("mates", postgresql.JSONB(), nullable=False),
        sa.Column("roundtrip", postgresql.JSONB(), nullable=False),
        sa.Column("run_id", sa.Uuid(), sa.ForeignKey("runs.id"), nullable=True),
        sa.Column("created_by", sa.Text(), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.UniqueConstraint("design_id", "version", name="uq_design_versions_design_version"),
        sa.CheckConstraint("version >= 1", name="ck_design_versions_version_pos"),
        sa.CheckConstraint(
            "parent_version IS NULL OR parent_version < version",
            name="ck_design_versions_parent_before_version",
        ),
    )
    op.create_table(
        "artifacts",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "design_version_id", sa.Uuid(), sa.ForeignKey("design_versions.id"), nullable=False
        ),
        sa.Column(
            "kind", postgresql.ENUM(*KINDS, name="artifact_kind", create_type=False), nullable=False
        ),
        sa.Column("filename", sa.Text(), nullable=False),
        sa.Column("object_key", sa.Text(), nullable=False),
        sa.Column("sha256", sa.Text(), nullable=False),
        sa.Column("size_bytes", sa.BigInteger(), nullable=False),
        sa.Column("content_type", sa.Text(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.UniqueConstraint("object_key", name="uq_artifacts_object_key"),
    )
    op.create_index("ix_artifacts_design_version_id", "artifacts", ["design_version_id"])


def downgrade() -> None:
    op.drop_index("ix_artifacts_design_version_id", table_name="artifacts")
    op.drop_table("artifacts")
    op.drop_table("design_versions")
    op.drop_table("designs")
    postgresql.ENUM(*KINDS, name="artifact_kind").drop(op.get_bind(), checkfirst=True)
