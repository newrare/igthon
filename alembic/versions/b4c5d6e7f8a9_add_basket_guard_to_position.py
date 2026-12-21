"""add basket_guard to position

Revision ID: b4c5d6e7f8a9
Revises: 9f3a1c7e5b2d
Create Date: 2026-12-03

Decision of the ``basketguard`` limiter for a basket leg at its switch hour
(13:00): "stop", "cut", "keep" or "unknown". A leg is judged once, and the
column is what keeps that true across a restart. NULL = not judged.
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "b4c5d6e7f8a9"
down_revision: str | None = "9f3a1c7e5b2d"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "position",
        sa.Column("basket_guard", sa.String(10), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("position", "basket_guard")
