from datetime import UTC, datetime, timedelta

import pytest

from app.services import heard
from app.services.heard import (
    Counts,
    Event,
    Row,
    State,
    cell_of,
    collect,
    month_of,
    note_relays,
    route,
    tally,
)

T0 = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
HERE = (40.0, -75.0)
NEAR = "!4003.00N/07500.00W-"  # 40.05, -75.0: about 5.6 km north of HERE
FAR = "!4030.00N/07500.00W-"  # 40.5, -75.0: about 55 km north
RADIOS = {"vhf": "packet", "lora": "lora"}


def row(
    sec: float,
    source: str,
    path: str,
    via: str,
    info: str = NEAR,
    dest: str = "APRS",
    ptype: str = "position",
) -> Row:
    return Row(T0 + timedelta(seconds=sec), source, dest, path, info, ptype, via)


def count(
    rows: list[Row],
    *,
    radios: dict[str, str] | None = None,
    fixed: dict[str, tuple[float, float]] | None = None,
    listening: dict[str, list[float]] | None = None,
    state: State | None = None,
    mycall: str = "N0ME-1",
    start: datetime = T0 - timedelta(minutes=1),
    end: datetime = T0 + timedelta(hours=1),
) -> Counts:
    radios = radios or RADIOS
    always = {c: [(T0 - timedelta(minutes=5)).timestamp()] for c in radios}
    return tally(
        collect(sorted(rows, key=lambda r: r.ts), set(radios)),
        start=start,
        end=end,
        radios=radios,
        mycall=mycall,
        me=HERE,
        fixed=fixed or {},
        listening=always if listening is None else listening,
        state=state or State(),
    )


MONTH = month_of(T0)


def test_route_says_who_transmitted_and_who_was_heard() -> None:
    assert route("a1aa", "") == heard.Route(("A1AA",), "A1AA", None, True)
    # Passed on by a digipeater, named or not; a path that was only asked for is not.
    assert route("A1AA", "D1DD-1*,WIDE2-1").relayed and route("A1AA", "WIDE1*,WIDE2-1").relayed
    assert not route("A1AA", "WIDE1-1,WIDE2-1").relayed and not route("A1AA", "").relayed
    assert route("A1AA", "WIDE1-1,WIDE2-1").last == "A1AA"  # a path asked for, not used
    r = route("A1AA", "D1DD-1*,WIDE2-1")
    assert (r.senders, r.last) == (("A1AA", "D1DD-1"), "D1DD-1")
    # A tracing digipeater puts its callsign in front of the alias it used up.
    r = route("A1AA", "D1DD-1,WIDE1*,D2DD-2,WIDE2*")
    assert (r.senders, r.last) == (("A1AA", "D1DD-1", "D2DD-2"), "D2DD-2")
    # One that left only an alias is nobody in particular.
    assert route("A1AA", "WIDE1*,WIDE2-1").last is None
    assert route("A1AA", "D1DD-1,WIDE1*,WIDE2*").last is None
    assert route("A1AA", "D1DD-1*,WIDE2-1*").last is None
    # A state path is an alias too, not a station called PA2.
    assert route("A1AA", "PA2*").senders == ("A1AA",)


def test_route_from_aprs_is() -> None:
    r = route("A1AA", "D1DD-1*,WIDE2-1,qAR,IG1AA-10")
    assert (r.senders, r.last, r.igate, r.radio) == (("A1AA", "D1DD-1"), "D1DD-1", "IG1AA-10", True)
    assert route("A1AA", "WIDE1-1,qAO,IG1AA-10").igate == "IG1AA-10"
    for path in ("TCPIP*,qAC,T2TEST", "qAS,SRV", "WIDE1-1,qAR", "QTH*,TCPIP*,qAU,T2TEST"):
        assert not route("A1AA", path).radio, path


