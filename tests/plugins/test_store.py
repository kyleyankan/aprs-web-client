"""The store a plugin keeps its memory in (app/plugins/_store.py), against a database of its own."""

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.core.db import make_engine
from app.models import Base, PluginData
from app.plugins._store import MAX_KEYS, MAX_TOTAL, MAX_VALUE, PluginStore, StoreError

BIG = "x" * (MAX_VALUE - 2)  # with its two quotes, exactly the longest value the store takes


class Db:
    """A database with the app's tables, which counts what a store does to it."""

    def __init__(self, engine: AsyncEngine) -> None:
        self.opened = 0  # sessions a store asked for
        self.commits = 0
        self.fail_commits = False
        # Awaited when a commit is in the database, before the store is told so.
        self.after_commit: Callable[[], Awaitable[None]] | None = None
        db = self

        class Session(AsyncSession):
            async def commit(self) -> None:
                if db.fail_commits:
                    raise OSError("disk full")
                await super().commit()
                db.commits += 1
                if db.after_commit is not None:
                    await db.after_commit()

        self.sm: async_sessionmaker[AsyncSession] = async_sessionmaker(
            engine, class_=Session, expire_on_commit=False
        )
        self.plain = async_sessionmaker(engine, expire_on_commit=False)  # the test's own, not counted

    def sessions(self) -> async_sessionmaker[AsyncSession]:
        self.opened += 1
        return self.sm

    def store(self, plugin: str = "demo") -> PluginStore:
        return PluginStore(plugin, self.sessions)

    async def rows(self, plugin: str = "demo") -> dict[str, str]:
        """What is really in the table for one plugin: {key: stored text}."""
        async with self.plain() as s:
            got = await s.execute(select(PluginData.key, PluginData.value).where(PluginData.plugin == plugin))
            return {key: text for key, text in got.tuples()}

    async def updated(self, key: str, plugin: str = "demo") -> datetime:
        async with self.plain() as s:
            got = await s.execute(
                select(PluginData.updated).where(PluginData.plugin == plugin, PluginData.key == key)
            )
            return got.scalar_one()


