import pytest

from app.services import aprs, ax25, kiss
from scripts.fake_tnc import encode_mic_e

# ------------------------------------------------------------------ KISS


def test_kiss_roundtrip_with_escapes() -> None:
    payload = bytes([0x01, kiss.FEND, 0x02, kiss.FESC, 0x03])
    framed = kiss.encode(payload)
    assert framed[0] == kiss.FEND and framed[-1] == kiss.FEND
    assert kiss.FEND not in framed[1:-1]
    assert kiss.KissDecoder().feed(framed) == [(0, payload)]


def test_kiss_decoder_split_reads_and_ports() -> None:
    dec = kiss.KissDecoder()
    data = kiss.encode(b"abc", port=0) + kiss.encode(b"xyz", port=2)
    out: list[tuple[int, bytes]] = []
    for i in range(len(data)):
        out += dec.feed(data[i : i + 1])
    assert out == [(0, b"abc"), (2, b"xyz")]


def test_kiss_ignores_non_data_commands() -> None:
    assert kiss.KissDecoder().feed(bytes([kiss.FEND, 0x01, 0x10, kiss.FEND])) == []


# ----------------------------------------------------------------- AX.25


def test_ax25_roundtrip() -> None:
    raw = ax25.encode_ui(
        ax25.Address.parse("N0CALL-9"),
        ax25.Address.parse("APZWEB"),
        [ax25.Address.parse("WIDE1-1*"), ax25.Address.parse("WIDE2-1")],
        b"!hello",
    )
    f = ax25.decode_frame(raw)
    assert str(f.source) == "N0CALL-9"
    assert str(f.dest) == "APZWEB"
    assert f.path() == ["WIDE1-1*", "WIDE2-1"]
    assert f.is_ui
    assert f.info == b"!hello"


def test_ax25_rejects_bad_calls() -> None:
    with pytest.raises(ax25.Ax25Error):
        ax25.Address.parse("TOOLONGCALL")
    with pytest.raises(ax25.Ax25Error):
        ax25.Address.parse("N0CALL-16")
    with pytest.raises(ax25.Ax25Error):
        ax25.decode_frame(b"\x00\x01")


# ------------------------------------------------------------------ APRS


def p(info: str, dest: str = "APRS") -> aprs.AprsPacket:
    return aprs.parse("N0CALL-1", dest, ["WIDE1-1*"], info)


def test_uncompressed_position_with_course_speed_altitude() -> None:
    pkt = p("!4903.50N/07201.75W>088/036/A=001234 Hello")
    assert pkt.type == "position" and not pkt.messaging
    pos = pkt.position
    assert pos is not None
    assert pos.lat == pytest.approx(49.058333, abs=1e-5)
    assert pos.lon == pytest.approx(-72.029167, abs=1e-5)
    assert (pos.symbol_table, pos.symbol_code) == ("/", ">")
    assert pos.course == 88 and pos.speed_knots == 36
    assert pos.altitude_ft == 1234
    assert pkt.comment == "Hello"


def test_timestamped_messaging_position_and_ambiguity() -> None:
    pkt = p("@092345z4903.  N/07201.  W-")
    assert pkt.type == "position" and pkt.messaging
    assert pkt.position is not None
    assert pkt.position.lat == pytest.approx(49.05, abs=1e-5)


def test_compressed_position() -> None:
    # Example from APRS 1.0.1 spec chapter 9
    pkt = p("=/5L!!<*e7>7P[")
    assert pkt.type == "position"
    pos = pkt.position
    assert pos is not None
    assert pos.lat == pytest.approx(49.5, abs=1e-3)
    assert pos.lon == pytest.approx(-72.75, abs=1e-3)
    assert pos.symbol_code == ">"
    assert pos.course == 88
    assert pos.speed_knots == pytest.approx(36.2, abs=0.1)


def test_object_and_kill() -> None:
    pkt = p(";LEADER   *092345z4903.50N/07201.75W>088/036")
    assert pkt.type == "object" and pkt.name == "LEADER" and pkt.alive
    assert pkt.position is not None and pkt.position.course == 88
    killed = p(";LEADER   _092345z4903.50N/07201.75W>")
    assert killed.type == "object" and not killed.alive


