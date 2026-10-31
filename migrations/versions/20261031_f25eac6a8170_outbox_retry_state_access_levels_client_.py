"""outbox retry state, access levels, client AM

Revision ID: f25eac6a8170
Revises: 2bb5e4f18862
Create Date: 2026-10-31 13:47:48.742275

Hand-edited: add_column does not create Postgres enum types, and the FK needs a name.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = 'f25eac6a8170'
down_revision: str | None = '2bb5e4f18862'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

outbox_status = sa.Enum('pending', 'sent', 'failed', 'skipped', name='outbox_status')
access_level = sa.Enum('admin', 'am', 'member', name='access_level')
FK_NAME = 'fk_clients_account_manager_id_team_members'


def upgrade() -> None:
    bind = op.get_bind()
    outbox_status.create(bind, checkfirst=True)
    access_level.create(bind, checkfirst=True)

    op.add_column('clients', sa.Column('account_manager_id', sa.Integer(), nullable=True))
    op.create_foreign_key(FK_NAME, 'clients', 'team_members', ['account_manager_id'], ['id'])

    op.add_column('outbox', sa.Column('status', outbox_status, server_default='pending', nullable=False))
    op.add_column('outbox', sa.Column('next_attempt_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False))
    op.execute("UPDATE outbox SET status = 'sent' WHERE sent_at IS NOT NULL")
    op.drop_index(op.f('ix_outbox_sent_at'), table_name='outbox')
    op.create_index('ix_outbox_pending_due', 'outbox', ['next_attempt_at'], unique=False, postgresql_where=sa.text("status = 'pending'"))

    op.add_column('team_members', sa.Column('access_level', access_level, server_default='member', nullable=False))


def downgrade() -> None:
    op.drop_column('team_members', 'access_level')
    op.drop_index('ix_outbox_pending_due', table_name='outbox', postgresql_where=sa.text("status = 'pending'"))
    op.create_index(op.f('ix_outbox_sent_at'), 'outbox', ['sent_at'], unique=False)
    op.drop_column('outbox', 'next_attempt_at')
    op.drop_column('outbox', 'status')
    op.drop_constraint(FK_NAME, 'clients', type_='foreignkey')
    op.drop_column('clients', 'account_manager_id')

    bind = op.get_bind()
    access_level.drop(bind, checkfirst=True)
    outbox_status.drop(bind, checkfirst=True)
