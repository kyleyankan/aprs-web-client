"""The page Prometheus scrapes: its text format, and the counts kept in memory."""

from prometheus_client.parser import text_string_to_metric_families

from app.services.metrics import PACKET_TYPES, Family, Metrics, render


def samples(text: str) -> dict[tuple[str, frozenset[tuple[str, str]]], float]:
    """Read the page with Prometheus's own parser: (name, labels) -> value."""
    return {
        (s.name, frozenset(s.labels.items())): s.value
        for family in text_string_to_metric_families(text)
        for s in family.samples
    }


def test_render_writes_the_prometheus_text_format() -> None:
    text = render(
        [
            Family("aprs_things_total", "counter", "Things counted.").add(3, conn="tnc1", name="VHF"),
            Family("aprs_level", "gauge", "A level.\nOn two lines, with a \\ in it.")
            .add(1.5)
            .add(2, part="b"),
            Family("aprs_empty", "gauge", "Nothing to say."),
        ]
    )
    assert text == (
        "# HELP aprs_things_total Things counted.\n"
        "# TYPE aprs_things_total counter\n"
        'aprs_things_total{conn="tnc1",name="VHF"} 3\n'
        "# HELP aprs_level A level.\\nOn two lines, with a \\\\ in it.\n"
        "# TYPE aprs_level gauge\n"
        "aprs_level 1.5\n"
        'aprs_level{part="b"} 2\n'
    )
    families = {f.name: f for f in text_string_to_metric_families(text)}
    assert families["aprs_things"].type == "counter" and families["aprs_level"].type == "gauge"
    assert families["aprs_level"].documentation == "A level.\nOn two lines, with a \\ in it."


def test_render_escapes_label_values_and_leaves_out_empty_ones() -> None:
    awkward = 'Shack "A"\\roof\nline two'
    text = render([Family("aprs_up", "gauge", "Up.").add(1, name=awkward, band="", kind="kiss")])
    assert samples(text) == {("aprs_up", frozenset({("name", awkward), ("kind", "kiss")})): 1.0}
    assert "band" not in text


def test_render_writes_numbers_prometheus_can_read() -> None:
    values = [0, 7, 1796436362.2767918, 0.1, 1e21, float("inf"), float("-inf")]
    family = Family("aprs_n", "gauge", "Numbers.")
    for i, v in enumerate(values):
        family.add(v, i=str(i))
    got = samples(render([family]))
    assert [got["aprs_n", frozenset({("i", str(i))})] for i in range(len(values))] == values
    assert 'aprs_n{i="0"} 0\n' in render([family])  # whole numbers are written without a point


def test_counts_add_up() -> None:
    m = Metrics()
    m.packet_received("tnc1", "position", duplicate=False, invalid=False, air_s=0.5)
    m.packet_received("tnc1", "position", duplicate=True, invalid=False, air_s=0.25)
    m.packet_received("is1", "weather", duplicate=False, invalid=True, air_s=0.0)
    m.packet_sent("tnc1", "message", 0.75)
    assert m.received == {("tnc1", "position"): 2, ("is1", "weather"): 1}
    assert m.duplicates == {"tnc1": 1} and m.invalid == {"is1": 1}
    assert m.sent == {("tnc1", "message"): 1}
    assert m.airtime == {("tnc1", "rx"): 0.75, ("tnc1", "tx"): 0.75}  # none for APRS-IS
    assert set(m.last_rx) == {"tnc1", "is1"}
    assert {"position", "weather", "message"} <= set(PACKET_TYPES)