def test_a_packet_heard_direct_counts_for_its_sender_and_where_it_was() -> None:
    c = count([row(0, "A1AA", "WIDE1-1", "vhf")])
    st = c.stations[("vhf", MONTH, "A1AA")]
    assert (st.direct, st.relayed, st.missed) == (1, 0, 0)
    assert st.first_heard == st.last_heard == T0 and (st.lat, st.lon) == pytest.approx((40.05, -75.0))
    assert st.far_km is not None and 5 < st.far_km < 6
    cell = c.cells[("vhf", MONTH, *cell_of(40.05, -75.0))]
    assert (cell.heard, cell.missed, cell.last_call) == (1, 0, "A1AA")
    assert not any(k[0] == "lora" for k in c.stations)  # the other radio is another band


def relays(rows: list[Row], **kw: object) -> dict[tuple[str, str], float | None]:
    c = Counts()
    opts: dict[str, object] = {"radios": set(RADIOS), "mycall": "N0ME-1", "me": HERE, "fixed": {}}
    note_relays(c, rows, **(opts | kw))  # type: ignore[arg-type]
    return {(k[0], k[2]): st.relay_far_km for k, st in c.stations.items()}


def test_a_relayed_packet_says_how_far_its_sender_was() -> None:
    far = relays([row(0, "a1aa", "D1DD-1*,WIDE2-1", "vhf", info=FAR)])
    assert far == {("vhf", "A1AA"): pytest.approx(55.6, abs=0.1)}
    # The furthest is kept, and a digipeater that left only an alias counts as well.
    both = [row(0, "A1AA", "WIDE1*,WIDE2-1", "vhf", info=FAR), row(90, "A1AA", "D1DD-1*", "vhf")]
    assert relays(both) == {("vhf", "A1AA"): pytest.approx(55.6, abs=0.1)}
    # Not relayed, not on a radio, my own packet coming back, a third-party packet: nothing.
    assert relays([row(0, "A1AA", "WIDE1-1", "vhf", info=FAR)]) == {}
    assert relays([row(0, "A1AA", "D1DD-1*,qAR,IG1AA-10", "is1", info=FAR)]) == {}
    assert relays([row(0, "N0ME-1", "D1DD-1*", "vhf", info=FAR)]) == {}
    assert relays([row(0, "A1AA", "D1DD-1*", "vhf", info="}B1BB>APRS:" + FAR)]) == {}
    # A packet without a position counts from where a station that stays put is known to be.
    status = row(0, "A1AA", "D1DD-1*", "vhf", info=">hello", ptype="status")
    assert relays([status]) == {}
    assert relays([status], fixed={"A1AA": (40.5, -75.0)}) == {("vhf", "A1AA"): pytest.approx(55.6, abs=0.1)}
    # Only the stretch of the log asked for, and nothing without a location of your own.
    assert relays([row(0, "A1AA", "D1DD-1*", "vhf")], start=T0 + timedelta(minutes=1)) == {}
    assert relays([row(0, "A1AA", "D1DD-1*", "vhf")], end=T0) == {}
    assert relays([row(0, "A1AA", "D1DD-1*", "vhf")], me=None) == {}


def test_a_relayed_packet_counts_for_the_digipeater_and_the_sender_was_missed() -> None:
    c = count([row(0, "A1AA", "D1DD-1*,WIDE2-1", "vhf", info=FAR)], fixed={"D1DD-1": (40.2, -75.0)})
    digi = c.stations[("vhf", MONTH, "D1DD-1")]
    assert (digi.direct, digi.relayed, digi.missed) == (0, 1, 0) and (digi.lat, digi.lon) == (40.2, -75.0)
    assert c.cells[("vhf", MONTH, *cell_of(40.2, -75.0))].heard == 1
    sender = c.stations[("vhf", MONTH, "A1AA")]
    assert (sender.direct, sender.missed) == (0, 1)
    assert c.cells[("vhf", MONTH, *cell_of(40.5, -75.0))].missed == 1


