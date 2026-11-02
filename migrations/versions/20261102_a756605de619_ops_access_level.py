"""ops access level

Revision ID: a756605de619
Revises: bf1d36ea361f
Create Date: 2026-11-02 13:33:35.061620

ALTER TYPE ... ADD VALUE can't run inside a transaction block. Postgres can't drop an enum
value, so downgrade leaves 'ops' in place (harmless).
"""
from collections.abc import Sequence

from alembic import op

revision: str = 'a756605de619'
down_revision: str | None = 'bf1d36ea361f'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("ALTER TYPE access_level ADD VALUE IF NOT EXISTS 'ops'")


def downgrade() -> None:
    pass
