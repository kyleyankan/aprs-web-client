"""plugin data: what a plugin asks the app to remember across restarts

Revision ID: b8f3d16c4e07
Revises: a6d2f08b47c1
Create Date: 2026-12-17 12:00:00

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "b8f3d16c4e07"
down_revision: str | None = "a6d2f08b47c1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "plugin_data",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("plugin", sa.String(32), nullable=False),
        sa.Column("key", sa.String(64), nullable=False),
        sa.Column("value", sa.Text(), nullable=False),
        sa.Column("updated", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("plugin", "key", name="uq_plugin_data"),
    )


def downgrade() -> None:
    op.drop_table("plugin_data")
