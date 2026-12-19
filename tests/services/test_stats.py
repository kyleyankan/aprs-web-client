from datetime import UTC, datetime, timedelta

from app.services.stats import misconfigured

T = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
WX = "_11241804c000s255g255t3276r000p000P000h22b10140wDVP"  # impossible readings


def row(pid: int, info: str, ts: datetime, count: int = 1) -> tuple[object, ...]:
    """A candidate as the stats query returns it."""
    return (
        pid,
        "NOCALL",
        "APRS",
        "WIDE1-1",
        "tnc1",
        info,
        "weather" if info.startswith("_") else "status",
        ts,
        count,
    )


def test_example_is_the_newest_stored_packet_when_times_tie() -> None:
    # The weather report (id 1) comes after the status (id 2) in the candidates, as the query
    # lists them; both share a time. The status was stored last, so it is the example.
    (e,) = misconfigured([row(2, ">EOC on Standby", T, 2), row(1, WX, T)])
    assert e["example"] == ">EOC on Standby" and e["packets"] == 2
    assert sorted(p.split(":")[0] for p in e["problems"]) == [
        "impossible weather readings",
        "placeholder callsign",
    ]


def test_example_ignores_a_clock_that_stepped_back() -> None:
    (e,) = misconfigured([row(1, WX, T), row(2, ">EOC on Standby", T - timedelta(seconds=1), 2)])
    assert e["example"] == ">EOC on Standby"
    assert e["last"] == (T - timedelta(seconds=1)).isoformat()  # the example's own time
