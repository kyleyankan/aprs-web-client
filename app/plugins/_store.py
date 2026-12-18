"""What a plugin asks the app to remember across restarts (``self.ctx.store``)."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections import deque
from collections.abc import Callable
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.db import utcnow
from app.models import PluginData

log = logging.getLogger(__name__)

MAX_KEYS = 100  # keys one plugin can keep
MAX_VALUE = 65_536  # characters of one value, as JSON
MAX_TOTAL = 1_048_576  # characters of all of one plugin's values, as JSON
# A leading underscore is not allowed: those keys are kept for the framework's own use.
_KEY = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}")
_BUSY = 60  # more saved changes than this within a minute is worth a warning ...
_WARN_EVERY = 3600.0  # ... but not more often than this (seconds)
_HINT = "store a time as .isoformat() and read it with parse_time()"


class StoreError(ValueError):
    """The store refused a key or a value; nothing was written.  The text says why."""


def _encode(key: str, value: Any) -> str:
    """The value as the JSON text that is stored.  Pure ASCII, so it can never hold a NUL."""
    try:
        text = json.dumps(value, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError, RecursionError) as exc:
        why = str(exc) or type(exc).__name__
        raise StoreError(f"The value for {key!r} cannot be stored as JSON ({why}); {_HINT}") from exc
    if len(text) > MAX_VALUE:
        raise StoreError(
            f"The value for {key!r} is {len(text):,} characters as JSON; the most is {MAX_VALUE:,}"
        )
    # JSON would write 1, 1.0, True and None as the text keys "1", "1.0", "true" and "null":
    # they would come back as something else, and two of them can become the same key.
    todo = [value]  # no loop to fear: the value was just written out in full
    while todo:
        part = todo.pop()
        if isinstance(part, dict):
            for name in part:
                if not isinstance(name, str):
                    raise StoreError(
                        f"The value for {key!r} has the dict key {name!r}, which is not text "
                        f"({type(name).__name__}); JSON keys are text, so write it as str"
                    )
            todo.extend(part.values())
        elif isinstance(part, list | tuple):
            todo.extend(part)
    return text


class PluginStore:
    """One plugin's small key/value store, kept in the database.

    Values are anything JSON can hold (a dict's keys have to be text); ``get`` hands back what a
    restart would: tuples come back as lists.  The plugin's values are read from the database
    once, the first time the store is used, and every change is committed before ``set`` or
    ``delete`` returns.  Only after a write that failed or was cancelled are they read again.
    Making a store touches nothing.
    """

    def __init__(self, plugin: str, sessions: Callable[[], async_sessionmaker[AsyncSession]]) -> None:
        self._plugin = plugin
        self._sessions = sessions
        self._lock = asyncio.Lock()  # around the first load and every write
        self._texts: dict[str, str] | None = None  # key -> stored JSON text; None until loaded
        self._clock: Callable[[], float] = time.monotonic
        self._writes: deque[float] = deque(maxlen=_BUSY + 1)  # when the latest changes were saved
        self._warned: float | None = None

    async def get(self, key: str, default: Any = None) -> Any:
        """The value stored under ``key``, or ``default``.  A new object every time, so changing
        it changes nothing stored."""
        if not isinstance(key, str):  # no such key can be stored
            return default
        text = (await self._values()).get(key)
        return default if text is None else json.loads(text)

    async def set(self, key: str, value: Any) -> None:
        """Remember ``value`` under ``key``.  Raises StoreError, writing nothing, for a bad key,
        a value that is not JSON, or one that would pass a limit.  Setting the value a key
        already has costs nothing."""
        if not isinstance(key, str) or not _KEY.fullmatch(key):
            raise StoreError(
                f"{key!r} is not a key the store takes: 1 to 64 letters, digits and _ . : - "
                "starting with a letter or a digit"
            )
        text = _encode(key, value)
        async with self._lock:
            texts = await self._loaded()
            old = texts.get(key)
            if old == text:
                return
            if old is None and len(texts) >= MAX_KEYS:
                raise StoreError(f"The store already holds {MAX_KEYS} keys, the most a plugin can keep")
            total = sum(len(t) for t in texts.values()) - len(old or "") + len(text)
            if total > MAX_TOTAL:
                raise StoreError(
                    f"With {key!r} the store would hold {total:,} characters; the most is {MAX_TOTAL:,}"
                )
            try:
                async with self._sessions()() as s:
                    row = (
                        await s.execute(
                            select(PluginData).where(PluginData.plugin == self._plugin, PluginData.key == key)
                        )
                    ).scalar_one_or_none()
                    if row is None:
                        s.add(PluginData(plugin=self._plugin, key=key, value=text, updated=utcnow()))
                    else:
                        row.value = text
                        row.updated = utcnow()
                    await s.commit()
            except BaseException:
                self._unsure()
                raise
            # Only now: the copy in memory never holds what the database does not.
            texts[key] = text
            self._wrote()

    async def delete(self, key: str) -> None:
        """Forget ``key``.  Nothing happens when it is not stored."""
        if not isinstance(key, str):  # no such key can be stored
            return
        async with self._lock:
            texts = await self._loaded()
            if key not in texts:
                return
            try:
                async with self._sessions()() as s:
                    await s.execute(
                        delete(PluginData).where(PluginData.plugin == self._plugin, PluginData.key == key)
                    )
                    await s.commit()
            except BaseException:
                self._unsure()
                raise
            del texts[key]
            self._wrote()

    async def keys(self) -> list[str]:
        """This plugin's keys, sorted."""
        return sorted(await self._values())

    async def _values(self) -> dict[str, str]:
        """The stored texts by key.  Only the first call waits for the database."""
        if self._texts is None:
            async with self._lock:
                return await self._loaded()
        return self._texts

    async def _loaded(self) -> dict[str, str]:
        """The stored texts by key, read from the database the first time.  Call with the lock
        held."""
        if self._texts is None:
            async with self._sessions()() as s:
                rows = (
                    (
                        await s.execute(
                            select(PluginData.key, PluginData.value).where(PluginData.plugin == self._plugin)
                        )
                    )
                    .tuples()
                    .all()
                )
            self._texts = {key: text for key, text in rows}
        return self._texts

    def _unsure(self) -> None:
        """A write failed or was cancelled (the plugin's task stopped, or it ran out of time)
        with the commit perhaps under way, so the change may be in the database or not.  The
        copy in memory is dropped, and the next use reads the database again."""
        self._texts = None

    def _wrote(self) -> None:
        """Count a saved change, and say so (once an hour at most) when they come too fast."""
        now = self._clock()
        self._writes.append(now)
        if len(self._writes) <= _BUSY or now - self._writes[0] >= 60:
            return
        if self._warned is not None and now - self._warned < _WARN_EVERY:
            return
        self._warned = now
        log.warning(
            "Plugin %s saved to its store more than %d times in a minute; "
            "save when something worth keeping changes, not for every packet",
            self._plugin,
            _BUSY,
        )
