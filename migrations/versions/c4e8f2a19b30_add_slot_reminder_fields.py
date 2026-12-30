"""add reminder tracking columns to slots

Revision ID: c4e8f2a19b30
Revises: a7c3e91f4b20
Create Date: 2026-12-30 07:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c4e8f2a19b30"
down_revision: str | Sequence[str] | None = "a7c3e91f4b20"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        "slots",
        sa.Column("booked_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "slots",
        sa.Column("reminder_24h_sent_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "slots",
        sa.Column("reminder_2h_sent_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column("slots", "reminder_2h_sent_at")
    op.drop_column("slots", "reminder_24h_sent_at")
    op.drop_column("slots", "booked_at")
