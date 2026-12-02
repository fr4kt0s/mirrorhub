"""Add repository.index_check (repository index check before publishing an export).

Revision ID: 0012
Revises: 0011
Create Date: 2026-12-02
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0012"
down_revision: str | None = "0011"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _existing_columns() -> set[str]:
    inspector = sa.inspect(op.get_bind())
    return {column["name"] for column in inspector.get_columns("repository")}


def upgrade() -> None:
    if "index_check" not in _existing_columns():
        op.add_column(
            "repository",
            sa.Column("index_check", sa.String(), nullable=False, server_default="block"),
        )


def downgrade() -> None:
    if "index_check" in _existing_columns():
        op.drop_column("repository", "index_check")
