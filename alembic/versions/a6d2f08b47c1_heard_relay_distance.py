"""heard log: how far a packet came when a digipeater passed it on

Revision ID: a6d2f08b47c1
Revises: e3b7c1d95a20
Create Date: 2026-12-07 22:10:00

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "a6d2f08b47c1"
down_revision: str | None = "e3b7c1d95a20"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("heard_stations", sa.Column("relay_far_km", sa.Float(), nullable=True))


def downgrade() -> None:
    op.drop_column("heard_stations", "relay_far_km")
