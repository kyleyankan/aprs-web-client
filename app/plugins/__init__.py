"""Plugins: optional add-ons that react to what the station hears and can send messages.

A plugin is a subclass of :class:`Plugin`.  The ones in this package ship with the app; others
are loaded from the ``plugins/`` folder.  See ``docs/plugins.md``.

Everything a plugin needs is imported from here: ``from app.plugins import Plugin, ...``.  The
modules behind it whose names start with ``_`` are not part of the plugin API.
"""

from typing import Final

from app.plugins._helpers import (
    KM_PER_MILE,
    MAX_MESSAGE_TEXT,
    AprsError,
    TxDisabled,
    distance_km,
    format_distance,
    format_span,
    parse_packet,
    parse_time,
    read_path,
    split_message,
)
from app.plugins._store import PluginStore, StoreError
from app.plugins._types import (
    Connection,
    ConnectionCount,
    HeardEntry,
    HeardSummary,
    LoggedPacket,
    LogRange,
    MessageCounts,
    PacketCounts,
    ParsedPacket,
    PathInfo,
    Position,
)
from app.plugins.base import Plugin, PluginContext, PluginError

# (major, minor) of the plugin API.  Within a major, things are only added.
API_VERSION: Final[tuple[int, int]] = (2, 0)

__all__ = [
    "API_VERSION",
    "KM_PER_MILE",
    "MAX_MESSAGE_TEXT",
    "AprsError",
    "Connection",
    "ConnectionCount",
    "HeardEntry",
    "HeardSummary",
    "LogRange",
    "LoggedPacket",
    "MessageCounts",
    "PacketCounts",
    "ParsedPacket",
    "PathInfo",
    "Plugin",
    "PluginContext",
    "PluginError",
    "PluginStore",
    "Position",
    "StoreError",
    "TxDisabled",
    "distance_km",
    "format_distance",
    "format_span",
    "parse_packet",
    "parse_time",
    "read_path",
    "split_message",
]