def test_item() -> None:
    pkt = p(")AID #2!4903.50N/07201.75WA")
    assert pkt.type == "item" and pkt.name == "AID #2" and pkt.alive
    assert p(")AID #2_4903.50N/07201.75WA").alive is False


def test_messages_acks_and_reply_acks() -> None:
    m = p(":WU2Z     :Testing{003")
    assert (m.type, m.addressee, m.text, m.msgno) == ("message", "WU2Z", "Testing", "003")
    nomsgno = p(":WU2Z     :Just text")
    assert nomsgno.msgno is None and nomsgno.text == "Just text"
    ack = p(":KB2ICI-14:ack003")
    assert (ack.type, ack.addressee, ack.msgno) == ("ack", "KB2ICI-14", "003")
    assert p(":KB2ICI-14:rej003").type == "rej"
    ra = p(":WU2Z     :Reply text{MM}AA")
    assert (ra.msgno, ra.reply_ack, ra.text) == ("MM", "AA", "Reply text")


def test_bulletins() -> None:
    b = p(":BLN3     :Snow expected in Tampa RSN")
    assert (b.type, b.bulletin_id, b.bulletin_group, b.text) == (
        "bulletin",
        "3",
        None,
        "Snow expected in Tampa RSN",
    )
    g = p(":BLN4WX   :Group bulletin")
    assert (g.bulletin_id, g.bulletin_group) == ("4", "WX")
    a = p(":BLNQ     :Mt St Helen digi will be QRT this weekend")
    assert a.bulletin_id == "Q"


def test_status_and_third_party() -> None:
    assert p(">Net Control Center").status == "Net Control Center"
    tp = p("}W1AW>APRS,TCPIP,N0CALL*:!4903.50N/07201.75W-From the internet")
    assert tp.third_party and tp.source == "W1AW" and tp.type == "position"


def test_mic_e_roundtrip_and_hand_decoded_frame() -> None:
    dest, info = encode_mic_e(33.427333, -112.129, 251, 20, "/", ">", ">Mobile")
    pkt = p(info, dest=dest)
    assert pkt.type == "position" and pkt.position is not None
    assert pkt.position.lat == pytest.approx(33.427333, abs=1e-4)
    assert pkt.position.lon == pytest.approx(-112.129, abs=1e-4)
    assert pkt.position.course == 251 and pkt.position.speed_knots == 20
    assert pkt.comment == "Mobile"
    # Destination S32U6T encodes 33 25.64 N (U = north), no lon offset, T = west.
    pkt2 = p('`(_fn"Oj/', dest="S32U6T")
    assert pkt2.position is not None
    assert pkt2.position.lat == pytest.approx(33 + 25.64 / 60, abs=1e-4)
    assert pkt2.position.lon < 0


@pytest.mark.parametrize(
    ("lat", "lon"), [(0.0, 0.0), (-33.9, 151.2), (64.1, -21.9), (5.5, 7.25), (-0.5, 179.99)]
)
def test_mic_e_all_longitude_ranges(lat: float, lon: float) -> None:
    dest, info = encode_mic_e(lat, lon, 0, 0, "/", "[")
    pos = p(info, dest=dest).position
    assert pos is not None
    assert pos.lat == pytest.approx(lat, abs=2e-4)
    assert pos.lon == pytest.approx(lon, abs=2e-4)


def test_garbage_is_not_fatal() -> None:
    for info in ["", "!", "!99999999999", ";short", ":bad", "`ab", "}no header"]:
        pkt = p(info)
        assert pkt.position is None


