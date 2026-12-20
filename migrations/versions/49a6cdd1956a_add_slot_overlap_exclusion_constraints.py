"""add slot overlap exclusion constraints

Revision ID: 49a6cdd1956a
Revises: 6b4259c206d8
Create Date: 2026-12-09 06:59:15.380114

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '49a6cdd1956a'
down_revision: Union[str, Sequence[str], None] = '6b4259c206d8'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.execute("CREATE EXTENSION IF NOT EXISTS btree_gist")
    op.drop_constraint("uq_doctor_slot_time", "slots", type_="unique")
    op.create_check_constraint(
        "ck_slot_time_order", "slots", "end_time > start_time"
    )
    op.create_check_constraint(
        "ck_slot_room_number_not_empty", "slots", "btrim(room_number) <> ''"
    )
    op.create_exclude_constraint(
        "excl_slot_doctor_overlap",
        "slots",
        ("doctor_id", "="),
        (
            sa.func.tstzrange(sa.column("start_time"), sa.column("end_time"), "[)"),
            "&&",
        ),
        using="gist",
    )
    op.create_exclude_constraint(
        "excl_slot_room_overlap",
        "slots",
        (sa.func.btrim(sa.func.upper(sa.column("room_number"))), "="),
        (
            sa.func.tstzrange(sa.column("start_time"), sa.column("end_time"), "[)"),
            "&&",
        ),
        using="gist",
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_constraint("excl_slot_room_overlap", "slots")
    op.drop_constraint("excl_slot_doctor_overlap", "slots")
    op.drop_constraint("ck_slot_room_number_not_empty", "slots", type_="check")
    op.drop_constraint("ck_slot_time_order", "slots", type_="check")
    op.create_unique_constraint(
        "uq_doctor_slot_time", "slots", ["doctor_id", "start_time"]
    )
