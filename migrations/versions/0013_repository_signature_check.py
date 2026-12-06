"""Add repository.signature_check and max_release_age_days (upstream signature check).

Existing repositories start in mode ``warn``: their keys may not be imported yet, and
setup findings (unsigned, expired, stale, unlisted) should be looked at before
switching to ``block``. Integrity findings block in both modes. New repositories get
``block`` from the model default.

Revision ID: 0013
Revises: 0012
Create Date: 2026-12-06
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0013"
down_revision: str | None = "0012"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _existing_columns() -> set[str]:
    inspector = sa.inspect(op.get_bind())
    return {column["name"] for column in inspector.get_columns("repository")}


def upgrade() -> None:
    columns = _existing_columns()
    if "signature_check" not in columns:
        op.add_column(
            "repository",
            sa.Column("signature_check", sa.String(), nullable=False, server_default="warn"),
        )
    if "max_release_age_days" not in columns:
        op.add_column(
            "repository",
            sa.Column("max_release_age_days", sa.Integer(), nullable=False, server_default="0"),
        )


def downgrade() -> None:
    columns = _existing_columns()
    with op.batch_alter_table("repository") as batch:
        if "max_release_age_days" in columns:
            batch.drop_column("max_release_age_days")
        if "signature_check" in columns:
            batch.drop_column("signature_check")
