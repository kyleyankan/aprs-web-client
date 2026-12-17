"""What the unusual-packets plugin counts as unusual.  (How it runs inside the app is tested with
the other station-watching plugins, in test_station_watch.py.)"""

from datetime import UTC, datetime, timedelta

from app.plugins.unusual import CHECKS, Detector, Finding

T0 = datetime(2026, 1, 5, 12, 0, tzinfo=UTC)
HOME = (40.0, -75.0)
HERE = "!4007.40N/07525.93W-Test"


def at(lat: str, rest: str = "-") -> str:
    """A position report at this latitude, on the home meridian."""
    return f"!{lat}/07500.00W{rest}"


def look(
    det: Detector, source: str, info: str, path: str = "", *, minutes: float = 0, radio: bool = True
) -> list[Finding]:
    return det.inspect(T0 + timedelta(minutes=minutes), source, "APRS", path, info, radio=radio)


def said(found: list[Finding]) -> list[str]:
    return [f"{f.who} {f.text}" for f in found]


def test_an_ordinary_packet_is_not_unusual() -> None:
    det = Detector(mycall="N0TEST-5", home=HOME)
    for path in ("", "WIDE1-1,WIDE2-1", "W3DIGI-1*,WIDE1*,WIDE2-1", "PA2-2", "WIDE2-2"):
        assert look(det, "W1AW-9", HERE, path) == []
    for info in (
        ">On the air",
        ":N0TEST-5 :hello{1",
        "<IGATE,MSG_CNT=1,LOC_CNT=2",
        "T#001,1,2,3,4,5,00000000",
    ):
        assert look(det, "W1AW-9", info) == []
    # Our own packets and a callsign damaged on the air are nobody's oddity.
    assert look(det, "N0TEST-5", HERE, "WIDE7-7") == []
    assert look(det, "W1\x08W", HERE, "WIDE7-7") == []


def test_paths() -> None:
    det = Detector()
    assert said(look(det, "W1AW", HERE, "WIDE7-7")) == [
        "W1AW asks for 7 hops (WIDE7-7); 2 is the usual limit"
    ]
    # Used up on the way here, it still shows what was asked for.
    assert said(look(det, "W1AW", HERE, "W3DIGI-1*,WIDE3*")) == [
        "W1AW asks for 3 hops (WIDE3-3); 2 is the usual limit"
    ]
    assert said(look(det, "W2AW", HERE, "WIDE2-6")) == ["W2AW uses a path that is not valid (WIDE2-6)"]
    assert said(look(det, "W3AW", HERE, "RELAY,WIDE")) == [
        "W3AW uses a path that went out of use long ago (RELAY)"
    ]
    many = "A1AA-1*,B1BB-1*,C1CC-1*,D1DD-1*,E1EE-1*,WIDE2*"
    assert said(look(det, "W4AW", HERE, many)) == [
        "W4AW was repeated 5 times before it got here (A1AA-1, B1BB-1, C1CC-1, D1DD-1, E1EE-1)"
    ]
    # From APRS-IS only the radio part of the path is judged, not the route through the internet.
    assert [f.key for f in look(det, "W5AW", HERE, "WIDE7-7,qAR,W3IGT", radio=False)] == ["path:long"]
    assert look(det, "W6AW", HERE, "WIDE2-1,qAR,W3IGT", radio=False) == []


def test_rare_kinds_of_packet() -> None:
    det = Detector()
    assert said(look(det, "W1AW", "$ULTW0000000001AF")) == [
        'W1AW sent raw GPS or weather-station data, rarely heard: "$ULTW0000000001AF"'
    ]
    assert [f.key for f in look(det, "W2AW", "?APRS?")] == ["type:?"]
    # Plain text may be the tail of a damaged packet: it counts the second time in a day.
    assert look(det, "W3AW", "LARKFIELD ARC") == []
    assert said(look(det, "W3AW", "LARKFIELD ARC", minutes=30)) == [
        'W3AW sends text that is not an APRS packet of any kind: "LARKFIELD ARC"'
    ]
    assert look(det, "W4AW", "one") == [] and look(det, "W4AW", "two", minutes=25 * 60) == []


def test_packets_that_cannot_be_read() -> None:
    det = Detector()
    bad = "!4102.66n/07522.60Wr on the ridge"
    assert look(det, "W1AW", bad) == [] and look(det, "W1AW", bad, minutes=10) == []
    assert said(look(det, "W1AW", bad, minutes=20)) == [
        "W1AW keeps sending packets that cannot be read (invalid uncompressed position): "
        '"!4102.66n/07522.60Wr on the ridge"'
    ]
    for minutes in (0, 1):
        assert look(det, "W2AW", "\r", minutes=minutes) == []
    assert said(look(det, "W2AW", "", minutes=2)) == ["W2AW keeps sending packets with nothing in them"]
    # Damage shows as odd characters; it is not taken for a rare kind of packet.
    for minutes in (0, 1):
        assert look(det, "W3AW", "À0<2244z4006.02N", minutes=minutes) == []
    assert [f.key for f in look(det, "W3AW", "À0<2244z4006.02N", minutes=2)] == ["broken"]


