from collections.abc import Collection
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import ColumnElement, DateTime, TypeDecorator, false, or_
from sqlalchemy.engine import Dialect
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine


def utcnow() -> datetime:
    return datetime.now(UTC)


class UTCDateTime(TypeDecorator[datetime]):
    """Timezone-aware UTC datetimes on both PostgreSQL and SQLite (used in tests)."""

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: Dialect) -> Any:
        if value is None:
            return None
        if value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        value = value.astimezone(UTC)
        if dialect.name == "sqlite":
            return value.replace(tzinfo=None)
        return value

    def process_result_value(self, value: Any, dialect: Dialect) -> datetime | None:
        if value is None:
            return None
        assert isinstance(value, datetime)
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)


def via_is(column: Any, ids: Collection[str]) -> ColumnElement[bool]:
    """A condition for "one of these connections", for a column that holds connection ids
    separated by commas (``via`` on packets, messages and bulletins).  Putting it in the query
    means any row limit is applied after it, not before."""
    if not ids:
        return false()
    return or_(
        *[
            or_(
                column == i,
                column.startswith(f"{i},", autoescape=True),
                column.endswith(f",{i}", autoescape=True),
                column.contains(f",{i},", autoescape=True),
            )
            for i in sorted(ids)
        ]
    )


def make_engine(url: str) -> AsyncEngine:
    args: dict[str, Any] = {}
    if url.startswith("postgresql+asyncpg"):
        # PostgreSQL's just-in-time compiler takes about 0.2 s to start on any query it guesses
        # is expensive, which is longer than this app's queries take to run.
        args["server_settings"] = {"jit": "off"}
    return create_async_engine(url, pool_pre_ping=True, connect_args=args)


def make_sessionmaker(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False)