def test_a_character_far_outside_a_fields_range_is_not_fatal() -> None:
    """Whatever is received, parse() hands back a packet: the station reads every packet with
    it.  Read as numbers, these characters are too large for the arithmetic of their field."""
    high = "\u4e2d"
    for info in [
        f"=/5L!!<*e7>7{high}[",  # compressed position: the speed
        f"@092345z/5L!!<*e7>7{high}[",  # the same behind a timestamp
        f";LEADER   *092345z/5L!!<*e7>7{high}[",  # ... in an object
        f")AID #2!/5L!!<*e7>7{high}[",  # ... in an item
        f"}}W1AW>APRS,TCPIP,N0CALL-10*:=/5L!!<*e7>7{high}[",  # ... inside a third-party packet
        f"!4903.50N/07201.75W-PHG5{high}32",  # the antenna height
        f"!4903.50N/07201.75W-PHG5{chr(0x10FFFF)}32",
    ]:
        pkt = p(info)
        assert (pkt.type, pkt.position) == ("unknown", None), info
        assert pkt.error, info
    # Not at the start of the packet, where a position is only looked for: it is plain text.
    late = p(f"HELLO !/5L!!<*e7>7{high}[")
    assert (late.type, late.position, late.error) == ("other", None, None)
    # A third-party packet wrapped in itself more often than Python goes deep.
    nested = p("}W1AW>APRS,TCPIP,N0CALL-10*:" * 2000 + ">status")
    assert (nested.type, nested.position) == ("unknown", None) and nested.error
    # The same characters where they are in range are read as before.
    assert p("=/5L!!<*e7>7P[").position is not None


def test_encoders() -> None:
    assert aprs.format_lat(49.058333) == "4903.50N"
    assert aprs.format_lon(-72.029167) == "07201.75W"
    assert aprs.format_lat(-0.99999999) == "0100.00S"  # no "60.00" minutes
    assert aprs.encode_message("wu2z", "Hi | there {x}", "7") == ":WU2Z     :Hi  there x}{7"
    assert aprs.encode_ack("WU2Z", "7") == ":WU2Z     :ack7"
    assert aprs.encode_bulletin("1", "Net tonight", "wx") == ":BLN1WX   :Net tonight"
    obj = aprs.encode_object("NET", 49.058333, -72.029167, "/", "c", "Here")
    parsed = p(obj)
    assert parsed.type == "object" and parsed.name == "NET" and parsed.comment == "Here"
    assert parsed.position is not None and parsed.position.lat == pytest.approx(49.058333, abs=1e-4)
    with pytest.raises(aprs.AprsError):
        aprs.encode_bulletin("10", "x")
    with pytest.raises(aprs.AprsError):
        aprs.encode_message("WU2Z", "   ")


def test_split_text() -> None:
    long = " ".join(["word"] * 40)
    chunks = aprs.split_text(long)
    assert all(len(c) <= 67 for c in chunks)
    assert " ".join(chunks) == long
    assert aprs.split_text("x" * 140) == ["x" * 67, "x" * 67, "x" * 6]


def test_weather_with_position_and_positionless() -> None:
    pkt = p("!4903.50N/07201.75W_220/004g005t077r001p012P034h50b09900wRSW")
    assert pkt.type == "position" and pkt.comment == "wRSW"
    assert pkt.weather == {
        "wind_dir": 220, "wind_mph": 4, "gust_mph": 5, "temp_f": 77, "rain_1h_in": 0.01,
        "rain_24h_in": 0.12, "rain_midnight_in": 0.34, "humidity": 50, "pressure_mb": 990,
    }  # fmt: skip
    assert pkt.position is not None and pkt.position.course is None  # 220/004 is wind, not course
    wx = p("_10090556c220s004g005t-07r000p000P000h00b10150").weather
    assert wx is not None and wx["temp_f"] == -7 and wx["humidity"] == 100 and wx["pressure_mb"] == 1015
    # Missing sensors (dots) and broken readings are left out rather than shown.
    partial = p("!4903.50N/07201.75W_.../...g...t068").weather
    assert partial == {"temp_f": 68}
    broken = p("_11240321c000s255g255t327r000h20b10150").weather
    assert (
        broken is not None
        and "wind_mph" not in broken
        and "temp_f" not in broken
        and broken["humidity"] == 20
    )


