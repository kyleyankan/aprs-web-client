"""station area shape

Revision ID: d7e15a3c9f42
Revises: 92b592451705
Create Date: 2026-11-24 16:10:00

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "d7e15a3c9f42"
down_revision: str | None = "92b592451705"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("stations", sa.Column("area", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("stations", "area")
