"""relabel packet sources by connection name

The previous revision tagged every existing packet as heard on the first
connection. Where a packet recorded the name of the connection that heard
it, and a connection with that name still exists, use that connection's id
instead. Then rebuild each station's heard_on from its received packets.

Revision ID: c41d7e9a2b10
Revises: 839abbb0f36b
Create Date: 2026-11-24 03:15:00

"""

import json
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "c41d7e9a2b10"
down_revision: str | None = "839abbb0f36b"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    bind = op.get_bind()
    raw = bind.execute(sa.text("SELECT value FROM app_settings WHERE key = 'cfg.tncs'")).scalar()
    try:
        tncs = json.loads(raw) if raw else []
    except ValueError:
        tncs = []
    names = [t.get("name") for t in tncs]
    for t in tncs:
        # Only unambiguous names: two connections sharing a name can't be told apart.
        if t.get("name") and t.get("id") and names.count(t["name"]) == 1:
            bind.execute(
                sa.text(
                    "UPDATE packets SET via = :id "
                    "WHERE direction = 'rx' AND tnc = :name AND (via IS NULL OR via <> :id)"
                ),
                {"id": t["id"], "name": t["name"]},
            )

    # Rebuild heard_on for stations from the packets they sent (objects and
    # items are announced by another station, so theirs are left as they are).
    rows = bind.execute(
        sa.text(
            "SELECT source, via, MAX(ts) FROM packets "
            "WHERE direction = 'rx' AND via IS NOT NULL GROUP BY source, via"
        )
    ).fetchall()
    heard: dict[str, dict[str, str]] = {}
    for source, via, ts in rows:
        stamp = ts.isoformat() if hasattr(ts, "isoformat") else str(ts)
        heard.setdefault(source, {})[via] = stamp
    stmt = sa.text(
        "UPDATE stations SET heard_on = :h WHERE name = :name AND kind = 'station' AND local = false"
    ).bindparams(sa.bindparam("h", type_=sa.JSON))
    for name, h in heard.items():
        bind.execute(stmt, {"h": h, "name": name})


def downgrade() -> None:
    # Data fix only; nothing to undo.
    pass
