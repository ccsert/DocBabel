"""set null on task model and glossary foreign keys

Revision ID: 20261129_0004
Revises: 20260316_0003
Create Date: 2026-11-29 06:10:00
"""

from typing import Sequence

import alembic.op as op
import sqlalchemy as sa


revision: str = "20261129_0004"
down_revision: str | None = "20260316_0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _replace_fk(
    table_name: str,
    column_name: str,
    referred_table: str,
    constraint_name: str,
    ondelete: str | None,
) -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    for fk in inspector.get_foreign_keys(table_name):
        if fk.get("constrained_columns") == [column_name] and fk.get("referred_table") == referred_table:
            if fk.get("name"):
                op.drop_constraint(fk["name"], table_name, type_="foreignkey")
    op.create_foreign_key(
        constraint_name,
        table_name,
        referred_table,
        [column_name],
        ["id"],
        ondelete=ondelete,
    )


def upgrade() -> None:
    _replace_fk(
        "translation_tasks",
        "model_id",
        "custom_models",
        "translation_tasks_model_id_fkey",
        ondelete="SET NULL",
    )
    _replace_fk(
        "translation_tasks",
        "glossary_id",
        "glossary_sets",
        "translation_tasks_glossary_id_fkey",
        ondelete="SET NULL",
    )


def downgrade() -> None:
    _replace_fk(
        "translation_tasks",
        "model_id",
        "custom_models",
        "translation_tasks_model_id_fkey",
        ondelete=None,
    )
    _replace_fk(
        "translation_tasks",
        "glossary_id",
        "glossary_sets",
        "translation_tasks_glossary_id_fkey",
        ondelete=None,
    )
