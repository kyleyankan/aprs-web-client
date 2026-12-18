"""The hand-written migrations against the models.

Tests run on SQLite, where the tables come from the models (create_all), and production runs on
PostgreSQL, where they come from alembic: a revision that disagrees with its model would pass
every other test and fail when the container starts.  This covers the plugin_data table.
"""

import io
from pathlib import Path
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql.base import PGDialect
from sqlalchemy.schema import CreateTable

from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from app.models import Base, PluginData

ALEMBIC = Path(__file__).resolve().parents[1] / "alembic"
HEAD = "b8f3d16c4e07"
BEFORE = "a6d2f08b47c1"


def revision(rev: str) -> Any:
    """The module of one revision file."""
    script = ScriptDirectory(str(ALEMBIC)).get_revision(rev)
    assert script is not None
    return script.module


def plain(kind: sa.types.TypeEngine[Any]) -> sa.types.TypeEngine[Any]:
    """The column type under one of the app's own (UTCDateTime is a DateTime)."""
    return kind.impl_instance if isinstance(kind, sa.types.TypeDecorator) else kind


def model_table() -> sa.Table:
    table = PluginData.__table__
    assert isinstance(table, sa.Table)
    return table


def test_plugin_data_revision_builds_the_table_the_model_describes() -> None:
    table = model_table()
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        with Operations.context(MigrationContext.configure(conn)):
            revision(HEAD).upgrade()
        look = sa.inspect(conn)
        assert look.get_table_names() == ["plugin_data"]  # this revision makes nothing else

        built = {c["name"]: c for c in look.get_columns("plugin_data")}
        assert list(built) == [c.name for c in table.columns] == ["id", "plugin", "key", "value", "updated"]
        for column in table.columns:
            want, got = plain(column.type), built[column.name]["type"]
            assert type(want) in (sa.Integer, sa.String, sa.Text, sa.DateTime), column.name
            assert isinstance(got, type(want)), (column.name, got, want)
            assert getattr(got, "length", None) == getattr(want, "length", None), column.name
            assert built[column.name]["nullable"] == column.nullable, column.name
        lengths = {name: getattr(c["type"], "length", None) for name, c in built.items()}
        assert lengths == {"id": None, "plugin": 32, "key": 64, "value": None, "updated": None}
        assert not any(c["nullable"] for c in built.values())

        assert look.get_pk_constraint("plugin_data")["constrained_columns"] == ["id"]
        assert [c.name for c in table.primary_key.columns] == ["id"]

        wanted = [
            (c.name, [col.name for col in c.columns])
            for c in table.constraints
            if isinstance(c, sa.UniqueConstraint)
        ]
        unique = [(u["name"], u["column_names"]) for u in look.get_unique_constraints("plugin_data")]
        assert unique == wanted == [("uq_plugin_data", ["plugin", "key"])]
        assert look.get_indexes("plugin_data") == [] and not table.indexes
        assert look.get_foreign_keys("plugin_data") == [] and not table.foreign_keys
    engine.dispose()


def test_plugin_data_revision_is_the_models_table_on_postgresql() -> None:
    """SQLite cannot show everything (a time zone on a column, say), so compare the statement the
    revision would send PostgreSQL with the one the model gives.  No database is involved."""
    dialect = PGDialect()
    out = io.StringIO()
    context = MigrationContext.configure(dialect=dialect, opts={"as_sql": True, "output_buffer": out})
    with Operations.context(context):
        revision(HEAD).upgrade()
    sent = " ".join(out.getvalue().split()).rstrip(";").strip()
    model = " ".join(str(CreateTable(model_table()).compile(dialect=dialect)).split())
    assert sent == model
    for part in (
        "id SERIAL NOT NULL",
        "plugin VARCHAR(32) NOT NULL",
        "key VARCHAR(64) NOT NULL",
        "value TEXT NOT NULL",
        "updated TIMESTAMP WITH TIME ZONE NOT NULL",
        "PRIMARY KEY (id)",
        "CONSTRAINT uq_plugin_data UNIQUE (plugin, key)",
    ):
        assert part in sent, part


def test_plugin_data_downgrade_drops_the_table() -> None:
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
        module = revision(HEAD)
        module.upgrade()
        assert sa.inspect(conn).get_table_names() == ["plugin_data"]
        module.downgrade()
        assert sa.inspect(conn).get_table_names() == []
    engine.dispose()


def test_the_model_is_in_the_metadata_alembic_and_the_tests_build_from() -> None:
    assert Base.metadata.tables["plugin_data"] is model_table()


def test_revisions_are_one_chain_that_ends_at_plugin_data() -> None:
    scripts = ScriptDirectory(str(ALEMBIC))
    assert scripts.get_heads() == [HEAD]
    assert revision(HEAD).down_revision == BEFORE
    assert len(scripts.get_bases()) == 1

    files = sorted(p.name for p in (ALEMBIC / "versions").glob("*.py"))
    chain = list(scripts.walk_revisions())  # newest first
    assert len(chain) == len(files)  # every file is on the chain
    assert chain[0].revision == HEAD and chain[1].revision == BEFORE
    assert chain[-1].down_revision is None
    for newer, older in zip(chain, chain[1:], strict=False):
        assert newer.down_revision == older.revision  # one parent each: no branch, no merge
    for script in chain:
        assert Path(script.path).name.startswith(f"{script.revision}_")
