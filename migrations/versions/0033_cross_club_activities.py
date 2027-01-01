"""cross_club_activities

Revision ID: 0033
Revises: 0032
Create Date: 2027-01-01 00:00:00.000000

A conference is attended by several clubs. An activity without a club_id is
open to members of every club and managed by system admins.
"""
from typing import Sequence, Union

from alembic import op


revision: str = '0033'
down_revision: Union[str, None] = '0032'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("ALTER TABLE activities ALTER COLUMN club_id DROP NOT NULL")


def downgrade() -> None:
    # Refuses while cross-club activities exist, rather than deleting them.
    op.execute("ALTER TABLE activities ALTER COLUMN club_id SET NOT NULL")
