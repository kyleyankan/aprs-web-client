"""The helpers a plugin imports from app.plugins, and the records the plugin API hands back.
Nothing here starts the app."""

import ast
import asyncio
import dataclasses
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from app.plugins import _helpers, _types, comeback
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
from app.services import aprs, heard, packet_info, station
from scripts.fake_tnc import encode_mic_e

T0 = datetime(2026, 1, 5, 12, 0, tzinfo=UTC)
HERE = "!4903.50N/07201.75W>088/036/A=001234 Hello"


# -------------------------------------------------------------------- paths
def test_a_packet_heard_straight_from_its_sender() -> None:
    for path in ("", "WIDE1-1,WIDE2-1"):  # a path that was asked for, not used
        assert read_path("w1aw-9", path) == PathInfo(
            by_radio=True, relayed=False, heard_from="W1AW-9", direct=True, digipeaters=(), igate=None
        )


def test_a_packet_passed_on_by_digipeaters() -> None:
    assert read_path("W1AW-9", "W3DIGI-1*,WIDE2-1") == PathInfo(
        by_radio=True,
        relayed=True,
        heard_from="W3DIGI-1",
        direct=False,
        digipeaters=("W3DIGI-1",),
        igate=None,
    )
    # A tracing digipeater puts its callsign in front of the alias it used up.
    traced = read_path("W1AW-9", "W3DIGI-1,WIDE1*,WIDE2-1")
    assert (traced.heard_from, traced.relayed, traced.direct) == ("W3DIGI-1", True, False)
    assert traced.digipeaters == ("W3DIGI-1",)
    # One that left only an alias is nobody in particular.
    for path in ("WIDE1-1*", "WIDE1*,WIDE2-1"):
        alias = read_path("W1AW-9", path)
        assert alias == PathInfo(
            by_radio=True, relayed=True, heard_from=None, direct=False, digipeaters=(), igate=None
        )
    many = read_path("W1AW-9", "A1AA-1*,B1BB-1*,C1CC-1*,D1DD-1*,E1EE-1*,WIDE2*")
    assert many.digipeaters == ("A1AA-1", "B1BB-1", "C1CC-1", "D1DD-1", "E1EE-1")
    assert (many.heard_from, many.relayed, many.direct) == ("E1EE-1", True, False)


def test_a_sender_that_is_the_last_hop_of_its_own_path_is_not_heard_direct() -> None:
    # The one place the old rule of the built-in plugins (heard on a radio, and the last
    # transmitter is the sender) and this one differ: a digipeater did pass it on.
    path = "W1AW-9*,WIDE2-1"
    old = heard.route("W1AW-9", path)
    assert old.radio and old.last == "W1AW-9"
    info = read_path("W1AW-9", path)
    assert (info.heard_from, info.relayed, info.direct) == ("W1AW-9", True, False)
    assert info.digipeaters == ("W1AW-9",)


def test_a_copy_from_aprs_is() -> None:
    # Taken off the air by an iGate: a radio hop, but the receiver is the iGate.
    gated = read_path("W1AW-9", "W3DIGI-1*,WIDE2-1,qAR,N0TEST-10")
    assert gated == PathInfo(
        by_radio=True,
        relayed=True,
        heard_from="W3DIGI-1",
        direct=False,
        digipeaters=("W3DIGI-1",),
        igate="N0TEST-10",
    )
    straight = read_path("W1AW-9", "WIDE1-1,qAO,N0TEST-10")
    assert straight == PathInfo(
        by_radio=True, relayed=False, heard_from="W1AW-9", direct=True, digipeaters=(), igate="N0TEST-10"
    )
    # Sent over the internet: no radio hop at all.
    for path in ("TCPIP*,qAC,T2TEST", "qAS,T2TEST", "WIDE1-1,qAR", "TCPIP*,qAU,T2TEST"):
        assert read_path("W1AW-9", path) == PathInfo(
            by_radio=False, relayed=False, heard_from=None, direct=False, digipeaters=(), igate=None
        ), path