def test_telemetry_and_definitions() -> None:
    t = p("T#005,199,000,255,073,123,01101001")
    assert t.type == "telemetry"
    assert t.telemetry == {"seq": "005", "analog": [199, 0, 255, 73, 123], "bits": "01101001"}
    d = p(":N0CALL-1 :PARM.Battery,Temp,,,,Door")
    assert d.type == "telemetry-def" and d.addressee == "N0CALL-1"
    assert d.telemetry == {"def": "PARM", "values": ["Battery", "Temp", "", "", "", "Door"]}
    assert p(":N0CALL-1 :EQNS.0,0.1,0,0,1,-40").telemetry == {
        "def": "EQNS",
        "values": ["0", "0.1", "0", "0", "1", "-40"],
    }
    assert p(":N0CALL-1 :Just a normal message").type == "message"


def test_queries_and_phg() -> None:
    q = p("?APRS?")
    assert (q.type, q.text) == ("query", "APRS")
    pkt = p("!4018.12NS07519.83W&PHG7130Souderton PA iGateDigi")
    assert pkt.position is not None and pkt.position.phg is not None
    assert pkt.position.phg["power_w"] == 49 and pkt.position.phg["height_ft"] == 20
    assert pkt.comment == "Souderton PA iGateDigi"
    assert aprs.phg_encode(50, 40, 6, 90) == "PHG7262"
    assert aprs.phg_decode("7262") == {
        "power_w": 49,
        "height_ft": 40,
        "gain_db": 6,
        "dir_deg": 90,
        "range_mi": 15.8,
    }
    assert aprs.phg_decode("x") is None


def test_multiline_polygon_from_weather_server() -> None:
    info = (
        ";WNDPHI003*241534z3948.23N\\07457.59WgHIGH WIND WATCH til Fri 01:00 NWS PHI"
        " }l0T(Y(c.u1v3v6vLoWj`^jLiCe9a3`2^2\\2M6K7(Q{HRLD0"
    )
    pkt = aprs.parse("N1ABC-15", "APRS", [], info)
    assert pkt.type == "object" and pkt.name == "WNDPHI003"
    assert pkt.comment == "HIGH WIND WATCH til Fri 01:00 NWS PHI"
    a = pkt.area
    assert a is not None and a["format"] == "multiline" and a["kind"] == "polygon"
    assert (a["color_name"], a["style"], a["seq"]) == ("green", "double", "HRLD0")
    assert len(a["points"]) == 19
    lats = [p[0] for p in a["points"]]
    lons = [p[1] for p in a["points"]]
    # The Mount Holly forecast area: southern Delaware up to northern New Jersey.
    assert 38.3 < min(lats) < 38.6 and 40.6 < max(lats) < 41.0
    assert -76.5 < min(lons) < -76.2 and -74.1 < max(lons) < -73.8


def test_multiline_round_trip_and_open_line() -> None:
    pts = [(40.0, -98.0), (40.3, -97.6), (40.1, -97.2)]
    info = aprs.encode_object("STORMLINE", 40.1, -97.6, "\\", "t", "Squall") + aprs.encode_multiline(
        40.1, -97.6, pts, closed=False, style="b", seq="AB1"
    )
    pkt = aprs.parse("N0CALL", "APRS", [], info)
    a = pkt.area
    assert a is not None and a["kind"] == "line" and a["style"] == "dashed" and a["color_name"] == "red"
    assert pkt.comment == "Squall"
    for (lat, lon), (plat, plon) in zip(pts, a["points"], strict=True):
        assert abs(lat - plat) < 0.02 and abs(lon - plon) < 0.02