def test_hearing_it_direct_and_again_from_the_digipeater_is_one_packet_each() -> None:
    c = count(
        [
            row(0, "A1AA", "WIDE1-1", "vhf"),
            row(2, "A1AA", "D1DD-1*", "vhf"),
            row(3, "A1AA", "D1DD-1*,qAR,IG1AA", "is"),
        ],
        fixed={"D1DD-1": (40.2, -75.0)},
    )
    assert c.stations[("vhf", MONTH, "A1AA")].direct == 1 and c.stations[("vhf", MONTH, "A1AA")].missed == 0
    assert c.stations[("vhf", MONTH, "D1DD-1")].relayed == 1


def test_what_an_igate_heard_and_the_radio_did_not_is_missed() -> None:
    c = count(
        [row(0, "A1AA", "D1DD-1*,WIDE2-1,qAR,IG1AA-10", "is", info=FAR)], fixed={"D1DD-1": (40.2, -75.0)}
    )
    assert c.stations[("vhf", MONTH, "A1AA")].missed == 1
    assert c.stations[("vhf", MONTH, "D1DD-1")].missed == 1  # its relay was not heard either
    assert c.cells[("vhf", MONTH, *cell_of(40.5, -75.0))].missed == 1
    assert not any(k[0] == "lora" for k in c.stations)  # an ordinary packet: not the LoRa radio's to hear


def test_packets_that_never_were_on_the_air_are_nobodys_miss() -> None:
    c = count(
        [
            row(0, "A1AA", "TCPIP*,qAC,T2TEST", "is"),
            row(1, "B1BB", "qAS,SRV", "is"),
            row(2, "C1CC", "WIDE1-1,qAR,IG1AA", "is", info="}D1DD>APRS,TCPIP*:!4003.00N/07500.00W-"),
        ]
    )
    assert not c.stations and not c.cells


def test_lora_packets_are_the_lora_radios_to_miss() -> None:
    state = State()
    c = count([row(0, "L1LL-7", "WIDE1-1,qAR,LG1AA-10", "is", dest="APLRT1")], state=state)
    assert c.stations[("lora", MONTH, "L1LL-7")].missed == 1 and ("vhf", MONTH, "L1LL-7") not in c.stations
    # An iGate that passes LoRa trackers on is a LoRa iGate, whatever else it hears (Mic-E here).
    count(
        [
            row(60 * i, "L1LL-7", "qAR,LG1AA-10", "is", dest="APLRT1", info=f">{i}", ptype="status")
            for i in range(3)
        ],
        state=state,
    )
    c = count([row(0, "M1MM-9", "WIDE1-1,qAR,LG1AA-10", "is", dest="T0QPSV")], state=state)
    assert ("lora", MONTH, "M1MM-9") in c.stations and ("vhf", MONTH, "M1MM-9") not in c.stations


def test_a_station_your_radio_has_heard_is_on_that_radios_band() -> None:
    state = State()
    count([row(0, "A1AA", "", "lora")], state=state)  # an ordinary tocall, but heard on the LoRa radio
    c = count([row(600, "A1AA", "WIDE1-1,qAR,IG1AA", "is", info=FAR)], state=state)
    assert c.stations[("lora", MONTH, "A1AA")].missed == 1 and ("vhf", MONTH, "A1AA") not in c.stations


def test_nothing_is_missed_while_the_radio_was_not_listening() -> None:
    rows = [row(0, "A1AA", "WIDE1-1,qAR,IG1AA", "is")]
    silent = {"vhf": [(T0 - timedelta(hours=3)).timestamp()], "lora": []}
    assert not count(rows, listening=silent).stations
    assert count(rows, listening={"vhf": [(T0 - timedelta(hours=1)).timestamp()]}).stations


