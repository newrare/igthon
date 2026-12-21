"""add basket_target_euro to position

Revision ID: 9f3a1c7e5b2d
Revises: a2b3c4d5e6f7
Create Date: 2026-12-01

Manual book target of the daily basket, set from the dashboard: the euro gain
the whole book must clear to be closed, in place of the automatic +1 ATR15
figure. Written on every open leg of the book so it survives a restart.
NULL = automatic target.
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "9f3a1c7e5b2d"
down_revision: str | None = "a2b3c4d5e6f7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "position",
        sa.Column("basket_target_euro", sa.Numeric(10, 3), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("position", "basket_target_euro")