def test_read_path_agrees_with_what_it_wraps() -> None:
    paths = (
        "",
        "WIDE1-1,WIDE2-1",
        "W3DIGI-1*,WIDE2-1",
        "W3DIGI-1,WIDE1*,W3RELAY-2,WIDE2*",
        "W3DIGI-1*,WIDE2-1*",
        "PA2*",
        "W1AW-9*",
        "A1AA-1*,B1BB-1*,C1CC-1*,D1DD-1*,E1EE-1*,WIDE2*",
    )
    for path in paths:
        for source in ("W1AW-9", "w1aw-9"):
            info, route = read_path(source, path), heard.route(source, path)
            assert (info.by_radio, info.relayed, info.heard_from, info.igate) == (
                route.radio,
                route.relayed,
                route.last,
                route.igate,
            ), path
            assert info.direct == (route.radio and not route.relayed and route.last == "W1AW-9"), path
            assert info.digipeaters == tuple(packet_info.used_digis(path)), path
    # From APRS-IS the digipeaters are those before the q-construct; the iGate is not one.
    assert read_path("W1AW-9", "W3DIGI-1*,W3RELAY-2*,qAR,N0TEST-10").digipeaters == (
        "W3DIGI-1",
        "W3RELAY-2",
    )


# ------------------------------------------------------------------ packets
def both(
    info: str, dest: str = "APRS", path: str = "W3DIGI-1*,WIDE2-1", source: str = "W1AW-9"
) -> ParsedPacket:
    """Read a packet the plugin's way, and check every field against the app's own parser given
    the path as a list of hops without the * marks."""
    mine = parse_packet(source, dest, path, info)
    core = aprs.parse(source, dest, [h.rstrip("*") for h in path.split(",") if h], info)
    for f in dataclasses.fields(ParsedPacket):
        if f.name != "position":
            assert getattr(mine, f.name) == getattr(core, f.name), f.name
    if core.position is None:
        assert mine.position is None
    else:
        assert mine.position is not None
        for f in dataclasses.fields(Position):
            assert getattr(mine.position, f.name) == getattr(core.position, f.name), f.name
    return mine


def test_a_position() -> None:
    pkt = both(HERE)
    assert (pkt.source, pkt.dest, pkt.type, pkt.error, pkt.third_party) == (
        "W1AW-9",
        "APRS",
        "position",
        None,
        False,
    )
    pos = pkt.position
    assert pos is not None
    assert pos.lat == pytest.approx(49.058333, abs=1e-5)
    assert pos.lon == pytest.approx(-72.029167, abs=1e-5)
    assert (pos.symbol_table, pos.symbol_code) == ("/", ">")
    assert (pos.course, pos.speed_knots, pos.altitude_ft) == (88, 36, 1234)
    assert pkt.comment == "Hello"
    assert (pkt.name, pkt.addressee, pkt.text, pkt.msgno, pkt.status) == (None, None, None, None, None)
    assert pkt.weather is None and pkt.telemetry is None
    # A position that says nothing about movement or height.
    still = both("=4903.50N/07201.75W-")
    assert still.position is not None
    assert (still.position.course, still.position.speed_knots, still.position.altitude_ft) == (
        None,
        None,
        None,
    )


def test_compressed_and_mic_e_positions() -> None:
    pkt = both("=/5L!!<*e7>7P[")  # the example in the APRS specification
    pos = pkt.position
    assert pkt.type == "position" and pos is not None
    assert pos.lat == pytest.approx(49.5, abs=1e-3) and pos.lon == pytest.approx(-72.75, abs=1e-3)
    assert (pos.symbol_table, pos.symbol_code, pos.course) == ("/", ">", 88)
    assert pos.speed_knots == pytest.approx(36.2, abs=0.1)

    dest, info = encode_mic_e(33.427333, -112.129, 251, 20, "/", ">", ">Mobile")
    pkt = both(info, dest=dest)
    pos = pkt.position
    assert pkt.type == "position" and pos is not None
    assert pos.lat == pytest.approx(33.427333, abs=1e-4)
    assert pos.lon == pytest.approx(-112.129, abs=1e-4)
    assert (pos.course, pos.speed_knots, pkt.comment) == (251, 20, "Mobile")