@pytest.fixture
async def db(tmp_path: Path) -> AsyncIterator[Db]:
    engine = make_engine(f"sqlite+aiosqlite:///{tmp_path / 'store.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield Db(engine)
    await engine.dispose()


async def refused(db: Db, store: PluginStore, key: Any, value: Any) -> str:
    """set() raises StoreError and leaves the database and the store's own copy alone."""
    before = (await db.rows(), db.commits, await store.keys())
    with pytest.raises(StoreError) as caught:
        await store.set(key, value)
    assert (await db.rows(), db.commits, await store.keys()) == before
    return str(caught.value)


# ------------------------------------------------------------------ values


@pytest.mark.parametrize(
    "value",
    [
        "text",
        "",
        "café ☃ \U0001f4e1",
        "nul \u0000 inside",
        0,
        -17,
        2**70,
        1.5,
        -0.0,
        1e300,
        True,
        False,
        None,
        [],
        {},
        [1, "two", 3.0, None, True],
        {"a": 1, "b": [1, 2, {"c": None}], "when": "2026-12-01T12:00:00+00:00"},
        {"W1AW": {"last": "2026-12-01T12:00:00+00:00", "seen": [1, 2, 3]}, "N0TEST-5": {}},
    ],
)
async def test_every_json_value_comes_back_as_it_went_in(db: Db, value: Any) -> None:
    store = db.store()
    await store.set("k", value)
    got = await store.get("k")
    assert got == value and type(got) is type(value)
    # ... and the same after a restart: a new store reading the database.
    again = await db.store().get("k")
    assert again == value and type(again) is type(value)


async def test_a_value_comes_back_in_the_shape_a_restart_gives_it(db: Db) -> None:
    store = db.store()
    await store.set("k", {"1": ("a", "b"), "t": (1, 2)})
    want = {"1": ["a", "b"], "t": [1, 2]}
    assert await store.get("k") == want  # tuples are lists at once
    assert await db.store().get("k") == want


async def test_none_is_a_value_and_a_missing_key_gives_the_default(db: Db) -> None:
    store = db.store()
    assert await store.get("missing") is None
    assert await store.get("missing", 5) == 5
    assert await store.get("missing", default=[]) == []
    await store.set("nothing", None)
    assert await store.get("nothing", "default") is None
    assert await store.keys() == ["nothing"]
    assert await db.rows() == {"nothing": "null"}
    # What no key could be is simply not there.
    not_keys: list[Any] = [5, None, 1.5, b"nothing", ("nothing",), ["nothing"], {"nothing": 1}, {"nothing"}]
    for key in not_keys:
        assert await store.get(key) is None and await store.get(key, "default") == "default", key


async def test_get_hands_out_a_fresh_object_every_time(db: Db) -> None:
    store = db.store()
    mine = {"calls": ["W1AW"]}
    await store.set("k", mine)
    mine["calls"].append("N0TEST")  # changing what was passed in changes nothing stored
    first = await store.get("k")
    assert first == {"calls": ["W1AW"]}
    first["calls"].append("N0TEST")
    first["more"] = 1
    second = await store.get("k")
    assert second == {"calls": ["W1AW"]}
    assert second is not first and second["calls"] is not first["calls"]


async def test_what_is_stored_is_compact_ascii_json(db: Db) -> None:
    store = db.store()
    await store.set("k", {"a": [1, 2], "b": "café \u0000"})
    text = (await db.rows())["k"]
    assert text == '{"a":[1,2],"b":"caf\\u00e9 \\u0000"}'
    assert text.isascii() and "\x00" not in text


# ------------------------------------------------------------------ keys, delete, plugins


async def test_two_plugins_do_not_see_each_others_values(db: Db) -> None:
    one, two = db.store("one"), db.store("two")
    await one.set("k", "from one")
    assert await two.get("k") is None and await two.keys() == []
    await two.set("k", "from two")
    await two.set("only_two", 2)
    assert await one.get("k") == "from one"
    assert await two.get("k") == "from two"
    assert await one.keys() == ["k"]
    assert await two.keys() == ["k", "only_two"]
    await two.delete("k")
    assert await one.get("k") == "from one"
    assert await db.rows("one") == {"k": '"from one"'}
    assert await db.rows("two") == {"only_two": "2"}
    # A store made later for either name sees only its own.
    assert await db.store("one").keys() == ["k"]
    assert await db.store("two").keys() == ["only_two"]


async def test_keys_are_sorted(db: Db) -> None:
    store = db.store()
    assert await store.keys() == []
    for key in ("b", "a", "last_sent", "Z", "0"):
        await store.set(key, 1)
    assert await store.keys() == ["0", "Z", "a", "b", "last_sent"]
    assert await db.store().keys() == ["0", "Z", "a", "b", "last_sent"]


async def test_delete(db: Db) -> None:
    store = db.store()
    await store.set("a", 1)
    await store.set("b", 2)
    await store.delete("a")
    assert await store.get("a") is None and await store.get("a", "gone") == "gone"
    assert await store.keys() == ["b"]
    assert await db.rows() == {"b": "2"}
    assert await db.store().keys() == ["b"]
    # Deleting what is not there, or what no key could be, does nothing and writes nothing.
    commits = db.commits
    await store.delete("a")
    await store.delete("never")
    await store.delete("not a key")
    not_keys: list[Any] = [5, None, b"b", ("b",), ["b"], {"b": 1}, {"b"}]
    for key in not_keys:
        await store.delete(key)
    assert db.commits == commits and await db.rows() == {"b": "2"}
    assert await store.keys() == ["b"]
    # A deleted key can be set again.
    await store.set("a", 3)
    assert await store.get("a") == 3 and await db.rows() == {"a": "3", "b": "2"}


@pytest.mark.parametrize(
    "key", ["a", "A", "0", "last_sent", "a.b:c-d_e", "W1AW-9", "vhf:packets", "x" * 64, "9" + "_" * 63]
)
async def test_keys_the_store_takes(db: Db, key: str) -> None:
    store = db.store()
    await store.set(key, key)
    assert await store.get(key) == key
    assert await db.rows() == {key: f'"{key}"'}


@pytest.mark.parametrize(
    "key",
    [
        "",
        "x" * 65,
        "has space",
        "_reserved",
        ".hidden",
        "-dash",
        ":colon",
        "tab\t",
        "line\n",
        "ok\n",
        "café",
        "a/b",
        "a|b",
        "a,b",
        "nul\u0000",
        5,
        None,
        b"bytes",
        ("a", "b"),
    ],
)
async def test_keys_the_store_refuses(db: Db, key: Any) -> None:
    store = db.store()
    await store.set("kept", 1)
    await refused(db, store, key, "value")
    assert await db.rows() == {"kept": "1"}


# ------------------------------------------------------------------ values it refuses, limits


class Thing:
    pass


@pytest.mark.parametrize(
    ("value", "named"),
    [
        (datetime(2026, 12, 1, 12, 0, tzinfo=UTC), "datetime"),
        (timedelta(minutes=5), "timedelta"),
        ({"W1AW", "N0TEST"}, "set"),
        (frozenset({"W1AW"}), "frozenset"),
        (b"bytes", "bytes"),
        (Thing(), "Thing"),
        (float("nan"), "float"),
        (float("inf"), "float"),
        (float("-inf"), "float"),
        ({"when": datetime(2026, 12, 1, tzinfo=UTC)}, "datetime"),
        ([1, [2, {"deep": {"W1AW"}}]], "set"),
        ({"readings": [1.0, float("nan")]}, "float"),
        ({("a", "b"): 1}, "tuple"),
    ],
)
async def test_values_the_store_refuses(db: Db, value: Any, named: str) -> None:
    store = db.store()
    await store.set("k", "old")
    said = await refused(db, store, "k", value)
    assert named in said and "'k'" in said
    assert ".isoformat()" in said and "parse_time()" in said
    assert await store.get("k") == "old" and await db.rows() == {"k": '"old"'}
    await refused(db, store, "new", value)  # and for a key that is not there yet


@pytest.mark.parametrize(
    ("value", "key_named", "type_named"),
    [
        ({1: "a"}, "1", "int"),
        ({1: "a", "1": "b"}, "1", "int"),  # JSON would make one key of the two
        ({None: 1}, "None", "NoneType"),
        ({True: 1}, "True", "bool"),
        ({1.5: 1}, "1.5", "float"),
        ({"calls": {"W1AW": {7: "deep"}}}, "7", "int"),
        ([1, [2, ({"fine": 1}, {3: 4})]], "3", "int"),
        ({"a": [{"b": ({}, [], {"c": {0: None}})}]}, "0", "int"),
    ],
)
async def test_a_dict_key_that_is_not_text_is_refused_however_deep(
    db: Db, value: Any, key_named: str, type_named: str
) -> None:
    store = db.store()
    await store.set("k", "old")
    said = await refused(db, store, "k", value)
    assert f"dict key {key_named}," in said and f"({type_named})" in said and "'k'" in said
    assert await store.get("k") == "old" and await db.rows() == {"k": '"old"'}
    await refused(db, store, "new", value)  # and for a key that is not there yet


async def test_text_keys_are_taken_however_deep(db: Db) -> None:
    store = db.store()
    value = {"1": [{"None": ({"true": {"": 1}},)}], "W1AW-9": {}}
    await store.set("k", value)
    assert await db.store().get("k") == {"1": [{"None": [{"true": {"": 1}}]}], "W1AW-9": {}}


async def test_a_value_that_holds_itself_is_refused(db: Db) -> None:
    store = db.store()
    loop: list[Any] = []
    loop.append(loop)
    await refused(db, store, "k", loop)
    assert await db.rows() == {}


async def test_the_longest_value(db: Db) -> None:
    store = db.store()
    await store.set("k", BIG)
    assert len((await db.rows())["k"]) == MAX_VALUE == 65_536
    assert await store.get("k") == BIG
    said = await refused(db, store, "k", BIG + "x")
    assert "65,537" in said and "65,536" in said
    await refused(db, store, "other", BIG + "x")
    await refused(db, store, "other", list(range(20_000)))  # long as JSON, whatever it is in memory
    await refused(db, store, "other", "é" * 11_000)  # six characters each once stored
    assert await store.get("k") == BIG and await store.keys() == ["k"]


async def test_at_most_100_keys(db: Db) -> None:
    store = db.store()
    for i in range(MAX_KEYS):
        await store.set(f"k{i}", i)
    assert len(await store.keys()) == 100 == len(await db.rows())
    said = await refused(db, store, "one_more", 1)
    assert "100" in said
    # Changing one that exists is still fine, and deleting one makes room.
    await store.set("k5", "changed")
    assert await store.get("k5") == "changed"
    await store.delete("k0")
    await store.set("one_more", 1)
    await refused(db, store, "and_another", 1)
    # The limit holds for a store that has just read 100 keys from the database too.
    await refused(db, db.store(), "and_another", 1)
    assert len(await db.rows()) == 100


async def test_at_most_a_million_characters_in_all(db: Db) -> None:
    store = db.store()
    for i in range(16):
        await store.set(f"k{i}", BIG)
    assert sum(len(t) for t in (await db.rows()).values()) == MAX_TOTAL == 1_048_576
    said = await refused(db, store, "more", 1)
    assert "1,048,577" in said and "1,048,576" in said
    await refused(db, db.store(), "more", 1)  # also right after reading it all from the database
    # A value may change when the total still fits, and room that is freed can be used.
    await store.set("k0", BIG[:-1] + "y")
    await refused(db, store, "k0", BIG + "x")
    await store.set("k0", "small")
    await store.set("more", BIG[:-10])
    await refused(db, store, "even_more", "x" * 10)
    # Another plugin has its own room.
    await db.store("other").set("k", BIG)
    assert await db.store("other").get("k") == BIG


# ------------------------------------------------------------------ when the database is touched


async def test_making_a_store_touches_nothing() -> None:
    def no_database() -> async_sessionmaker[AsyncSession]:
        raise AssertionError("the database was asked for")

    store = PluginStore("demo", no_database)
    assert isinstance(store, PluginStore)
    # It is asked for at the first use, and a failure then is not remembered as "loaded".
    with pytest.raises(AssertionError):
        await store.get("k")
    with pytest.raises(AssertionError):
        await store.keys()


def test_a_store_can_be_made_before_any_event_loop_runs() -> None:
    PluginStore("demo", lambda: async_sessionmaker())


async def test_values_are_read_from_the_database_once(db: Db) -> None:
    writer = db.store()
    await writer.set("a", 1)
    await writer.set("b", [2])
    store = db.store()
    db.opened = 0
    assert await store.get("a") == 1
    assert db.opened == 1
    for _ in range(5):
        assert await store.get("a") == 1
        assert await store.get("b") == [2]
        assert await store.get("missing") is None
        assert await store.keys() == ["a", "b"]
    assert db.opened == 1


async def test_setting_the_value_a_key_has_writes_nothing(db: Db) -> None:
    store = db.store()
    await store.set("k", {"low": ["vhf|packets"], "since": 5})
    assert (db.opened, db.commits) == (2, 1)  # the first load, then the write
    stamp = await db.updated("k")
    await store.set("k", {"low": ["vhf|packets"], "since": 5})
    await store.set("k", {"low": ("vhf|packets",), "since": 5})  # a tuple is stored as the same list
    await store.set("k", await store.get("k"))
    assert (db.opened, db.commits) == (2, 1)
    assert await db.updated("k") == stamp
    # The same holds for a store that only read the value from the database.
    later = db.store()
    await later.set("k", {"low": ["vhf|packets"], "since": 5})
    assert db.commits == 1 and await db.updated("k") == stamp
    # A changed value is written, and moves the time on.
    await asyncio.sleep(0.01)
    await store.set("k", {"low": [], "since": 6})
    assert db.commits == 2
    assert await db.updated("k") > stamp
    assert (await db.updated("k")).tzinfo is not None


async def test_a_change_is_in_the_database_when_set_returns(db: Db) -> None:
    store = db.store()
    await store.set("k", 1)
    assert await db.rows() == {"k": "1"}
    await store.set("k", 2)
    assert await db.rows() == {"k": "2"}  # the same row, changed
    await store.delete("k")
    assert await db.rows() == {}
    assert db.commits == 3


async def test_a_failed_commit_leaves_the_old_value(db: Db) -> None:
    store = db.store()
    await store.set("k", "old")
    await store.set("gone", 1)
    db.fail_commits = True
    with pytest.raises(OSError, match="disk full"):
        await store.set("k", "new")
    with pytest.raises(OSError, match="disk full"):
        await store.set("added", 1)
    with pytest.raises(OSError, match="disk full"):
        await store.delete("gone")
    assert await store.get("k") == "old"
    assert await store.get("added") is None
    assert await store.get("gone") == 1
    assert await store.keys() == ["gone", "k"]
    assert await db.rows() == {"k": '"old"', "gone": "1"}
    # Nothing is left half done: once the database works again, so does the store.
    db.fail_commits = False
    await store.set("k", "new")
    await store.set("added", 1)
    await store.delete("gone")
    assert await db.rows() == {"k": '"new"', "added": "1"}
    assert await db.store().get("k") == "new"


async def test_a_refused_value_does_not_make_the_store_read_again(db: Db) -> None:
    store = db.store()
    await store.set("k", 1)
    opened = db.opened
    for key, value in (("bad key", 1), ("k", {1: 2}), ("k", {"W1AW"}), ("k", BIG + "x")):
        with pytest.raises(StoreError):
            await store.set(key, value)
    assert await store.get("k") == 1 and db.opened == opened


async def lost() -> None:
    raise OSError("connection lost")


async def test_a_write_that_fails_once_it_is_in_the_database_is_seen(db: Db) -> None:
    """The answer to a commit can be lost when the commit was not: the store must not go on
    believing its own copy."""
    store = db.store()
    await store.set("a", 1)
    await store.set("gone", 1)
    db.after_commit = lost
    with pytest.raises(OSError, match="connection lost"):
        await store.set("a", 2)
    with pytest.raises(OSError, match="connection lost"):
        await store.set("b", [3])
    with pytest.raises(OSError, match="connection lost"):
        await store.delete("gone")
    db.after_commit = None
    assert await db.rows() == {"a": "2", "b": "[3]"}
    opened, commits = db.opened, db.commits
    assert await store.keys() == ["a", "b"]
    assert db.opened == opened + 1  # read from the database again, once
    assert await store.get("a") == 2 and await store.get("b") == [3] and await store.get("gone") is None
    assert db.opened == opened + 1
    # Going back to the value from before is a change, and is written.
    await store.set("a", 1)
    assert db.commits == commits + 1 and await db.rows() == {"a": "1", "b": "[3]"}
    await store.delete("b")
    assert await db.rows() == {"a": "1"} and await db.store().keys() == ["a"]


async def test_a_write_cancelled_once_it_is_in_the_database_is_seen(db: Db) -> None:
    """A plugin's handler that ran out of time, or its task being stopped, cancels the write
    wherever it is: also between the database taking it and the store hearing so."""
    store = db.store()
    await store.set("a", 1)
    await store.set("gone", 1)
    committed = asyncio.Event()

    async def hang() -> None:
        committed.set()
        await asyncio.Event().wait()

    async def cancelled_after_its_commit(write: Coroutine[Any, Any, None]) -> None:
        committed.clear()
        db.after_commit = hang
        task = asyncio.create_task(write)
        await asyncio.wait_for(committed.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        db.after_commit = None

    await cancelled_after_its_commit(store.set("b", 2))
    assert await db.rows() == {"a": "1", "gone": "1", "b": "2"}
    opened = db.opened
    assert await store.keys() == ["a", "b", "gone"]
    assert await store.get("b") == 2
    assert db.opened == opened + 1  # read from the database again, once
    await store.delete("b")  # really deleted, not taken for a key that is not there
    assert await db.rows() == {"a": "1", "gone": "1"}

    await cancelled_after_its_commit(store.set("a", 5))
    assert await db.rows() == {"a": "5", "gone": "1"}
    assert await store.get("a") == 5
    commits = db.commits
    await store.set("a", 1)  # the value from before: a change again, so it is written
    assert db.commits == commits + 1 and await db.rows() == {"a": "1", "gone": "1"}

    await cancelled_after_its_commit(store.delete("gone"))
    assert await db.rows() == {"a": "1"}
    assert await store.keys() == ["a"] and await store.get("gone", "no") == "no"
    await store.set("gone", 2)
    assert await db.rows() == {"a": "1", "gone": "2"} and await db.store().keys() == ["a", "gone"]


async def test_a_write_cancelled_before_it_is_in_the_database_is_not_there(db: Db) -> None:
    store = db.store()
    await store.set("a", 1)
    reached = asyncio.Event()
    working = db.sm

    class Stuck(AsyncSession):
        async def commit(self) -> None:
            reached.set()
            await asyncio.Event().wait()

    db.sm = async_sessionmaker(working.kw["bind"], class_=Stuck, expire_on_commit=False)
    for write in (store.set("a", 2), store.set("b", 3), store.delete("a")):
        reached.clear()
        task = asyncio.create_task(write)
        await asyncio.wait_for(reached.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    db.sm = working
    assert await db.rows() == {"a": "1"}
    assert await store.keys() == ["a"] and await store.get("a") == 1
    await store.set("b", 3)
    assert await db.rows() == {"a": "1", "b": "3"}


async def test_a_failed_first_load_is_tried_again(db: Db) -> None:
    await db.store().set("k", 1)
    working = db.sessions
    calls = 0

    def flaky() -> async_sessionmaker[AsyncSession]:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise OSError("database is starting up")
        return working()

    store = PluginStore("demo", flaky)
    with pytest.raises(OSError, match="starting up"):
        await store.get("k")
    assert await store.get("k") == 1


# ------------------------------------------------------------------ restarts and concurrency


async def test_values_survive_a_restart(db: Db) -> None:
    first = db.store("digest")
    await first.set("last_sent", "2026-12-01T07:00:00+00:00")
    await first.set("low", {"vhf|packets": "2026-12-01T06:00:00+00:00"})
    await first.set("dropped", 1)
    await first.delete("dropped")
    await first.set("last_sent", "2026-12-02T07:00:00+00:00")

    second = db.store("digest")  # as the app makes one when it starts again
    assert await second.keys() == ["last_sent", "low"]
    assert await second.get("last_sent") == "2026-12-02T07:00:00+00:00"
    assert await second.get("low") == {"vhf|packets": "2026-12-01T06:00:00+00:00"}
    assert await second.get("dropped") is None
    await second.set("low", {})
    assert await db.store("digest").get("low") == {}
    assert len(await db.rows("digest")) == 2


async def test_first_use_from_many_tasks_at_once(db: Db) -> None:
    await db.store().set("there", "before")
    db.opened = db.commits = 0
    store = db.store()
    got = await asyncio.gather(
        store.get("there"),
        store.set("a", 1),
        store.get("there"),
        store.keys(),
        store.set("b", 2),
        store.get("a"),
        store.set("a", 3),
        store.get("missing", "default"),
        store.delete("there"),
    )
    assert got[0] == "before" and got[2] == "before" and got[7] == "default"
    assert await store.keys() == ["a", "b"]
    assert await store.get("a") == 3 and await store.get("b") == 2
    assert await db.rows() == {"a": "3", "b": "2"}
    assert db.commits == 4
    assert db.opened == 5  # one load for all of them, then one session for each write


async def test_twenty_sets_of_one_new_key_at_once_leave_one_row(db: Db) -> None:
    store = db.store()
    await asyncio.gather(*(store.set("k", i) for i in range(20)))
    async with db.plain() as s:
        rows = (await s.execute(select(PluginData))).scalars().all()
    assert [(r.plugin, r.key, r.value) for r in rows] == [("demo", "k", "19")]
    assert await store.get("k") == 19
    assert db.commits == 20


async def test_two_stores_at_once_each_keep_their_own(db: Db) -> None:
    one, two = db.store("one"), db.store("two")
    await asyncio.gather(*(s.set(f"k{i}", s is one) for i in range(10) for s in (one, two)))
    assert await db.rows("one") == {f"k{i}": "true" for i in range(10)}
    assert await db.rows("two") == {f"k{i}": "false" for i in range(10)}


async def test_the_database_wins_over_a_row_changed_behind_the_store(db: Db) -> None:
    """Not something the app does (one process owns the database), but the write must still land
    on the one row rather than trip over the unique constraint."""
    store = db.store()
    assert await store.keys() == []
    async with db.plain() as s:
        s.add(PluginData(plugin="demo", key="k", value='"by hand"'))
        await s.commit()
    await store.set("k", "from the plugin")
    assert await db.rows() == {"k": '"from the plugin"'}
    async with db.plain() as s:
        await s.execute(update(PluginData).values(value='"by hand again"'))
        await s.commit()
    assert await store.get("k") == "from the plugin"  # its copy rules until a restart
    assert await db.store().get("k") == "by hand again"


# ------------------------------------------------------------------ the warning


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == "app.plugins._store"]


async def test_saving_too_often_is_warned_about_once_an_hour(
    db: Db, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING)
    store, other = db.store("busy"), db.store("calm")
    clock = Clock()
    store._clock = other._clock = clock
    n = 0

    async def write(count: int, every: float) -> None:
        nonlocal n
        for _ in range(count):
            clock.now += every
            n += 1
            await store.set("k", n)

    await write(60, 0.5)
    assert warnings(caplog) == []  # 60 in a minute is allowed
    await store.set("k", n)  # an unchanged value is no write
    await store.set("k", n)
    assert warnings(caplog) == []
    await write(1, 0.5)
    said = warnings(caplog)
    assert len(said) == 1 and "busy" in said[0] and "60" in said[0]
    await write(200, 0.5)  # it goes on, for 100 seconds more
    await other.set("k", 1)
    assert len(warnings(caplog)) == 1
    clock.now += 3500  # 3600 seconds after the first warning ...
    await write(60, 0.5)
    assert len(warnings(caplog)) == 1  # ... but those are only 60 in this minute
    await write(1, 0.5)
    assert len(warnings(caplog)) == 2
    assert all("calm" not in line for line in warnings(caplog))


async def test_steady_saving_is_not_warned_about(db: Db, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING)
    store = db.store()
    clock = Clock()
    store._clock = clock
    for i in range(150):
        clock.now += 1.0  # one a second: 60 a minute, never more
        await store.set("k", i)
    for i in range(30):  # setting and deleting both count
        clock.now += 2.0
        await store.set("flip", i)
        await store.delete("flip")
    assert warnings(caplog) == []
    for i in range(31):
        await store.set("flip", i)
        await store.delete("flip")
    assert len(warnings(caplog)) == 1