def test_a_late_copy_from_the_internet_is_not_a_second_miss() -> None:
    rows = [row(0, "A1AA", "", "vhf"), row(150, "A1AA", "WIDE1-1,qAR,IG1AA", "is")]
    c = count(rows)
    st = c.stations[("vhf", MONTH, "A1AA")]
    assert (st.direct, st.missed) == (1, 0)
    # ...but the same packet sent again later, and not heard, is.
    c = count([rows[0], row(900, "A1AA", "WIDE1-1,qAR,IG1AA", "is")])
    assert (c.stations[("vhf", MONTH, "A1AA")].direct, c.stations[("vhf", MONTH, "A1AA")].missed) == (1, 1)


def test_your_own_transmitters_are_not_missed_and_you_are_not_a_station() -> None:
    at_home = "!4000.00N/07500.00W-"
    c = count(
        [
            row(0, "N0ME", "WIDE1-1,qAR,IG1AA", "is", info=at_home),  # another radio of yours, same site
            row(10, "N0ME-1", "D1DD-1*", "vhf", info=at_home),  # your own packet, repeated back to you
            row(20, "N0ME-9", "WIDE1-1,qAR,IG1AA", "is", info=FAR),  # your car, out on the road
        ],
        fixed={"D1DD-1": (40.2, -75.0)},
    )
    assert set(c.stations) == {("vhf", MONTH, "D1DD-1"), ("vhf", MONTH, "N0ME-9")}
    assert (
        c.stations[("vhf", MONTH, "D1DD-1")].relayed == 1 and c.stations[("vhf", MONTH, "N0ME-9")].missed == 1
    )


def test_a_packet_without_a_place_is_counted_but_not_mapped() -> None:
    status = [row(0, "A1AA", "", "vhf", info=">on the air", ptype="status")]
    c = count(status)
    assert c.stations[("vhf", MONTH, "A1AA")].direct == 1 and not c.cells
    c = count(status, fixed={"A1AA": (40.05, -75.0)})  # a station that stays put is where it last said
    assert c.cells[("vhf", MONTH, *cell_of(40.05, -75.0))].heard == 1
    # Not hearing a station that has no known place says nothing about where you can hear.
    assert not count([row(0, "B1BB", "qAR,IG1AA", "is", info=">hello", ptype="status")]).stations


def test_only_transmissions_that_began_in_the_window_are_counted() -> None:
    rows = [
        row(-30, "A1AA", "", "vhf"),
        row(5, "A1AA", "WIDE1-1,qAR,IG1AA", "is"),
        row(100, "B1BB", "", "vhf"),
    ]
    c = count(rows, start=T0, end=T0 + timedelta(minutes=1))
    assert not c.stations  # A1AA began before the window, B1BB after it
    c = count(rows, start=T0 - timedelta(minutes=1), end=T0)
    assert set(c.stations) == {("vhf", MONTH, "A1AA")} and c.stations[("vhf", MONTH, "A1AA")].missed == 0


def test_collect_groups_copies_and_keeps_what_each_radio_heard() -> None:
    events = collect(
        [
            row(0, "A1AA", "", "vhf"),
            row(1, "A1AA", "D1DD-1*", "vhf"),
            row(2, "A1AA", "qAR,IG1AA", "is"),
            row(200, "A1AA", "", "vhf"),
        ],
        {"vhf"},
    )
    first, second = events
    assert (
        isinstance(first, Event) and first.heard == {"vhf": {"A1AA", "D1DD-1"}} and first.igates == {"IG1AA"}
    )
    assert first.senders == {"A1AA", "D1DD-1"} and first.position == pytest.approx((40.05, -75.0))
    assert second.repeat and not first.repeat


def test_months_and_squares() -> None:
    assert month_of(datetime(2026, 12, 31, 23, 59, tzinfo=UTC)) + 1 == month_of(
        datetime(2027, 1, 1, tzinfo=UTC)
    )
    assert cell_of(-90, -180) == (0, 0) and cell_of(90, 180) == (17999, 35999)
    assert cell_of(40.1234, -75.4567) == (13012, 10454)
    assert round(heard.bearing(40, -75, 41, -75)) == 0 and round(heard.bearing(40, -75, 40, -74)) == 90
