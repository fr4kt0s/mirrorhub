"""Add repository.signing_keys (allowed upstream signing keys, like APT's signed-by).

Empty for existing repositories: any key in the keyring is accepted, as before, and
every job notes it. A key in the keyring that is not in a non-empty list fails the
signature check.

Revision ID: 0014
Revises: 0013
Create Date: 2026-12-06
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0014"
down_revision: str | None = "0013"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _existing_columns() -> set[str]:
    inspector = sa.inspect(op.get_bind())
    return {column["name"] for column in inspector.get_columns("repository")}


def upgrade() -> None:
    if "signing_keys" not in _existing_columns():
        op.add_column(
            "repository",
            sa.Column("signing_keys", sa.JSON(), nullable=False, server_default="[]"),
        )


def downgrade() -> None:
    if "signing_keys" in _existing_columns():
        with op.batch_alter_table("repository") as batch:
            batch.drop_column("signing_keys")
