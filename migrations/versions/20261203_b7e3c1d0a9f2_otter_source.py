"""otter source

Revision ID: b7e3c1d0a9f2
Revises: a5d4005afd19
Create Date: 2026-12-03 16:00:00

Hand-written: autogenerate doesn't detect new enum values. ALTER TYPE ... ADD VALUE can't run
inside a transaction block, hence autocommit_block. Postgres can't drop an enum value, so
downgrade leaves 'otter' in place (harmless).
"""
from collections.abc import Sequence

from alembic import op

revision: str = 'b7e3c1d0a9f2'
down_revision: str | None = 'a5d4005afd19'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("ALTER TYPE source ADD VALUE IF NOT EXISTS 'otter'")


def downgrade() -> None:
    pass
