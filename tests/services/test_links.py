from datetime import UTC, datetime, timedelta

from app.services import links

NOW = datetime(2026, 11, 26, 12, 0, tzinfo=UTC)


def test_hops_from_a_packet_heard_on_the_radio() -> None:
    assert links.hops("A1A", "", "ME-1") == [("A1A", "ME-1")]  # heard direct
    assert links.hops("A1A", "WIDE1-1,WIDE2-1", "ME-1") == [("A1A", "ME-1")]  # path asked for, not used
    assert links.hops("A1A", "D1D*,WIDE2-1", "ME-1") == [("A1A", "D1D"), ("D1D", "ME-1")]
    # Only the last relay is starred in monitor form; the ones before it relayed too.
    assert links.hops("A1A", "D1D,D2D*", "ME-1") == [("A1A", "D1D"), ("D1D", "D2D"), ("D2D", "ME-1")]


def test_a_digipeater_that_left_only_its_alias_breaks_the_chain() -> None:
    assert links.hops("A1A", "WIDE1*,WIDE2-1", "ME-1") == []
    assert links.hops("A1A", "WIDE1*,D2D*", "ME-1") == [("D2D", "ME-1")]
    assert links.hops("A1A", "D1D,WIDE2*", "ME-1") == [("A1A", "D1D")]


def test_hops_from_a_packet_that_came_over_the_internet() -> None:
    assert links.hops("A1A", "WIDE1-1,WIDE2-1,qAR,IG1-10", "ME-1") == [("A1A", "IG1-10")]
    assert links.hops("A1A", "D1D*,WIDE2-1,qAO,D1D", "ME-1") == [
        ("A1A", "D1D")
    ]  # relay and gate are one station
    assert links.hops("A1A", "D1D*,qAR,IG1-10", None) == [("A1A", "D1D"), ("D1D", "IG1-10")]
    for path in ("TCPIP*,qAC,T2TEST", "qAS,SRV", "QTH*,TCPIP*,qAU,T2TEST", "qAR"):
        assert links.hops("A1A", path, "ME-1") == [], path


def test_links_are_counted_both_ways_and_rated() -> None:
    def row(source: str, path: str, minutes_ago: float, via: str = "tnc1", first: str = "!") -> tuple:
        return (source, path, NOW - timedelta(minutes=minutes_ago), via, first)

    rows = [row("A1A", "D1D*", m) for m in (5, 15, 25, 35, 45, 55)]  # A1A-D1D and D1D-ME, six times
    rows += [row("D1D", "", 10)]  # D1D direct to us
    rows += [row("B1B", "qAR,A1A", 600, via="is1")]  # B1B heard by A1A, long ago, via the internet
    rows += [row("A1A", "qAR,B1B", 700, via="is1")]  # and the other way
    rows += [row("C1C", "", 2, via="is1")]  # no radio receiver known: nothing
    rows += [row("X1X", "", 1, first="}")]  # third-party: ignored
    out = links.compute(
        rows,
        now=NOW,
        hours=24,
        mycall="me-1",
        radio_ids={"tnc1"},
        positions={"A1A": (40.0, -75.0), "D1D": (40.1, -75.0), "ME-1": (40.2, -75.0)},
    )
    by = {(i["a"], i["b"]): i for i in out["links"]}
    assert set(by) == {("A1A", "D1D"), ("D1D", "ME-1"), ("A1A", "B1B")}
    assert (
        out["count"] == 3 and out["unplaced"] == 1 and out["by_health"] == {"strong": 2, "fair": 1, "weak": 0}
    )

    ad = by[("A1A", "D1D")]
    assert (ad["a_to_b"], ad["b_to_a"], ad["both_ways"], ad["health"], ad["mine"]) == (
        6,
        0,
        False,
        "strong",
        False,
    )
    assert 11.0 < ad["km"] < 11.3 and (ad["a_lat"], ad["b_lat"]) == (40.0, 40.1)

    dm = by[("D1D", "ME-1")]
    assert (dm["packets"], dm["mine"], dm["health"]) == (7, True, "strong")

    ab = by[("A1A", "B1B")]  # two packets, one each way, the last ten hours ago: fair needs half the window
    assert (ab["both_ways"], ab["packets"], ab["health"]) == (True, 2, "fair")
    assert "km" not in ab  # B1B has no known position


def test_health_levels() -> None:
    day = 24 * 3600
    assert links.health(6, 60, day) == "strong"
    assert links.health(6, 4 * 3600, day) == "fair"  # plenty of packets, but none for hours
    assert links.health(2, 3600, day) == "fair"
    assert links.health(1, 60, day) == "weak"  # heard once
    assert links.health(20, 20 * 3600, day) == "weak"  # was busy, now silent
