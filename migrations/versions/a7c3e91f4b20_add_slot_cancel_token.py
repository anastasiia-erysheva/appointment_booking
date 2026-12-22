"""add cancel_token column to slots

Revision ID: a7c3e91f4b20
Revises: 49a6cdd1956a
Create Date: 2026-12-22 06:25:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'a7c3e91f4b20'
down_revision: Union[str, Sequence[str], None] = '49a6cdd1956a'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column("slots", sa.Column("cancel_token", sa.String(), nullable=True))


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column("slots", "cancel_token")