def test_weather() -> None:
    pkt = both("_10090556c220s004g005t077r000p000P000h50b09900")
    assert pkt.type == "weather" and pkt.position is None
    assert pkt.weather is not None
    assert (pkt.weather["temp_f"], pkt.weather["humidity"], pkt.weather["pressure_mb"]) == (77, 50, 990)
    assert (pkt.weather["wind_dir"], pkt.weather["wind_mph"], pkt.weather["gust_mph"]) == (220, 4, 5)
    # A weather station that also says where it is.
    pkt = both("@092345z4903.50N/07201.75W_220/004g005t077r000p000P000h50b09900")
    assert pkt.type == "position" and pkt.position is not None and pkt.position.symbol_code == "_"
    assert pkt.weather is not None and pkt.weather["temp_f"] == 77
    assert dict(pkt.weather) == {
        "wind_dir": 220,
        "wind_mph": 4,
        "gust_mph": 5,
        "temp_f": 77,
        "rain_1h_in": 0,
        "rain_24h_in": 0,
        "rain_midnight_in": 0,
        "humidity": 50,
        "pressure_mb": 990,
    }


def test_objects_and_items() -> None:
    pkt = both(";LEADER   *092345z4903.50N/07201.75W>088/036")
    assert (pkt.type, pkt.name, pkt.source) == ("object", "LEADER", "W1AW-9")
    assert pkt.position is not None and pkt.position.course == 88
    item = both(")AID #2!4903.50N/07201.75WA")
    assert (item.type, item.name) == ("item", "AID #2") and item.position is not None


def test_messages_status_and_telemetry() -> None:
    msg = both(":N0TEST-5 :Testing{003")
    assert (msg.type, msg.addressee, msg.text, msg.msgno) == ("message", "N0TEST-5", "Testing", "003")
    assert both(":N0TEST-5 :Just text").msgno is None
    ack = both(":N0TEST-5 :ack003")
    assert (ack.type, ack.addressee, ack.msgno) == ("ack", "N0TEST-5", "003")
    assert both(":BLN3     :Net at eight").type == "bulletin"
    status = both(">On the air")
    assert (status.type, status.status) == ("status", "On the air")
    tlm = both("T#001,1,2,3,4,5,00000000")
    assert tlm.type == "telemetry" and tlm.telemetry is not None
    assert (tlm.telemetry["seq"], tlm.telemetry["analog"]) == ("001", [1, 2, 3, 4, 5])


def test_a_third_party_packet_is_the_packet_inside_it() -> None:
    pkt = both(
        "}W1AW>APRS,TCPIP,N0TEST-10*:!4903.50N/07201.75W-From the internet",
        source="N0TEST-10",
        dest="APZWEB",
    )
    assert (pkt.third_party, pkt.source, pkt.dest, pkt.type) == (True, "W1AW", "APRS", "position")
    assert pkt.position is not None and pkt.comment == "From the internet"
    broken = both("}W1AW>APRS,TCPIP,N0TEST-10*:!49", source="N0TEST-10")
    assert broken.third_party and broken.error and broken.type == "unknown"


def test_plain_text_is_no_error() -> None:
    pkt = both("hello world")
    assert (pkt.type, pkt.error, pkt.position, pkt.comment) == ("other", None, None, "")


def test_a_packet_that_cannot_be_read_has_its_error_set() -> None:
    empty = both("")
    assert (empty.type, empty.error) == ("unknown", "empty information field")
    for info in ("\r\n", "!49", "!4903.50X/07201.75W-", ":short", ";LEADER", "`x", "}no header", "=/5L"):
        pkt = both(info)
        assert pkt.type == "unknown" and pkt.error and pkt.position is None, info
    # Whatever is in the four fields, there is a result.
    for source, dest, path, info in (
        ("", "", "", "\x1c\x00"),
        ("W1AW", "S32U6T", ",,*,", "`\U0010ffff"),
        ("W1AW", "APRS", "WIDE1-1", "=/5L!!<*e7>7中["),  # a compressed speed that is no number
        ("W1AW", "中AAAAA", "qAR", "'abcdefghi"),
    ):
        pkt = parse_packet(source, dest, path, info)
        assert pkt.type == "unknown" and pkt.error and pkt.position is None, info


