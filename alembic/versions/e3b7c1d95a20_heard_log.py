"""heard log: what each radio hears and misses, by station and by map square

Revision ID: e3b7c1d95a20
Revises: d7e15a3c9f42
Create Date: 2026-12-04 23:50:00

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "e3b7c1d95a20"
down_revision: str | None = "d7e15a3c9f42"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "heard_stations",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("conn", sa.String(32), nullable=False),
        sa.Column("month", sa.Integer(), nullable=False),
        sa.Column("call", sa.String(16), nullable=False),
        sa.Column("direct", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("relayed", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("missed", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("first_heard", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_heard", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_missed", sa.DateTime(timezone=True), nullable=True),
        sa.Column("lat", sa.Float(), nullable=True),
        sa.Column("lon", sa.Float(), nullable=True),
        sa.Column("far_km", sa.Float(), nullable=True),
        sa.UniqueConstraint("conn", "month", "call", name="uq_heard_stations"),
    )
    op.create_table(
        "heard_cells",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("conn", sa.String(32), nullable=False),
        sa.Column("month", sa.Integer(), nullable=False),
        sa.Column("lat_i", sa.Integer(), nullable=False),
        sa.Column("lon_i", sa.Integer(), nullable=False),
        sa.Column("heard", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("missed", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("last_heard", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_call", sa.String(16), nullable=True),
        sa.UniqueConstraint("conn", "month", "lat_i", "lon_i", name="uq_heard_cells"),
    )


def downgrade() -> None:
    op.drop_table("heard_cells")
    op.drop_table("heard_stations")