def test_area_objects() -> None:
    def area(desc: str, symbol: str = "\\l") -> tuple[dict | None, str]:
        info = f";AREA     *241534z4000.00N{symbol[0]}09800.00W{symbol[1]}{desc}"
        pkt = aprs.parse("N0CALL", "APRS", [], info)
        return pkt.area, pkt.comment

    box, comment = area("410/305Flooded")
    assert box is not None and comment == "Flooded"
    assert (box["shape"], box["filled"], box["color_name"]) == ("box", False, "cyan")
    # 10^2/100 = 1 degree south, 5^2/100 = 0.25 degree east of the position.
    assert box["points"] == [[40.0, -98.0], [40.0, -97.75], [39.0, -97.75], [39.0, -98.0]]

    filled, _ = area("5101210")
    assert filled is not None and filled["shape"] == "circle" and filled["filled"]
    assert filled["color_name"] == "dark red" and len(filled["points"]) > 20

    right, _ = area("110/010{25}Corridor")
    left, comment = area("610/010Route")
    assert right is not None and left is not None
    assert right["kind"] == "line" and right["points"][1] == [39.0, -97.0] and right["corridor_mi"] == 25
    assert left["points"][1] == [39.0, -99.0] and comment == "Route"

    # Only the area symbol carries a descriptor; anywhere else it is just comment text.
    plain, comment = area("5101210Flooded", "/-")
    assert plain is None and comment == "5101210Flooded"

    assert aprs.encode_area("box", 1.0, 0.25, color=3) == "410/305"
    assert aprs.encode_area("circle", 1.0, 1.0, color=12, filled=True) == "5101210"
    assert aprs.encode_area("line", 1.0, 1.0, left=True) == "610/410"


def test_storm_data() -> None:
    info = ";IDA      *092345z2500.00N\\08500.00W@120/015/HC/150^200/0980>090&130%160Ida"
    pkt = aprs.parse("N0CALL", "APRS", [], info)
    assert pkt.position is not None and (pkt.position.course, pkt.position.speed_knots) == (120, 15.0)
    a = pkt.area
    assert a is not None and a["format"] == "storm" and pkt.comment == "Ida"
    assert a["storm"] == {
        "type": "HC", "type_name": "Hurricane", "wind_kt": 150, "gust_kt": 200, "pressure_mb": 980,
        "r_hurricane_nm": 90, "r_tropical_nm": 130, "r_gale_nm": 160,
    }  # fmt: skip
    assert [r["nm"] for r in a["rings"]] == [90, 130, 160]
    # 90 nm is 1.5 degrees of latitude: the ring reaches 26.5N.
    assert max(p[0] for p in a["rings"][0]["points"]) == 26.5
    assert a["points"] == a["rings"][2]["points"]

    # A depression with only a wind speed has no rings but is still a storm.
    td = aprs.parse("N0CALL", "APRS", [], ";TD-NINE  *092345z2500.00N\\08500.00W@300/008/TD/030")
    assert td.area is not None and td.area["storm"] == {
        "type": "TD", "type_name": "Tropical depression", "wind_kt": 30,
    }  # fmt: skip
    assert td.area["rings"] == [] and td.area["points"] == []

    # The same text on another symbol is just a comment.
    car = aprs.parse("N0CALL", "APRS", [], "!2500.00N/08500.00W>120/015/HC/150")
    assert car.area is None and car.comment == "/HC/150"

    assert aprs.encode_storm("HC", 150, 200, 980, 90, 130, 160) == "/HC/150^200/0980>090&130%160"
    assert aprs.encode_storm("TS", 45) == "/TS/045"


def test_values_that_cannot_be_stored_are_made_safe() -> None:
    # "nan" and "inf" are numbers to Python but not to JSON: they count as not a number.
    t = aprs.parse("N0CALL", "APRS", [], "T#056,nan,55,inf,-inf,1e999,00000000")
    assert t.telemetry is not None and t.telemetry["analog"] == [0.0, 55.0, 0.0, 0.0, 0.0]
    assert aprs.finite("12.5") == 12.5 and aprs.finite("NaN") == 0.0 and aprs.finite("x", -1) == -1
    wx, _ = aprs.parse_weather("090/005g010tnanr000p000P000h50b10150")
    assert wx is None or "temp_f" not in wx
    # A zero byte is replaced in place, so everything after it keeps its position.
    assert aprs.clean_text("4P\x00\x0f4T") == "4P\ufffd\x0f4T" and aprs.clean_text("plain") == "plain"