def test_positions() -> None:
    det = Detector(home=HOME)
    # 0°, 0° is a GPS with no fix. It is common and no news: going there and back is no jump,
    # and it is not a station heard from the far side of the world.
    assert look(det, "W1AW", at("4000.00N")) == []
    assert look(det, "W1AW", "!0000.00N/00000.00E>", minutes=1) == []
    assert look(det, "W1AW", at("4000.10N"), minutes=2) == []

    det = Detector()
    assert look(det, "W2AW", at("4000.00N")) == []
    assert said(look(det, "W2AW", at("4200.00N"), minutes=10)) == [
        "W2AW jumped 138 mi in 10 min: a bad position, or two stations using one callsign"
    ]
    # An hour on, the same distance is a drive on a fast road no longer; nor is a short hop.
    assert look(det, "W3AW", at("4000.00N")) == [] and look(det, "W3AW", at("4200.00N"), minutes=60) == []
    assert look(det, "W4AW", at("4000.00N")) == [] and look(det, "W4AW", at("4010.00N"), minutes=1) == []


def test_flying() -> None:
    det = Detector()
    assert said(look(det, "W1AW-11", HERE[:19] + "O090/030/A=045000Balloon")) == [
        "W1AW-11 is at 45,000 ft and moving at 35 mph: a balloon or an aircraft"
    ]
    assert said(look(det, "W2AW", HERE[:19] + "'090/200")) == [
        "W2AW is moving at 230 mph: a balloon or an aircraft"
    ]
    assert look(det, "W3AW", HERE[:19] + ">090/060/A=001200") == []  # a car on a hill
    assert look(det, "W4AW", HERE[:19] + "_090/200g210t050") == []  # weather: that is the wind
    assert look(det, "W5AW", HERE[:19] + "'090/999") == []  # no aircraft: a damaged packet
    metric = Detector(units="km", altitude_ft=3000)
    assert said(look(metric, "W1AW-11", HERE[:19] + "O090/030/A=010000")) == [
        "W1AW-11 is at 3,048 m and moving at 56 km/h: a balloon or an aircraft"
    ]


def test_heard_directly_from_farther_than_before() -> None:
    det = Detector(home=HOME)
    assert look(det, "W1AW", at("4030.00N")) == []  # 35 mi: the first there is, so nothing to beat
    assert look(det, "W2AW", at("4035.00N")) == []  # farther, but no distance to speak of
    assert said(look(det, "W3AW", at("4100.00N"))) == [
        "W3AW was heard directly from 69 mi away, farther than any other station in the last 7 days "
        "(W2AW at 40 mi)"
    ]
    assert look(det, "W4AW", at("4103.00N")) == []  # not by enough to be worth a word
    # A station that drifts away is held against the others, not against itself.
    assert look(det, "W5AW-11", at("4102.00N")) == []
    assert [f.key for f in look(det, "W5AW-11", at("4112.00N"), minutes=5)] == ["far"]
    # Through a digipeater, or from APRS-IS, is not "directly".
    assert look(det, "W6AW", at("4300.00N"), "W3DIGI-1*,WIDE2-1") == []
    assert look(det, "W7AW", at("4300.00N"), "qAR,W3IGT", radio=False) == []
    # The record is of the last days only.
    later = T0 + timedelta(days=8)
    assert det.farthest(later) == (0.0, "")
    assert det.inspect(later, "W8AW", "APRS", "", at("4100.00N")) == []
    assert Detector().inspect(T0, "W3AW", "APRS", "", at("4100.00N")) == []  # no position of our own


def test_a_burst_of_packets() -> None:
    det = Detector(burst=5)
    for i in range(4):
        assert look(det, "W1AW", f">status {i}", minutes=i) == []
    assert said(look(det, "W1AW", ">status 4", minutes=4)) == ["W1AW sent 5 packets in 10 min"]
    # Spread out, or brought in from the internet by an iGate, it is no burst.
    for i in range(8):
        assert look(det, "W2AW", f">status {i}", minutes=i * 3) == []
        assert look(det, "W3AW", "}W9XYZ>APRS,TCPIP,W3AW*:>hello", minutes=i) == []
        assert look(det, "W4AW", f">status {i}", minutes=i, radio=False) == []


def test_it_is_news_once_until_the_station_has_stopped_for_days() -> None:
    det = Detector(days=7)
    first = look(det, "W1AW", HERE, "WIDE7-7")
    assert det.news(first, T0) == first
    for day in (1, 5, 11):  # it never stops for a week, so it is never news again
        when = T0 + timedelta(days=day)
        assert det.news(det.inspect(when, "W1AW", "APRS", "WIDE7-7", HERE), when) == []
    # Another station doing the same, and the first one doing something else, are news.
    assert len(det.news(look(det, "W2AW", HERE, "WIDE7-7"), T0)) == 1
    assert len(det.news(look(det, "W1AW", HERE, "RELAY"), T0)) == 1
    when = T0 + timedelta(days=19)  # more than a week after the last time
    assert len(det.news(det.inspect(when, "W1AW", "APRS", "WIDE7-7", HERE), when)) == 1


def test_checks_can_be_left_out_and_memory_is_tidied() -> None:
    det = Detector(skip=frozenset({"path", "flying"}))
    assert det.on == [c for c in CHECKS if c not in ("path", "flying")]
    assert look(det, "W1AW", HERE[:19] + "O090/030/A=045000", "WIDE7-7") == []
    det = Detector(home=HOME)
    det.news(look(det, "W1AW", at("4030.00N"), "WIDE7-7"), T0)
    look(det, "W1AW", "\r")
    assert det.seen and det.fix and det.unreadable and det.recent and det.far_by_day
    det.forget(T0 + timedelta(days=30))
    assert not (det.seen or det.fix or det.unreadable or det.recent or det.far_by_day)