def test_parse_packet_does_not_raise_when_the_parser_does(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(source: str, dest: str, path: list[str], info: str) -> aprs.AprsPacket:
        raise RuntimeError("not expected")

    monkeypatch.setattr(aprs, "parse", broken)
    pkt = parse_packet("W1AW-9", "APRS", "WIDE1-1", HERE)
    assert pkt == ParsedPacket(
        source="W1AW-9",
        dest="APRS",
        type="unknown",
        error="not expected",
        third_party=False,
        position=None,
        comment="",
        name=None,
        addressee=None,
        text=None,
        msgno=None,
        status=None,
        weather=None,
        telemetry=None,
    )


def test_what_parse_packet_returns_cannot_be_changed() -> None:
    pkt = parse_packet("W1AW-9", "APRS", "", "@092345z4903.50N/07201.75W_220/004g005t077")
    assert pkt.position is not None and pkt.weather is not None
    with pytest.raises(dataclasses.FrozenInstanceError):
        pkt.type = "other"  # type: ignore[misc]
    with pytest.raises(dataclasses.FrozenInstanceError):
        pkt.position.lat = 0.0  # type: ignore[misc]
    with pytest.raises(TypeError):
        pkt.weather["temp_f"] = 0.0  # type: ignore[index]
    tlm = parse_packet("W1AW-9", "APRS", "", "T#001,1,2,3,4,5,00000000").telemetry
    assert tlm is not None
    with pytest.raises(TypeError):
        tlm["seq"] = "002"  # type: ignore[index]
    with pytest.raises(dataclasses.FrozenInstanceError):
        read_path("W1AW-9", "").direct = False  # type: ignore[misc]


async def test_the_readers_work_in_a_thread() -> None:
    args = ("W1AW-9", "APRS", "W3DIGI-1*,WIDE2-1", HERE)
    assert await asyncio.to_thread(parse_packet, *args) == parse_packet(*args)
    assert await asyncio.to_thread(read_path, "W1AW-9", args[2]) == read_path("W1AW-9", args[2])


# ------------------------------------------------------ distances and times
def test_distance_km() -> None:
    assert distance_km(0.0, 0.0, 0.0, 1.0) == pytest.approx(111.195, abs=1e-3)  # a degree at the equator
    assert distance_km(0.0, 0.0, 0.0, 180.0) == pytest.approx(20015.1, abs=0.1)  # half way round
    assert distance_km(40.0, -75.0, 40.0, -75.0) == 0
    pair = (40.0, -75.0, 41.5, -73.25)
    assert distance_km(*pair) == packet_info.haversine_km(*pair)
    assert distance_km(*pair) == pytest.approx(distance_km(41.5, -73.25, 40.0, -75.0))


def test_format_distance() -> None:
    assert KM_PER_MILE == 1.609344
    for km, miles, kilometers in (
        (0.0, "0 mi", "0 km"),
        (0.8, "0 mi", "1 km"),
        (0.81, "1 mi", "1 km"),
        (KM_PER_MILE, "1 mi", "2 km"),
        (19.3, "12 mi", "19 km"),
        (100.0, "62 mi", "100 km"),
        (1234.4, "767 mi", "1234 km"),
        (12345.6, "7671 mi", "12346 km"),
    ):
        assert format_distance(km) == miles, km
        assert format_distance(km, "mi") == miles, km
        assert format_distance(km, "km") == kilometers, km
    assert format_distance(19.3, units="km") == "19 km"
    assert format_distance(19.3, "miles") == "12 mi"  # anything but "km" is miles


def test_format_span() -> None:
    for gap, text in (
        (timedelta(seconds=-90), "0 min"),
        (timedelta(0), "0 min"),
        (timedelta(seconds=59), "0 min"),
        (timedelta(seconds=60), "1 min"),
        (timedelta(minutes=35, seconds=59), "35 min"),
        (timedelta(minutes=89), "89 min"),
        (timedelta(minutes=90), "1 h 30 min"),
        (timedelta(hours=2, minutes=4), "2 h"),
        (timedelta(hours=2, minutes=5), "2 h 5 min"),
        (timedelta(hours=3, minutes=20), "3 h 20 min"),
        (timedelta(hours=9, minutes=59), "9 h 59 min"),
        (timedelta(hours=10, minutes=20), "10 h"),
        (timedelta(hours=47, minutes=59), "47 h"),
        (timedelta(hours=48), "2 days"),
        (timedelta(days=4, hours=23), "4 days"),
        (timedelta(days=30), "30 days"),
    ):
        assert format_span(gap) == text, gap


def distance_before(km: float, units: str = "mi") -> str:
    """How the built-in plugins said a distance before the API had format_distance (in a module
    of their own, now gone)."""
    return f"{km:.0f} km" if units == "km" else f"{km / 1.609344:.0f} mi"


def span_before(gap: timedelta) -> str:
    """And how they said a stretch of time."""
    minutes = int(gap.total_seconds() // 60)
    if minutes >= 48 * 60:
        return f"{minutes // 1440} days"
    if minutes >= 90:
        hours, rest = divmod(minutes, 60)
        return f"{hours} h" if rest < 5 or hours >= 10 else f"{hours} h {rest} min"
    return f"{max(minutes, 0)} min"


def test_the_formatters_say_what_the_ones_they_replace_said() -> None:
    """Alerts and the Plugins page keep their wording: every distance and time said as before."""
    said: set[str] = set()
    for step in range(0, 60_000, 7):
        km = step / 10
        assert format_distance(km) == distance_before(km)
        assert format_distance(km, "mi") == distance_before(km, "mi")
        assert format_distance(km, "km") == distance_before(km, "km")
        said |= {format_distance(km), format_distance(km, "km")}
    # Whole miles and whole km, each one from nothing to the farthest tried.
    assert said == {f"{n} mi" for n in range(3729)} | {f"{n} km" for n in range(6001)}
    spans = []
    for seconds in range(-600, 6 * 86_400, 37):
        gap = timedelta(seconds=seconds)
        assert format_span(gap) == span_before(gap)
        spans.append(format_span(gap))
    # Each shape of the wording is among them: minutes, hours with and without minutes, days.
    assert spans[0] == "0 min" and spans[-1] == "5 days"
    assert {"89 min", "1 h 30 min", "2 h", "9 h 59 min", "10 h", "47 h", "2 days"} <= set(spans)


def test_split_message() -> None:
    assert MAX_MESSAGE_TEXT == 67 == aprs.MAX_MESSAGE_TEXT
    long = "The quick brown fox jumps over the lazy dog and keeps on running. " * 4
    texts = ("", "   ", "hello", long, "x" * 150, "a|b~c{d", "line one\nline two\ttabbed", "y" * 67, "z" * 68)
    for text in texts:
        parts = split_message(text)
        assert parts == aprs.split_text(text), text
        assert all(0 < len(part) <= MAX_MESSAGE_TEXT for part in parts), text
    assert split_message("") == []
    assert split_message("hello there") == ["hello there"]
    assert [len(part) for part in split_message("x" * 150)] == [67, 67, 16]
    assert len(split_message(long)) == 4
    assert " ".join(split_message(long)) == long.strip()  # cut between words, nothing lost


def test_parse_time() -> None:
    # What the app puts in events and what isoformat() gives: already aware.
    assert parse_time("2026-01-05T12:00:00+00:00") == T0
    assert parse_time(T0.isoformat()) == T0
    assert parse_time("2026-01-05T12:00:00Z") == T0
    # Without a time zone it is taken as UTC.
    naive = parse_time("2026-01-05T12:00:00")
    assert naive == T0 and naive is not None and naive.utcoffset() == timedelta(0)
    assert parse_time("2026-01-05 12:00:00.250") == T0 + timedelta(milliseconds=250)
    # Another zone keeps its own offset; it is the same moment.
    east = parse_time("2026-01-05T14:00:00+02:00")
    assert east == T0 and east is not None and east.utcoffset() == timedelta(hours=2)
    assert parse_time(T0) == T0  # str() of a datetime reads back
    not_times: tuple[Any, ...] = ("", "junk", "12:00", "2026-13-01T00:00:00", None, 1.5, [], {"at": "noon"})
    for junk in not_times:
        assert parse_time(junk) is None, junk


def comeback_read_before(value: Any) -> datetime | None:
    """The comeback plugin's own reading of a time, before the API had parse_time."""
    try:
        when = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return when if when.tzinfo else when.replace(tzinfo=UTC)


def test_parse_time_reads_what_the_comeback_plugin_read() -> None:
    assert comeback.parse_time is parse_time  # the plugin has no parser of its own any more
    old = comeback_read_before
    values: tuple[Any, ...] = (
        "2026-01-05T12:00:00+00:00",
        "2026-01-05T12:00:00",
        "2026-01-05T14:00:00+02:00",
        "2026-01-05",
        "2026-01-05T12:00:00Z",
        T0,
        "",
        "junk",
        None,
        7,
    )
    for value in values:
        mine, theirs = parse_time(value), old(value)
        assert mine == theirs, value
        assert (mine and mine.utcoffset()) == (theirs and theirs.utcoffset()), value


# --------------------------------------------------------------- the errors
def test_the_send_errors_are_the_apps_own() -> None:
    assert TxDisabled is station.TxDisabled
    assert AprsError is aprs.AprsError
    assert sorted(_helpers.__all__) == [
        "AprsError",
        "KM_PER_MILE",
        "MAX_MESSAGE_TEXT",
        "TxDisabled",
        "distance_km",
        "format_distance",
        "format_span",
        "parse_packet",
        "parse_time",
        "read_path",
        "split_message",
    ]


# -------------------------------------------------------------- the records
RECORDS: dict[type, dict[str, str]] = {
    Connection: {
        "id": "str",
        "name": "str",
        "radio": "bool",
        "enabled": "bool",
        "connected": "bool",
        "connected_since": "datetime | None",
        "warning": "str | None",
    },
    HeardSummary: {"packets": "int", "stations": "frozenset[str]", "direct": "frozenset[str]"},
    HeardEntry: {"call": "str", "direct": "int", "relayed": "int", "last_heard": "datetime | None"},
    LoggedPacket: {
        "id": "int",
        "ts": "datetime",
        "source": "str",
        "dest": "str",
        "path": "str",
        "info": "str",
        "via": "str",
        "duplicate": "bool",
    },
    PacketCounts: {
        "packets": "int",
        "stations": "int",
        "sent": "int",
        "by_connection": "dict[str, ConnectionCount]",
    },
    ConnectionCount: {"packets": "int", "stations": "int"},
    LogRange: {"oldest": "datetime | None", "newest": "datetime | None"},
    MessageCounts: {"received": "int", "sent": "int", "unacknowledged": "int", "unread": "int"},
    ParsedPacket: {
        "source": "str",
        "dest": "str",
        "type": "str",
        "error": "str | None",
        "third_party": "bool",
        "position": "Position | None",
        "comment": "str",
        "name": "str | None",
        "addressee": "str | None",
        "text": "str | None",
        "msgno": "str | None",
        "status": "str | None",
        "weather": "Mapping[str, float] | None",
        "telemetry": "Mapping[str, Any] | None",
    },
    Position: {
        "lat": "float",
        "lon": "float",
        "symbol_table": "str",
        "symbol_code": "str",
        "course": "int | None",
        "speed_knots": "float | None",
        "altitude_ft": "float | None",
    },
    PathInfo: {
        "by_radio": "bool",
        "relayed": "bool",
        "heard_from": "str | None",
        "direct": "bool",
        "digipeaters": "tuple[str, ...]",
        "igate": "str | None",
    },
}
SAMPLES: dict[str, Any] = {
    "str": "x",
    "bool": True,
    "int": 1,
    "float": 1.5,
    "datetime": T0,
    "frozenset[str]": frozenset({"W1AW"}),
    "tuple[str, ...]": ("W1AW",),
    "dict[str, ConnectionCount]": {"tnc1": ConnectionCount(1, 1)},
}


def test_the_records_have_the_fields_plugins_were_promised() -> None:
    made = {
        name for name, value in vars(_types).items() if dataclasses.is_dataclass(value) and name[0] != "_"
    }
    assert made == {cls.__name__ for cls in RECORDS}
    for cls, fields in RECORDS.items():
        # Names, order and types: a plugin reads these, and positions matter to whoever builds one.
        assert [(f.name, f.type) for f in dataclasses.fields(cls)] == list(fields.items()), cls.__name__


def test_the_records_cannot_be_changed() -> None:
    for cls, fields in RECORDS.items():
        values = [SAMPLES.get(kind.removesuffix(" | None")) for kind in fields.values()]
        record = cls(*values)
        assert record == cls(*values) and repr(record).startswith(cls.__name__ + "(")
        assert not hasattr(record, "__dict__")  # slots: a mistyped attribute cannot be added either
        for name in fields:
            with pytest.raises(dataclasses.FrozenInstanceError):
                setattr(record, name, None)
        with pytest.raises((AttributeError, TypeError)):
            record.extra = 1
    summary = HeardSummary(3, frozenset({"W1AW", "W3RELAY"}), frozenset({"W1AW"}))
    assert (summary.packets, len(summary.stations), len(summary.direct)) == (3, 2, 1)
    assert LogRange(None, None) == LogRange(oldest=None, newest=None)


def test_the_records_need_nothing_but_the_standard_library() -> None:
    tree = ast.parse(Path(_types.__file__).read_text())
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported |= {alias.name.split(".")[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0
            imported.add((node.module or "").split(".")[0])
    assert imported and imported <= sys.stdlib_module_names
