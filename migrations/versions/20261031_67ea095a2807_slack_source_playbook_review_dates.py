"""slack source, playbook review dates

Revision ID: 67ea095a2807
Revises: d3f2136c8800
Create Date: 2026-10-31 15:44:21.570824

Hand-edited: autogenerate doesn't detect new enum values. ALTER TYPE ... ADD VALUE can't run
inside a transaction block, hence autocommit_block. Postgres can't drop an enum value, so
downgrade leaves 'slack' in place (harmless).
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = '67ea095a2807'
down_revision: str | None = 'd3f2136c8800'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("ALTER TYPE source ADD VALUE IF NOT EXISTS 'slack'")
    op.add_column('clients', sa.Column('playbook_reviewed_at', sa.DateTime(timezone=True), nullable=True))
    op.add_column('clients', sa.Column('playbook_reminded_at', sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column('clients', 'playbook_reminded_at')
    op.drop_column('clients', 'playbook_reviewed_at')
