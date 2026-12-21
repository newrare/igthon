"""add basket_guard_stop to position

Revision ID: c6d7e8f9a0b1
Revises: b4c5d6e7f8a9
Create Date: 2026-12-03

Stop level frozen when the ``basketguard`` limiter decides "stop" for a basket
leg: the level is computed once, at the judgement, and only that level is ever
sent again. NULL for every other decision.
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "c6d7e8f9a0b1"
down_revision: str | None = "b4c5d6e7f8a9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "position",
        sa.Column("basket_guard_stop", sa.Numeric(12, 5), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("position", "basket_guard_stop")
