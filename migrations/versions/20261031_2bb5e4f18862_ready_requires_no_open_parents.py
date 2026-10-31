"""ready requires no open parents

Revision ID: 2bb5e4f18862
Revises: 6dd814725ca9
Create Date: 2026-10-31 13:38:28.591319

Note: Alembic autogenerate does not detect CHECK constraints; written by hand.
"""
from collections.abc import Sequence

from alembic import op

revision: str = '2bb5e4f18862'
down_revision: str | None = '6dd814725ca9'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_check_constraint(
        "ck_tasks_ready_has_no_open_parents",
        "tasks",
        "status <> 'ready' OR remaining_parents = 0",
    )


def downgrade() -> None:
    op.drop_constraint("ck_tasks_ready_has_no_open_parents", "tasks", type_="check")
