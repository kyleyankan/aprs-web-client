"""End-to-end: the app talks KISS to an in-test TNC; we drive it via the HTTP API."""

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI

from app.core.config import Settings
from app.main import create_app
from app.services import aprs, ax25, kiss
from app.services.station import AprsStation
from scripts.fake_tnc import encode_mic_e


class TncStub:
    def __init__(self) -> None:
        self.received: asyncio.Queue[aprs.AprsPacket] = asyncio.Queue()
        self.writer: asyncio.StreamWriter | None = None
        self.connected = asyncio.Event()

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.writer = writer
        self.connected.set()
        dec = kiss.KissDecoder()
        while data := await reader.read(4096):
            for _, raw in dec.feed(data):
                await self.received.put(aprs.parse_frame(ax25.decode_frame(raw)))

    async def send(self, source: str, info: str, dest: str = "APRS") -> None:
        assert self.writer is not None
        raw = ax25.encode_ui(
            ax25.Address.parse(source),
            ax25.Address.parse(dest),
            [ax25.Address.parse("WIDE1-1*")],
            info.encode(),
        )
        self.writer.write(kiss.encode(raw))
        await self.writer.drain()

    async def send_path(self, source: str, info: str, path: list[str], dest: str = "APRS") -> None:
        assert self.writer is not None
        raw = ax25.encode_ui(
            ax25.Address.parse(source),
            ax25.Address.parse(dest),
            [ax25.Address.parse(p) for p in path],
            info.encode(),
        )
        self.writer.write(kiss.encode(raw))
        await self.writer.drain()

    async def next_tx(self, wait: float = 5) -> aprs.AprsPacket:
        return await asyncio.wait_for(self.received.get(), wait)


async def eventually(check: object, wait: float = 5) -> None:
    loop = asyncio.get_running_loop()
    end = loop.time() + wait
    while True:
        if await check():  # type: ignore[operator]
            return
        if loop.time() > end:
            raise AssertionError("condition not met in time")
        await asyncio.sleep(0.05)


@pytest.fixture
async def env(tmp_path: Path) -> AsyncIterator[tuple[httpx.AsyncClient, TncStub, AprsStation]]:
    stub = TncStub()
    server = await asyncio.start_server(stub.handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    settings = Settings(
        mycall="N0TEST-5",
        tnc_host="127.0.0.1",
        tnc_port=port,
        tnc_reconnect_seconds=0.2,
        database_url=f"sqlite+aiosqlite:///{tmp_path / 'test.db'}",
        message_retry_seconds=1,
        message_max_tries=2,
        tiles_dir=str(tmp_path / "tiles"),
        tile_autocache=False,
    )
    app: FastAPI = create_app(settings)
    async with app.router.lifespan_context(app):
        await asyncio.wait_for(stub.connected.wait(), 5)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield client, stub, app.state.station
    server.close()


async def test_status(env: tuple[httpx.AsyncClient, TncStub, AprsStation]) -> None:
    client, _, _ = env
    r = await client.get("/api/status")
    assert r.status_code == 200
    body = r.json()
    assert body["mycall"] == "N0TEST-5" and body["tx_enabled"] and body["tnc_connected"]
    layers = (await client.get("/api/tiles/layers")).json()
    assert {lay["id"] for lay in layers} == {"usgs-topo", "usgs-imagery", "usgs-relief"}
    assert all(lay["tiles"] == 0 and lay["areas"] == [] for lay in layers)
    cov = await client.get(
        "/api/tiles/coverage",
        params={"layer": "usgs-topo", "z": 3, "west": -80, "south": 35, "east": -70, "north": 45},
    )
    assert cov.status_code == 200 and cov.json()["tiles"] == []
    # Auto-download is off in tests, so viewing doesn't queue anything.
    viewed = await client.post(
        "/api/tiles/viewed",
        json={"layer": "usgs-topo", "west": -76, "south": 39, "east": -75, "north": 40, "zoom": 10},
    )
    assert viewed.status_code == 200 and viewed.json()["queued"] is False
    assert (await client.get("/tiles/nope/1/0/0")).status_code == 404
    est = await client.post(
        "/api/tiles/estimate",
        json={"provider": "usgs-topo", "west": -76, "south": 39, "east": -75, "north": 40, "zmax": 10},
    )
    assert est.status_code == 200 and est.json()["tiles"] > 0
    bad = await client.post(
        "/api/tiles/estimate",
        json={"provider": "usgs-topo", "west": -75, "south": 39, "east": -76, "north": 40, "zmax": 10},
    )
    assert bad.status_code == 422


async def test_heard_position_object_and_bulletin(
    env: tuple[httpx.AsyncClient, TncStub, AprsStation],
) -> None:
    client, stub, _ = env
    await stub.send("W1AW", "=4903.50N/07201.75W-Hello")
    await stub.send("W1AW", ";EVENT    *092345z4904.00N/07202.00Wc Net tonight")
    await stub.send("W1AW", ":BLN1     :Field day Saturday")

    async def ready() -> bool:
        names = {s["name"] for s in (await client.get("/api/stations")).json()}
        blns = (await client.get("/api/bulletins")).json()
        return {"W1AW", "EVENT"} <= names and len(blns) == 1

    await eventually(ready)
    st = (await client.get("/api/stations/W1AW")).json()
    assert st["comment"] == "Hello" and st["lat"] == pytest.approx(49.0583, abs=1e-3)
    ev = (await client.get("/api/stations/EVENT")).json()
    assert ev["kind"] == "object" and ev["source"] == "W1AW"
    b = (await client.get("/api/bulletins")).json()[0]
    assert (b["bln_id"], b["text"], b["local"]) == ("1", "Field day Saturday", False)
    track = (await client.get("/api/stations/W1AW/track")).json()
    assert len(track) == 1
    pkts = (await client.get("/api/packets")).json()
    assert len(pkts) == 3


async def test_incoming_message_is_acked_and_deduped(
    env: tuple[httpx.AsyncClient, TncStub, AprsStation],
) -> None:
    client, stub, _ = env
    await stub.send("W1AW", ":N0TEST-5 :Hi there{42")
    ack = await stub.next_tx()
    assert (ack.type, ack.addressee, ack.msgno, ack.source) == ("ack", "W1AW", "42", "N0TEST-5")
    # A retry/digi copy is acked again but not stored twice.
    await stub.send("W1AW", ":N0TEST-5 :Hi there{42")
    assert (await stub.next_tx()).type == "ack"
    msgs = (await client.get("/api/messages")).json()
    assert len(msgs) == 1 and msgs[0]["direction"] == "in" and not msgs[0]["read"]
    assert (await client.get("/api/messages/unread")).json() == {"unread": 1}
    await client.post("/api/messages/read", json={"peer": "W1AW"})
    assert (await client.get("/api/messages/unread")).json() == {"unread": 0}


async def test_outgoing_message_ack_flow(env: tuple[httpx.AsyncClient, TncStub, AprsStation]) -> None:
    client, stub, _ = env
    r = await client.post("/api/messages", json={"to": "w1aw", "text": "Testing 123"})
    assert r.status_code == 201
    msg = r.json()[0]
    assert msg["addressee"] == "W1AW"
    tx = await stub.next_tx()
    assert (tx.type, tx.addressee, tx.text, tx.msgno) == ("message", "W1AW", "Testing 123", msg["msgno"])
    await stub.send("W1AW", aprs.encode_ack("N0TEST-5", msg["msgno"]))

    async def acked() -> bool:
        return bool((await client.get("/api/messages")).json()[0]["status"] == "acked")

    await eventually(acked)


async def test_outgoing_message_retries_then_fails(
    env: tuple[httpx.AsyncClient, TncStub, AprsStation],
) -> None:
    client, stub, _ = env
    await client.post("/api/messages", json={"to": "W1AW", "text": "Anyone?"})
    first = await stub.next_tx()
    second = await stub.next_tx(wait=5)
    assert first.msgno == second.msgno

    async def failed() -> bool:
        return bool((await client.get("/api/messages")).json()[0]["status"] == "failed")

    await eventually(failed, wait=8)


async def test_long_message_is_split(env: tuple[httpx.AsyncClient, TncStub, AprsStation]) -> None:
    client, stub, _ = env
    r = await client.post("/api/messages", json={"to": "W1AW", "text": "word " * 30})
    assert r.status_code == 201 and len(r.json()) == 3
    expected = {m["msgno"] for m in r.json()}
    seen: set[str | None] = set()
    while seen != expected:  # retries of earlier parts may interleave
        seen.add((await stub.next_tx()).msgno)


async def test_bulletin_post_repeat_and_stop(env: tuple[httpx.AsyncClient, TncStub, AprsStation]) -> None:
    client, stub, _ = env
    r = await client.post(
        "/api/bulletins", json={"bln_id": "2", "group": "wx", "text": "Storm watch", "count": 1}
    )
    assert r.status_code == 201
    tx = await stub.next_tx()
    assert (tx.type, tx.bulletin_id, tx.bulletin_group, tx.text) == ("bulletin", "2", "WX", "Storm watch")

    async def done() -> bool:
        b = (await client.get("/api/bulletins")).json()[0]
        return bool(b["tx_count"] == 1 and not b["active"])

    await eventually(done)
    bid = (await client.get("/api/bulletins")).json()[0]["id"]
    assert (await client.delete(f"/api/bulletins/{bid}")).status_code == 204
    assert (await client.get("/api/bulletins")).json() == []


async def test_object_create_kill_delete(env: tuple[httpx.AsyncClient, TncStub, AprsStation]) -> None:
    client, stub, _ = env
    body = {
        "name": "AID-1",
        "lat": 41.5,
        "lon": -71.25,
        "symbol_table": "/",
        "symbol_code": "a",
        "comment": "First aid",
    }
    r = await client.post("/api/objects", json=body)
    assert r.status_code == 201
    obj = r.json()
    assert obj["tx_count"] == 1 and obj["last_tx"] is not None  # response reflects the send
    tx = await stub.next_tx()
    assert (tx.type, tx.name, tx.alive, tx.comment) == ("object", "AID-1", True, "First aid")
    assert tx.position is not None and tx.position.lat == pytest.approx(41.5, abs=1e-4)
    st = (await client.get("/api/stations/AID-1")).json()
    assert st["local"] and st["kind"] == "object"

    r = await client.post(f"/api/objects/{obj['id']}/kill")
    assert r.status_code == 200
    kill = await stub.next_tx()
    assert kill.type == "object" and not kill.alive

    assert (await client.delete(f"/api/objects/{obj['id']}")).status_code == 204
    assert (await client.get("/api/stations/AID-1")).status_code == 404


async def test_validation_errors(env: tuple[httpx.AsyncClient, TncStub, AprsStation]) -> None:
    client, _, _ = env
    assert (await client.post("/api/messages", json={"to": "BAD CALL!", "text": "x"})).status_code == 422
    assert (await client.post("/api/bulletins", json={"bln_id": "!!", "text": "x"})).status_code == 422
    assert (await client.post("/api/objects", json={"name": "X", "lat": 91, "lon": 0})).status_code == 422


async def test_tx_disabled_for_n0call(tmp_path: Path) -> None:
    settings = Settings(
        mycall="N0CALL",
        tnc_host="127.0.0.1",
        tnc_port=1,
        database_url=f"sqlite+aiosqlite:///{tmp_path / 't.db'}",
    )
    app = create_app(settings)
    transport = httpx.ASGITransport(app=app)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=transport, base_url="http://t") as c,
    ):
        r = await c.post("/api/messages", json={"to": "W1AW", "text": "hi"})
        assert r.status_code == 403
        assert (await c.get("/api/status")).json()["tx_enabled"] is False


async def test_static_index_served(env: tuple[httpx.AsyncClient, TncStub, AprsStation]) -> None:
    client, _, _ = env
    r = await client.get("/")
    assert r.status_code == 200 and "APRS" in r.text
    assert (await client.get("/js/map.js")).status_code == 200


async def no_tx(stub: TncStub, wait: float) -> None:
    """Assert the app transmits nothing for ``wait`` seconds."""
    with pytest.raises(TimeoutError):
        pkt = await stub.next_tx(wait=wait)
        pytest.fail(f"unexpected transmission: {pkt.info}")


async def test_tx_switch_blocks_everything_and_resumes(
    env: tuple[httpx.AsyncClient, TncStub, AprsStation],
) -> None:
    client, stub, _ = env
    # A message is in flight (first try sent, waiting for ack/retry).
    msg = (await client.post("/api/messages", json={"to": "W1AW", "text": "Hold on"})).json()[0]
    assert (await stub.next_tx()).msgno == msg["msgno"]

    r = await client.post("/api/tx", json={"enabled": False})
    assert r.status_code == 200
    assert r.json()["tx_paused"] and not r.json()["tx_enabled"] and r.json()["tx_configured"]

    # New sends are refused, incoming messages are not acked, retries hold.
    assert (await client.post("/api/messages", json={"to": "W1AW", "text": "x"})).status_code == 403
    obj = {"name": "X", "lat": 1, "lon": 1}
    assert (await client.post("/api/objects", json=obj)).status_code == 403
    assert (await client.post("/api/bulletins", json={"bln_id": "1", "text": "x"})).status_code == 403
    await stub.send("W1AW", ":N0TEST-5 :Are you there{9")
    await no_tx(stub, 2.5)
    held = next(m for m in (await client.get("/api/messages")).json() if m["id"] == msg["id"])
    assert held["status"] == "pending" and held["tries"] == 1  # no retries used up

    # Turning TX back on resumes the queued retry.
    assert (await client.post("/api/tx", json={"enabled": True})).json()["tx_enabled"]
    retry = await stub.next_tx()
    assert retry.type == "message" and retry.msgno == msg["msgno"]


async def test_tx_switch_survives_restart(tmp_path: Path) -> None:
    db = f"sqlite+aiosqlite:///{tmp_path / 'p.db'}"
    for expected_paused in (False, True):
        app = create_app(Settings(mycall="N0TEST-5", tnc_host="127.0.0.1", tnc_port=1, database_url=db))
        transport = httpx.ASGITransport(app=app)
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(transport=transport, base_url="http://t") as c,
        ):
            assert (await c.get("/api/status")).json()["tx_paused"] is expected_paused
            await c.post("/api/tx", json={"enabled": False})


async def test_stop_retries(env: tuple[httpx.AsyncClient, TncStub, AprsStation]) -> None:
    client, stub, _ = env
    msg = (await client.post("/api/messages", json={"to": "W1AW", "text": "Stop me"})).json()[0]
    await stub.next_tx()
    r = await client.post(f"/api/messages/{msg['id']}/cancel")
    assert r.status_code == 200 and r.json()["status"] == "cancelled"
    await no_tx(stub, 2.5)  # retry interval in tests is 1 s

    # A late ack still marks it delivered.
    await stub.send("W1AW", aprs.encode_ack("N0TEST-5", msg["msgno"]))

    async def acked() -> bool:
        m = (await client.get("/api/messages")).json()[0]
        return bool(m["status"] == "acked")

    await eventually(acked)
    assert (await client.post("/api/messages/999999/cancel")).status_code == 404


BEACON = {
    "beacon_enabled": True,
    "beacon_lat": 40.1234,
    "beacon_lon": -75.4321,
    "beacon_symbol_table": "/",
    "beacon_symbol_code": "-",
    "beacon_comment": "Home QTH",
    "beacon_interval_s": 1800,
}


async def test_config_get_put_validates_and_persists(
    env: tuple[httpx.AsyncClient, TncStub, AprsStation],
) -> None:
    client, _, station = env
    cfg = (await client.get("/api/config")).json()
    assert cfg["mycall"] == "N0TEST-5" and cfg["beacon_enabled"] is False
    bad = [
        {**cfg, "mycall": "TOOLONG1"},
        {**cfg, "mycall": "N1ABC-16"},
        {**cfg, "aprs_path": "WIDE1-1,NOT VALID"},
        {**cfg, "tncs": [{**cfg["tncs"][0], "port": 0}]},
        {**cfg, "tncs": [{**cfg["tncs"][0], "host": "bad host"}]},
        {**cfg, "beacon_enabled": True, "beacon_lat": None},
        {**cfg, "beacon_interval_s": 60},
    ]
    for body in bad:
        assert (await client.put("/api/config", json=body)).status_code == 422, body
    r = await client.put("/api/config", json={**cfg, "mycall": "n0test-7", "aprs_path": "wide2-1"})
    assert r.status_code == 200
    assert (r.json()["mycall"], r.json()["aprs_path"]) == ("N0TEST-7", "WIDE2-1")
    assert (await client.get("/api/status")).json()["mycall"] == "N0TEST-7"
    # Survives a reload of the stored values.
    merged = station.cfg.from_settings(station.settings).merged(
        {k: v for k, v in station.cfg.to_rows().items()}
    )
    assert merged.mycall == "N0TEST-7"


async def test_callsign_change_applies_to_transmissions(
    env: tuple[httpx.AsyncClient, TncStub, AprsStation],
) -> None:
    client, stub, _ = env
    cfg = (await client.get("/api/config")).json()
    await client.put("/api/config", json={**cfg, "mycall": "N0TEST-9", "aprs_path": ""})
    await client.post("/api/messages", json={"to": "W1AW", "text": "new call"})
    tx = await stub.next_tx()
    assert tx.source == "N0TEST-9" and tx.path == []
    # Messages to the new call are recognised and acked.
    await stub.send("W1AW", ":N0TEST-9 :hi{5")
    ack = await stub.next_tx()
    assert ack.type == "ack" and ack.source == "N0TEST-9"
    # N0CALL turns transmit off.
    await client.put("/api/config", json={**cfg, "mycall": "N0CALL"})
    assert (await client.get("/api/status")).json()["tx_enabled"] is False


async def test_beacon_on_save_and_beacon_now(env: tuple[httpx.AsyncClient, TncStub, AprsStation]) -> None:
    client, stub, _ = env
    cfg = (await client.get("/api/config")).json()
    r = await client.put("/api/config", json={**cfg, **BEACON})
    assert r.status_code == 200
    tx = await stub.next_tx()
    assert tx.type == "position" and tx.messaging and tx.source == "N0TEST-5"
    assert tx.info == "=4007.40N/07525.93W-Home QTH"
    assert tx.position is not None and tx.position.lat == pytest.approx(40.1234, abs=1e-4)

    async def on_map() -> bool:
        me = (await client.get("/api/stations/N0TEST-5")).json()
        return bool(me.get("local") and me["comment"] == "Home QTH")

    await eventually(on_map)
    state = r.json()  # the save response itself already reflects the beacon
    assert state["last_beacon"] and state["next_beacon"] > state["last_beacon"]

    # Saving unchanged beacon settings does not re-send; "beacon now" does.
    await client.put("/api/config", json=state | {"beacon_comment": "Home QTH"})
    await no_tx(stub, 2.5)
    assert (await client.post("/api/beacon")).status_code == 200
    assert (await stub.next_tx()).info == "=4007.40N/07525.93W-Home QTH"

    # TX switch holds the beacon too.
    await client.post("/api/tx", json={"enabled": False})
    assert (await client.post("/api/beacon")).status_code == 403


async def test_beacon_now_requires_location(env: tuple[httpx.AsyncClient, TncStub, AprsStation]) -> None:
    client, _, _ = env
    r = await client.post("/api/beacon")
    assert r.status_code == 403 and "location" in r.json()["detail"]


async def test_tnc_change_reconnects_live(
    env: tuple[httpx.AsyncClient, TncStub, AprsStation],
) -> None:
    client, _, station = env
    stub2 = TncStub()
    server2 = await asyncio.start_server(stub2.handle, "127.0.0.1", 0)
    port2 = server2.sockets[0].getsockname()[1]
    cfg = (await client.get("/api/config")).json()
    r = await client.put("/api/config", json={**cfg, "tncs": [{**cfg["tncs"][0], "port": port2}]})
    assert r.status_code == 200
    await asyncio.wait_for(stub2.connected.wait(), 5)

    async def up() -> bool:
        s = (await client.get("/api/status")).json()
        return bool(s["tnc_connected"] and s["tnc_port"] == port2)

    await eventually(up)
    await client.post("/api/messages", json={"to": "W1AW", "text": "via new TNC"})
    assert (await stub2.next_tx()).text == "via new TNC"
    server2.close()


async def test_tnc_connection_test_endpoint(env: tuple[httpx.AsyncClient, TncStub, AprsStation]) -> None:
    client, _, station = env
    ok = await client.post(
        "/api/config/test-tnc", json={"host": "127.0.0.1", "port": station.cfg.tncs[0].port}
    )
    assert ok.json() == {"ok": True, "error": None}
    closed = await client.post("/api/config/test-tnc", json={"host": "127.0.0.1", "port": 1})
    assert closed.json()["ok"] is False and closed.json()["error"]
    bad = await client.post("/api/config/test-tnc", json={"host": "no spaces allowed", "port": 80})
    assert bad.json()["ok"] is False


async def test_per_item_paths(env: tuple[httpx.AsyncClient, TncStub, AprsStation]) -> None:
    client, stub, _ = env
    r = await client.post("/api/messages", json={"to": "W1AW", "text": "direct please", "path": ""})
    assert r.status_code == 201 and r.json()[0]["path"] == ""
    assert (await stub.next_tx()).path == []
    await client.post("/api/messages", json={"to": "W1AW", "text": "one hop", "path": "wide1-1"})
    tx = await stub.next_tx()
    while tx.text != "one hop":  # retries of the first may interleave
        tx = await stub.next_tx()
    assert tx.path == ["WIDE1-1"]
    obj = {"name": "PATHOBJ", "lat": 40, "lon": -75, "path": "WIDE2-2"}
    assert (await client.post("/api/objects", json=obj)).json()["path"] == "WIDE2-2"
    tx = await stub.next_tx()
    while tx.type != "object":
        tx = await stub.next_tx()
    assert tx.path == ["WIDE2-2"]
    bad = await client.post("/api/messages", json={"to": "W1AW", "text": "x", "path": "NOT VALID"})
    assert bad.status_code == 422


async def test_beacon_now_with_unsaved_values(env: tuple[httpx.AsyncClient, TncStub, AprsStation]) -> None:
    client, stub, _ = env
    body = {
        "beacon_lat": 40.5,
        "beacon_lon": -75.25,
        "beacon_symbol_table": "/",
        "beacon_symbol_code": "r",
        "beacon_comment": "trial",
        "beacon_path": "WIDE1-1",
    }
    r = await client.post("/api/beacon", json=body)
    assert r.status_code == 200 and r.json()["sent"] == "=4030.00N/07515.00Wrtrial"
    tx = await stub.next_tx()
    assert tx.info == "=4030.00N/07515.00Wrtrial" and tx.path == ["WIDE1-1"]
    cfg = (await client.get("/api/config")).json()
    assert cfg["beacon_lat"] is None and cfg["beacon_enabled"] is False  # nothing was saved
    assert (await client.post("/api/beacon", json=body | {"beacon_path": "BAD PATH"})).status_code == 422


async def test_packet_detail_route_and_device(env: tuple[httpx.AsyncClient, TncStub, AprsStation]) -> None:
    client, stub, station = env
    cfg = (await client.get("/api/config")).json()
    await client.put("/api/config", json=cfg | {"beacon_lat": 40.0, "beacon_lon": -75.0})
    # A digipeater with a known position, then a station heard through it.
    await stub.send("DIGI-5", "!4010.00N/07510.00W#Digi")
    await stub.send_path("W1AW", "=4020.00N/07520.00W-Home", ["DIGI-5*", "WIDE2-1"], dest="APDW18")

    async def heard() -> bool:
        return (await client.get("/api/stations/W1AW")).status_code == 200

    await eventually(heard)
    st = (await client.get("/api/stations/W1AW")).json()
    assert st["device"] == "Dire Wolf 1.8"
    pkts = (await client.get("/api/stations/W1AW/packets")).json()
    assert pkts[0]["how"] == "via DIGI-5"
    d = (await client.get(f"/api/packets/{pkts[0]['id']}")).json()
    assert d["raw"] == "W1AW>APDW18,DIGI-5*,WIDE2-1:=4020.00N/07520.00W-Home"
    assert d["device"] == "Dire Wolf 1.8" and d["how"] == "via DIGI-5"
    assert [(p["call"], p["role"]) for p in d["route"]] == [
        ("W1AW", "source"),
        ("DIGI-5", "digi"),
        ("N0TEST-5", "you"),
    ]
    assert d["route_km"] > 0 and d["decoded"]["position"]["symbol_code"] == "-"
    assert [h["used"] for h in d["hops"]] == [True, False]
    assert (await client.get("/api/packets/999999")).status_code == 404


async def test_object_packet_history(env: tuple[httpx.AsyncClient, TncStub, AprsStation]) -> None:
    client, stub, _ = env
    await stub.send("W1AW", ";EVENT    *092345z4904.00N/07202.00Wc Net tonight")
    await stub.send("W1AW", "=4903.50N/07201.75W-Home")

    async def heard() -> bool:
        return (await client.get("/api/stations/EVENT")).status_code == 200

    await eventually(heard)
    pkts = (await client.get("/api/stations/EVENT/packets")).json()
    assert len(pkts) == 1 and pkts[0]["info"].startswith(";EVENT")
    assert pkts[0]["how"] == "via WIDE1-1" or pkts[0]["how"] == "digipeated"


async def test_stats_endpoint(env: tuple[httpx.AsyncClient, TncStub, AprsStation]) -> None:
    client, stub, _ = env
    await stub.send("W1AW", "=4903.50N/07201.75W-Home")
    await client.post("/api/messages", json={"to": "W1AW", "text": "hi"})
    await stub.next_tx()

    async def counted() -> bool:
        d = (await client.get("/api/stats?hours=1")).json()
        return bool(d["packets"]["rx"] >= 1 and d["packets"]["tx"] >= 1)

    await eventually(counted)
    d = (await client.get("/api/stats?hours=1")).json()
    assert 0 < d["airtime"]["util_pct"] < 100 and d["airtime"]["tx_s"] > 0.3  # includes TX delay
    assert len(d["hourly"]) == 1 and len(d["minutes"]) == 60
    assert d["top_stations"][0]["call"] == "W1AW" and d["stations_heard"] == 1
    assert d["health"]["tnc_connected"] is True and d["tncs"][0]["frames_out"] >= 1
    assert d["tncs"][0]["rx_packets"] >= 1
    assert d["messages"]["sent"] == 1
    assert (await client.get("/api/stats?hours=0")).status_code == 422


async def test_station_route_for_hover(env: tuple[httpx.AsyncClient, TncStub, AprsStation]) -> None:
    client, stub, _ = env
    cfg = (await client.get("/api/config")).json()
    await client.put("/api/config", json=cfg | {"beacon_lat": 40.0, "beacon_lon": -75.0})
    await stub.send("DIGI-5", "!4010.00N/07510.00W#Digi")
    await stub.send_path("W1AW", "=4020.00N/07520.00W-Old", ["WIDE1-1*", "WIDE2-1"])
    await stub.send_path("W1AW", "=4020.00N/07520.00W-New", ["DIGI-5*", "WIDE2-1"])
    await stub.send("W1AW", ">Status after the position")  # newer, but not a position
    await stub.send("W1AW", ")AID!4021.00N/07521.00WaItem it sent")  # its item isn't its position

    async def latest() -> bool:
        d = (await client.get("/api/stations/W1AW/route")).json()
        return bool(d and d["info"].endswith("New"))

    await eventually(latest)
    d = (await client.get("/api/stations/W1AW/route")).json()
    assert [p["call"] for p in d["route"]] == ["W1AW", "DIGI-5", "N0TEST-5"] and d["how"] == "via DIGI-5"
    assert (await client.get("/api/stations/NOBODY/route")).json() is None


async def test_two_tncs_rx_dedupe_and_tx_routing(env: tuple[httpx.AsyncClient, TncStub, AprsStation]) -> None:
    client, stub1, station = env
    stub2, stub3 = TncStub(), TncStub()
    srv2 = await asyncio.start_server(stub2.handle, "127.0.0.1", 0)
    srv3 = await asyncio.start_server(stub3.handle, "127.0.0.1", 0)
    cfg = (await client.get("/api/config")).json()
    first = cfg["tncs"][0] | {"name": "Main"}
    second = {"id": "rx2", "name": "Second", "host": "127.0.0.1", "port": srv2.sockets[0].getsockname()[1]}
    third = {
        "id": "rxonly",
        "name": "RX only",
        "host": "127.0.0.1",
        "port": srv3.sockets[0].getsockname()[1],
        "transmit": False,
    }
    r = await client.put("/api/config", json=cfg | {"tncs": [first, second, third]})
    assert r.status_code == 200
    await asyncio.wait_for(stub2.connected.wait(), 5)
    await asyncio.wait_for(stub3.connected.wait(), 5)

    async def all_up() -> bool:
        st = (await client.get("/api/status")).json()
        return bool(st["tncs_up"] == 3 and st["tncs_enabled"] == 3)

    await eventually(all_up)

    # The same message heard on two TNCs: logged twice, stored and acked once.
    await stub1.send("W1AW", ":N0TEST-5 :Heard twice{77")
    await stub3.send("W1AW", ":N0TEST-5 :Heard twice{77")

    async def logged() -> bool:
        return len([p for p in (await client.get("/api/packets")).json() if p["direction"] == "rx"]) >= 2

    await eventually(logged)
    rx = [p for p in (await client.get("/api/packets")).json() if p["direction"] == "rx"]
    assert sorted(p["tnc"] for p in rx) == ["Main", "RX only"]
    assert sum(p["duplicate"] for p in rx) == 1
    assert len((await client.get("/api/messages")).json()) == 1
    # The ack goes back once, on the connection the message first arrived on.
    ack1 = await stub1.next_tx()
    assert ack1.type == "ack" and ack1.msgno == "77"
    await no_tx(stub2, 1.0)
    await no_tx(stub1, 0.5)  # not acked a second time
    # Ordinary sends go out on every transmit-enabled TNC, never on the RX-only one.
    await client.post("/api/messages", json={"to": "W1AW", "text": "to all"})
    m1, m2 = await stub1.next_tx(), await stub2.next_tx()
    assert m1.text == m2.text == "to all"
    with pytest.raises(TimeoutError):
        await stub3.next_tx(wait=1.0)
    tx = [p for p in (await client.get("/api/packets")).json() if p["direction"] == "tx"]
    assert tx[0]["tnc"] == "Main, Second"
    # "Send on" limits a message to the chosen connection.
    r2 = await client.post("/api/messages", json={"to": "W1AW", "text": "second only", "tx_on": "rx2"})
    assert r2.json()[0]["tx_on"] == "rx2"
    only = await stub2.next_tx()
    while only.text != "second only":  # retries of the earlier message may interleave
        only = await stub2.next_tx()
    sent = next(m for m in (await client.get("/api/messages")).json() if m["text"] == "second only")
    assert sent["via"] == "rx2"

    # Disabling a connection drops it; stats report per-TNC numbers.
    cfg = (await client.get("/api/config")).json()
    await client.put("/api/config", json=cfg | {"tncs": [first, second | {"enabled": False}, third]})

    async def two_up() -> bool:
        st = (await client.get("/api/status")).json()
        return bool(st["tncs_up"] == 2 and st["tncs_enabled"] == 2)

    await eventually(two_up)
    d = (await client.get("/api/stats?hours=1")).json()
    assert d["duplicates_dropped"] == 1 and d["packets"]["rx"] == 1
    by_name = {t["name"]: t for t in d["tncs"]}
    assert by_name["Main"]["rx_packets"] == 1 and by_name["RX only"]["rx_packets"] == 1
    assert by_name["Second"]["connected"] is False
    srv2.close()
    srv3.close()


async def test_no_transmit_tnc_means_not_connected(
    env: tuple[httpx.AsyncClient, TncStub, AprsStation],
) -> None:
    client, stub, _ = env
    cfg = (await client.get("/api/config")).json()
    await client.put("/api/config", json=cfg | {"tncs": [cfg["tncs"][0] | {"transmit": False}]})
    r = await client.post("/api/messages", json={"to": "W1AW", "text": "queued"})
    assert r.status_code == 201 and r.json()[0]["status"] == "pending"
    await no_tx(stub, 1.5)  # held until a transmit-enabled TNC is available


async def test_weather_stored_and_served(env: tuple[httpx.AsyncClient, TncStub, AprsStation]) -> None:
    client, stub, _ = env
    await stub.send("WX1", "!4010.00N/07510.00W_220/004g005t077r000p000P000h50b09900wRSW")
    await stub.send("WX1", "!4010.00N/07510.00W_230/006g009t078r000p000P000h49b09901wRSW")

    async def two() -> bool:
        r = await client.get("/api/stations/WX1/weather")
        return r.status_code == 200 and len(r.json()["series"]) == 2

    await eventually(two)
    st = (await client.get("/api/stations/WX1")).json()
    assert st["weather"]["temp_f"] == 78 and st["weather"]["wind_mph"] == 6 and st["comment"] == "wRSW"
    w = (await client.get("/api/stations/WX1/weather")).json()
    assert [r["temp_f"] for r in w["series"]] == [77, 78] and w["latest"]["humidity"] == 49
    # Positionless weather still creates the station.
    await stub.send("WX2", "_10090556c220s004g005t050h60b10150")

    async def wx2() -> bool:
        r = await client.get("/api/stations/WX2")
        return r.status_code == 200 and r.json()["weather"]["temp_f"] == 50

    await eventually(wx2)


async def test_telemetry_with_definitions(env: tuple[httpx.AsyncClient, TncStub, AprsStation]) -> None:
    client, stub, _ = env
    await stub.send("TLM1", ":TLM1     :PARM.Battery,Temp,A3,A4,A5,Door,Charge")
    await stub.send("TLM1", ":TLM1     :UNIT.V,C,,,,open,on")
    await stub.send("TLM1", ":TLM1     :EQNS.0,0.1,0,0,1,-40,0,1,0,0,1,0,0,1,0")
    await stub.send("TLM1", ":TLM1     :BITS.11111111,Solar site")
    await stub.send("TLM1", "T#001,128,065,000,000,000,10000000")

    async def got() -> bool:
        r = await client.get("/api/stations/TLM1/telemetry")
        return r.status_code == 200 and len(r.json()["series"]) == 1

    await eventually(got)
    t = (await client.get("/api/stations/TLM1/telemetry")).json()
    assert t["title"] == "Solar site" and t["defined"]
    batt, temp = t["channels"][0], t["channels"][1]
    assert (batt["name"], batt["unit"], batt["value"], batt["raw"]) == ("Battery", "V", 12.8, 128)
    assert (temp["name"], temp["value"]) == ("Temp", 25)
    assert (t["bits"][0]["name"], t["bits"][0]["on"], t["bits"][1]["on"]) == ("Door", True, False)
    # Definition lines are not shown as chat messages.
    assert (await client.get("/api/messages?include_overheard=true")).json() == []
    assert (await client.get("/api/stations/TLM1")).json()["telemetry"]["seq"] == "001"


async def test_query_replies(env: tuple[httpx.AsyncClient, TncStub, AprsStation]) -> None:
    client, stub, _ = env
    cfg = (await client.get("/api/config")).json()
    await client.put(
        "/api/config",
        json=cfg | {"beacon_lat": 40.5, "beacon_lon": -75.25, "status_text": "On the air", "beacon_path": ""},
    )
    # ?APRSP -> our position
    await stub.send("W1AW", ":N0TEST-5 :?APRSP")
    pos = await stub.next_tx()
    assert pos.type == "position" and pos.info.startswith("=4030.00N/07515.00W")
    # ?APRSS -> our status
    await stub.send("W1AW", ":N0TEST-5 :?APRSS")
    st = await stub.next_tx()
    assert (st.type, st.status) == ("status", "On the air")
    # ?PING? -> the path the query arrived by, as a message back
    await stub.send("W1AW", ":N0TEST-5 :?PING?")
    ping = await stub.next_tx()
    assert ping.type == "message" and ping.addressee == "W1AW"
    assert ping.text == "Path - W1AW>APRS,WIDE1-1*" and ping.msgno is None
    # ?APRSD -> stations heard direct
    await stub.send_path("K1DIR", "!4020.00N/07520.00W-", [])
    await stub.send("W1AW", ":N0TEST-5 :?APRSD")
    directs = await stub.next_tx()
    assert directs.text == "Directs= K1DIR"
    # Rate limit: the same query again within a minute is ignored.
    await stub.send("W1AW", ":N0TEST-5 :?APRSS again")
    await no_tx(stub, 1.0)
    # Turned off in settings -> no replies at all.
    cfg = (await client.get("/api/config")).json()
    await client.put("/api/config", json=cfg | {"answer_queries": False})
    await stub.send("K2ABC", ":N0TEST-5 :?APRSP")
    await no_tx(stub, 1.0)


async def test_status_beacon_and_phg(env: tuple[httpx.AsyncClient, TncStub, AprsStation]) -> None:
    client, stub, _ = env
    cfg = (await client.get("/api/config")).json()
    body = (
        cfg
        | BEACON
        | {
            "beacon_phg": True,
            "beacon_power_w": 50,
            "beacon_height_ft": 40,
            "beacon_gain_db": 6,
            "beacon_dir_deg": 0,
            "status_enabled": True,
            "status_text": "Monitoring 144.390",
        }
    )
    assert (await client.put("/api/config", json=body)).status_code == 200
    seen = {(await stub.next_tx()).info for _ in range(2)}
    assert seen == {"=4007.40N/07525.93W-PHG7260Home QTH", ">Monitoring 144.390"}
    # Our own beacon decodes back with the PHG and the plain comment.
    mine = aprs.parse("N0TEST-5", "APZWEB", [], "=4007.40N/07525.93W-PHG7260Home QTH")
    assert mine.comment == "Home QTH" and mine.position is not None and mine.position.phg is not None


class IsStub:
    """A minimal APRS-IS server."""

    def __init__(self, verify: bool = True) -> None:
        self.verify = verify
        self.login: str | None = None
        self.lines: asyncio.Queue[str] = asyncio.Queue()
        self.writer: asyncio.StreamWriter | None = None
        self.ready = asyncio.Event()

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.writer = writer
        writer.write(b"# aprsc test\r\n")
        self.login = (await reader.readline()).decode().strip()
        call = self.login.split()[1]
        ok = self.verify and " pass -1 " not in self.login
        writer.write(f"# logresp {call} {'verified' if ok else 'unverified'}, server TEST\r\n".encode())
        await writer.drain()
        self.ready.set()
        while raw := await reader.readline():
            await self.lines.put(raw.decode().rstrip("\r\n"))

    async def send(self, line: str) -> None:
        assert self.writer is not None
        self.writer.write((line + "\r\n").encode())
        await self.writer.drain()


async def test_aprs_is_connection(env: tuple[httpx.AsyncClient, TncStub, AprsStation]) -> None:
    client, stub, _ = env
    is_stub = IsStub()
    srv = await asyncio.start_server(is_stub.handle, "127.0.0.1", 0)
    cfg = (await client.get("/api/config")).json()
    conn = {
        "id": "is1",
        "kind": "aprsis",
        "name": "APRS-IS",
        "host": "127.0.0.1",
        "port": srv.sockets[0].getsockname()[1],
        "passcode": "12345",
        "filter": "r/40/-75/50",
        "transmit": True,
    }
    r = await client.put("/api/config", json=cfg | {"tncs": [cfg["tncs"][0], conn]})
    assert r.status_code == 200
    await asyncio.wait_for(is_stub.ready.wait(), 5)
    assert is_stub.login is not None
    assert is_stub.login.startswith("user N0TEST-5 pass 12345 vers aprs-web-client")
    assert is_stub.login.endswith("filter r/40/-75/50")

    async def verified() -> bool:
        st = (await client.get("/api/status")).json()
        return bool(st["tncs_up"] == 2 and st["tncs"][1]["can_transmit"])

    await eventually(verified)
    assert (await client.get("/api/status")).json()["tncs"][1]["server"] == "TEST"
    # The passcode never appears in the status feed.
    assert "passcode" not in (await client.get("/api/status")).json()["tncs"][1]

    # A packet from the internet, gated by an iGate; comments ("#") are ignored.
    await is_stub.send("# keepalive")
    await is_stub.send("K9NET>APDW18,WIDE1-1,WIDE2-1,qAR,IGATE-10:!4030.00N/07530.00W-Far away")

    async def heard() -> bool:
        return (await client.get("/api/stations/K9NET")).status_code == 200

    await eventually(heard)
    st = (await client.get("/api/stations/K9NET")).json()
    assert list(st["heard_on"]) == ["is1"]
    pkt = (await client.get("/api/stations/K9NET/packets")).json()[0]
    assert pkt["via"] == "is1"
    detail = (await client.get(f"/api/packets/{pkt['id']}")).json()
    assert detail["how"] == "via internet, gated by IGATE-10"
    assert [(h["call"], h.get("igate", False)) for h in detail["hops"]][-1] == ("IGATE-10", True)

    # Our own packets go to RF and to APRS-IS (with TCPIP* instead of the RF path).
    await client.post("/api/messages", json={"to": "K9NET", "text": "hello internet"})
    rf = await stub.next_tx()
    line = await asyncio.wait_for(is_stub.lines.get(), 5)
    assert rf.text == "hello internet"
    assert line.startswith("N0TEST-5>APZWEB,TCPIP*::K9NET    :hello internet{")
    msg = (await client.get("/api/messages")).json()[0]
    assert msg["via"] == "tnc1,is1"

    # Same packet on RF and the internet: handled once, known on both.
    await stub.send("W1AW", "=4020.00N/07520.00W-Both")
    await is_stub.send("W1AW>APRS,WIDE1-1,qAR,IGATE-10:=4020.00N/07520.00W-Both")

    async def both() -> bool:
        r = await client.get("/api/stations/W1AW")
        return r.status_code == 200 and set(r.json()["heard_on"] or {}) == {"tnc1", "is1"}

    await eventually(both)

    # Source filter: stats and packets limited to one connection.
    only_is = (await client.get("/api/stats?hours=1&via=is1")).json()
    only_rf = (await client.get("/api/stats?hours=1&via=tnc1")).json()
    everything = (await client.get("/api/stats?hours=1")).json()
    assert only_is["packets"]["rx"] == 2 and only_rf["packets"]["rx"] == 1
    assert everything["packets"]["rx"] == 2 and everything["duplicates_dropped"] == 1
    assert {
        p["via"] for p in (await client.get("/api/packets?via=is1")).json() if p["direction"] == "rx"
    } == {"is1"}
    srv.close()


async def test_aprs_is_receive_only_without_passcode(
    env: tuple[httpx.AsyncClient, TncStub, AprsStation],
) -> None:
    client, stub, _ = env
    is_stub = IsStub()
    srv = await asyncio.start_server(is_stub.handle, "127.0.0.1", 0)
    cfg = (await client.get("/api/config")).json()
    conn = {
        "id": "is1",
        "kind": "aprsis",
        "name": "IS",
        "host": "127.0.0.1",
        "port": srv.sockets[0].getsockname()[1],
    }
    await client.put(
        "/api/config", json=cfg | {"beacon_lat": 40.0, "beacon_lon": -75.0, "tncs": [cfg["tncs"][0], conn]}
    )
    await asyncio.wait_for(is_stub.ready.wait(), 5)
    assert is_stub.login is not None and " pass -1 " in is_stub.login
    # Default: 50 km around us, plus our own packets as iGates pass them on.
    assert is_stub.login.endswith("filter r/40.000/-75.000/50 b/N0TEST-5")
    # A plain number is a radius in km around our location; the connection reconnects with it.
    is_stub.ready.clear()
    cfg = (await client.get("/api/config")).json()
    await client.put("/api/config", json=cfg | {"tncs": [cfg["tncs"][0], cfg["tncs"][1] | {"filter": "100"}]})
    await asyncio.wait_for(is_stub.ready.wait(), 5)
    assert is_stub.login.endswith("filter r/40.000/-75.000/100 b/N0TEST-5")
    assert (
        (await client.get("/api/status"))
        .json()["tncs"][1]["effective_filter"]
        .startswith("r/40.000/-75.000/100")
    )
    bad = await client.put(
        "/api/config", json=cfg | {"tncs": [cfg["tncs"][0], cfg["tncs"][1] | {"filter": "100km"}]}
    )
    assert bad.status_code == 422
    await client.post("/api/messages", json={"to": "W1AW", "text": "rf only"})
    assert (await stub.next_tx()).text == "rf only"
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(is_stub.lines.get(), 1.0)
    assert (await client.get("/api/status")).json()["tncs"][1]["can_transmit"] is False
    srv.close()


async def test_tracks_for_moving_stations_and_objects(
    env: tuple[httpx.AsyncClient, TncStub, AprsStation],
) -> None:
    client, stub, _ = env
    await stub.send("MOB-9", "!4000.00N/07500.00W>")
    await stub.send("MOB-9", "!4001.00N/07501.00W>")
    await stub.send("MOB-9", "!4001.00N/07501.00W>")  # not moved: no new point
    await stub.send("MOB-9", "!4002.00N/07502.00W>")
    await stub.send("FIXED", "!4100.00N/07600.00W-")  # one position only: no track
    await stub.send("W1AW", ";BALLOON  *092345z4010.00N/07510.00WO")
    await stub.send("W1AW", ";BALLOON  *092346z4011.00N/07511.00WO")

    async def ready() -> bool:
        t = (await client.get("/api/tracks?hours=1")).json()
        return len(t.get("MOB-9", [])) == 3 and "BALLOON" in t

    await eventually(ready)
    tracks = (await client.get("/api/tracks?hours=1")).json()
    assert set(tracks) == {"MOB-9", "BALLOON"}
    assert [round(p[0], 4) for p in tracks["MOB-9"]] == [40.0, 40.0167, 40.0333]  # oldest first
    assert len(tracks["BALLOON"]) == 2 and isinstance(tracks["MOB-9"][0][2], str)
    assert (await client.get("/api/tracks?hours=0")).status_code == 422
    # Our own object leaves a track when we move it.
    obj = {"name": "MOVER", "lat": 40.0, "lon": -75.0}
    await client.post("/api/objects", json=obj)
    await client.post("/api/objects", json=obj | {"lat": 40.05})
    assert len((await client.get("/api/tracks?hours=1")).json()["MOVER"]) == 2


async def test_group_messages(env: tuple[httpx.AsyncClient, TncStub, AprsStation]) -> None:
    client, stub, _ = env
    # Incoming to a group we listen to: shown as incoming under the group, not acked.
    await stub.send("W1AW", ":CQ       :Anyone around?{12")

    async def got() -> bool:
        return len((await client.get("/api/messages")).json()) == 1

    await eventually(got)
    m = (await client.get("/api/messages")).json()[0]
    assert (m["direction"], m["peer"], m["source"], m["read"]) == ("in", "CQ", "W1AW", False)
    await no_tx(stub, 1.0)
    # Outgoing to a group: no message number, sent once, never retried.
    r = await client.post("/api/messages", json={"to": "cq", "text": "Hello all"})
    assert r.json()[0]["msgno"] is None and r.json()[0]["status"] == "sent"
    tx = await stub.next_tx()
    assert (tx.addressee, tx.text, tx.msgno) == ("CQ", "Hello all", None)
    await no_tx(stub, 2.5)  # the 1 s test retry interval would have fired


async def test_away_auto_reply(env: tuple[httpx.AsyncClient, TncStub, AprsStation]) -> None:
    client, stub, _ = env
    cfg = (await client.get("/api/config")).json()
    await client.put("/api/config", json=cfg | {"away_enabled": True, "away_text": "Back at 6"})
    await stub.send("W1AW", ":N0TEST-5 :Are you there?{5")
    got = {(p.type, p.text) for p in [await stub.next_tx(), await stub.next_tx()]}
    assert got == {("ack", None), ("message", "AA:Back at 6")}

    # Shown in the thread; a second message within the hour gets only an ack.
    async def in_thread() -> bool:
        msgs = (await client.get("/api/messages")).json()
        return ("out", "AA:Back at 6", "sent") in [(m["direction"], m["text"], m["status"]) for m in msgs]

    await eventually(in_thread)
    await stub.send("W1AW", ":N0TEST-5 :Hello?{6")
    assert (await stub.next_tx()).type == "ack"
    await no_tx(stub, 1.0)
    # Never answers another station's auto-reply (no loops).
    await stub.send("K2ABC", ":N0TEST-5 :AA:I am away too")
    await no_tx(stub, 1.0)


async def test_alerts_watch_range_emergency(env: tuple[httpx.AsyncClient, TncStub, AprsStation]) -> None:
    client, stub, _ = env
    cfg = (await client.get("/api/config")).json()
    await client.put(
        "/api/config",
        json=cfg
        | {"beacon_lat": 40.0, "beacon_lon": -75.0, "watch_calls": "w1aw\nK9*", "alert_range_km": 10},
    )
    await stub.send("W1AW", "!4100.00N/07600.00W-far but watched")
    await stub.send("K9XYZ-7", "!4100.00N/07600.00W-wildcard watch")
    await stub.send("N2NEAR", "!4001.00N/07501.00W-two km away")
    await stub.send("N2FAR", "!4200.00N/07700.00W-nowhere near")
    await stub.send("W1AW", "!4100.00N/07600.00W-again")  # cooldown: no second alert

    async def three() -> bool:
        return (
            len((await client.get("/api/alerts")).json()) >= 3
            and (await client.get("/api/stations/W1AW")).json()["comment"] == "again"
        )

    await eventually(three)
    alerts = (await client.get("/api/alerts")).json()
    assert sorted((a["kind"], a["station"]) for a in alerts) == [
        ("range", "N2NEAR"),
        ("watch", "K9XYZ-7"),
        ("watch", "W1AW"),
    ]
    assert "km away" in next(a["text"] for a in alerts if a["kind"] == "range")
    # Mic-E emergency status (message bits 000).
    dest, info = encode_mic_e(41.0, -76.0, 0, 0, "/", ">")
    # The simulator sets all three message bits ("Off duty"); clear them for "Emergency".
    emergency_dest = "".join(
        chr(ord(c) - ord("P") + ord("0")) if i < 3 and "P" <= c <= "Y" else c for i, c in enumerate(dest)
    )
    await stub.send("K4SOS-9", info, dest=emergency_dest)

    async def emergency() -> bool:
        return any(a["kind"] == "emergency" for a in (await client.get("/api/alerts")).json())

    await eventually(emergency)
    assert (await client.post("/api/alerts/read")).status_code == 204
    assert all(a["read"] for a in (await client.get("/api/alerts")).json())
    assert (await client.delete("/api/alerts")).status_code == 204
    assert (await client.get("/api/alerts")).json() == []


async def test_who_hears_me_and_weather_overview(env: tuple[httpx.AsyncClient, TncStub, AprsStation]) -> None:
    client, stub, _ = env
    cfg = (await client.get("/api/config")).json()
    await client.put("/api/config", json=cfg | {"beacon_lat": 40.0, "beacon_lon": -75.0})
    await stub.send("DIGI-5", "!4010.00N/07510.00W#Digi")
    await client.post("/api/messages", json={"to": "CQ", "text": "test"})
    await stub.next_tx()
    # Our packet heard back after DIGI-5 repeated it.
    await stub.send_path("N0TEST-5", ":CQ       :test", ["DIGI-5*", "WIDE2-1"], dest="APZWEB")

    async def heard() -> bool:
        return (await client.get("/api/heard-me?hours=1")).json()["heard_back"] == 1

    await eventually(heard)
    d = (await client.get("/api/heard-me?hours=1")).json()
    assert d["sent"] == 1 and d["gated"] == 0
    r = d["relays"][0]
    assert (r["call"], r["role"], r["packets"], r["first_hop"], r["via"]) == (
        "DIGI-5",
        "digi",
        1,
        1,
        ["tnc1"],
    )
    assert r["km"] > 0

    await stub.send("WX1", "!4005.00N/07505.00W_220/004g005t077h50b09900")
    await stub.send("K1ABC", ":NWS-WARN :Severe thunderstorm warning until 6pm")

    async def wx() -> bool:
        o = (await client.get("/api/weather")).json()
        return len(o["stations"]) == 1 and len(o["alerts"]) == 1

    await eventually(wx)
    o = (await client.get("/api/weather")).json()
    assert o["stations"][0]["name"] == "WX1" and o["stations"][0]["km"] > 0
    assert o["stations"][0]["weather"]["temp_f"] == 77
    assert o["alerts"][0]["addressee"] == "NWS-WARN"


async def test_hide_rules_and_settings_validation(
    env: tuple[httpx.AsyncClient, TncStub, AprsStation],
) -> None:
    client, _, station = env
    cfg = (await client.get("/api/config")).json()
    r = await client.put(
        "/api/config", json=cfg | {"hide_patterns": "work*\n n1abc-15 ,WORK*", "msg_groups": "cq, net"}
    )
    assert r.status_code == 200
    assert r.json()["hide_patterns"] == "WORK*\nN1ABC-15" and r.json()["msg_groups"] == "CQ,NET"
    assert station.cfg.matches(station.cfg.hide_patterns, "WORKLA5K8", "N1ABC-15")
    assert not station.cfg.matches(station.cfg.hide_patterns, "W1AW", "W1AW")
    r = await client.put("/api/config", json=cfg | {"bulletin_groups": "wx, skywn ,WX"})
    assert r.status_code == 200 and r.json()["bulletin_groups"] == "WX,SKYWN"
    assert (await client.put("/api/config", json=cfg | {"bulletin_groups": "TOOLONG"})).status_code == 422
    for bad in ({"hide_patterns": "bad/pattern"}, {"msg_groups": "TOOLONGNAME1"}, {"alert_range_km": 9999}):
        assert (await client.put("/api/config", json=cfg | bad)).status_code == 422, bad


async def test_area_and_multiline_objects(env: tuple[httpx.AsyncClient, TncStub, AprsStation]) -> None:
    client, stub, _ = env
    await stub.send(
        "WXSVR",
        ";WNDPHI003*241534z3948.23N\\07457.59WgHIGH WIND WATCH NWS PHI"
        " }l0T(Y(c.u1v3v6vLoWj`^jLiCe9a3`2^2\\2M6K7(Q{HRLD0",
    )

    async def heard() -> bool:
        return (await client.get("/api/stations/WNDPHI003")).status_code == 200

    await eventually(heard)
    st = (await client.get("/api/stations/WNDPHI003")).json()
    assert st["comment"] == "HIGH WIND WATCH NWS PHI"
    assert st["area"]["kind"] == "polygon" and len(st["area"]["points"]) == 19

    # The same object without a shape clears it.
    await stub.send("WXSVR", ";WNDPHI003*241544z3948.23N\\07457.59WgCancelled")

    async def cleared() -> bool:
        return (await client.get("/api/stations/WNDPHI003")).json()["area"] is None

    await eventually(cleared)

    # Our own area object: the descriptor leads the comment we send.
    body = {
        "name": "FLOOD",
        "lat": 40.0,
        "lon": -98.0,
        "symbol_table": "\\",
        "symbol_code": "l",
        "comment": "910/105Road closed",
    }
    assert (await client.post("/api/objects", json=body)).status_code == 201
    tx = await stub.next_tx()
    assert (
        tx.area is not None
        and tx.area["shape"] == "box"
        and tx.area["filled"]
        and tx.comment == "Road closed"
    )
    mine = (await client.get("/api/stations/FLOOD")).json()
    assert mine["area"]["points"][2] == [39.0, -97.75] and mine["comment"] == "Road closed"


async def test_storm_object_and_bulletin_kinds(env: tuple[httpx.AsyncClient, TncStub, AprsStation]) -> None:
    client, stub, _ = env
    await stub.send("NHC", ";IDA      *092345z2500.00N\\08500.00W@120/015/HC/150^200/0980>090&130Ida")
    await stub.send("W1AW", ":BLN3     :Bulletin line three")
    await stub.send("W1AW", ":BLNQ     :Net every Tuesday")
    await stub.send("W1AW", ":BLN4WX   :Spotters activated")

    async def heard() -> bool:
        ok = (await client.get("/api/stations/IDA")).status_code == 200
        return ok and len((await client.get("/api/bulletins")).json()) == 3

    await eventually(heard)
    st = (await client.get("/api/stations/IDA")).json()
    assert st["comment"] == "Ida" and st["course"] == 120
    assert st["area"]["storm"]["type_name"] == "Hurricane" and len(st["area"]["rings"]) == 2
    kinds = {(b["bln_id"], b["group"]) for b in (await client.get("/api/bulletins")).json()}
    assert kinds == {("3", ""), ("Q", ""), ("4", "WX")}

    # Posting a group bulletin puts the group in the addressee.
    r = await client.post("/api/bulletins", json={"bln_id": "2", "group": "wx", "text": "Stand down"})
    assert r.status_code == 201
    tx = await stub.next_tx()
    assert (tx.type, tx.bulletin_id, tx.bulletin_group, tx.text) == ("bulletin", "2", "WX", "Stand down")


async def test_app_files_are_revalidated(env: tuple[httpx.AsyncClient, TncStub, AprsStation]) -> None:
    client, _, _ = env
    for path in ("/", "/js/app.js", "/css/app.css"):
        r = await client.get(path)
        assert r.status_code == 200 and r.headers["cache-control"] == "no-cache"
        again = await client.get(path, headers={"If-None-Match": r.headers["etag"]})
        assert again.status_code == 304 and again.headers["cache-control"] == "no-cache"


async def test_stats_lists_misconfigured_stations(
    env: tuple[httpx.AsyncClient, TncStub, AprsStation],
) -> None:
    client, stub, _ = env
    await stub.send("NOCALL", "_11241804c000s255g255t3276r000p000P000h22b10140wDVP")
    await stub.send("NOCALL", ">EOC on Standby")
    await stub.send("W1AW", "=4903.50N/07201.75W_090/005g010t072r000p000P000h50b10150")
    await stub.send("W2NUL", "!0000.00N/00000.00W>No fix")

    async def counted() -> bool:
        return bool((await client.get("/api/stats?hours=1")).json()["packets"]["rx"] >= 4)

    await eventually(counted)
    mis = {m["call"]: m for m in (await client.get("/api/stats?hours=1")).json()["misconfigured"]}
    assert set(mis) == {"NOCALL", "W2NUL"}  # W1AW's weather is plausible
    nocall = mis["NOCALL"]
    assert nocall["packets"] == 2 and nocall["example"] == ">EOC on Standby"
    kinds = sorted(p.split(":")[0] for p in nocall["problems"])
    assert kinds == ["impossible weather readings", "placeholder callsign"]
    assert "position is 0°, 0°" in mis["W2NUL"]["problems"][0]


async def test_v1_api_lists_what_was_heard(env: tuple[httpx.AsyncClient, TncStub, AprsStation]) -> None:
    client, stub, station = env
    await client.put(
        "/api/config",
        json=(await client.get("/api/config")).json() | {"beacon_lat": 49.05, "beacon_lon": -72.03},
    )
    await stub.send("W1AW", "=4903.50N/07201.75W-Home")
    await stub.send("W1AW", ";EVENT    *092345z4904.00N/07202.00Wc Net tonight")
    await stub.send("W1AW", ";GONE     _092345z4904.00N/07202.00Wc")
    await stub.send("FAR1", "=3000.00N/09000.00W-Far away")
    await stub.send("W1AW", ":BLN1     :Field day Saturday")
    await stub.send("W1AW", ":BLNQ     :Net every Tuesday")
    await stub.send("W1AW", ":BLN2WX   :Spotters activated")
    await stub.send("W1AW", f":{station.mycall:<9}:hello there{{01")
    await stub.send("W2ABC", ":W3XYZ    :between two others{07")

    async def heard() -> bool:
        d = (await client.get("/api/v1")).json()["counts"]
        return (d["stations"], d["objects"], d["bulletins"], d["messages"]) == (2, 2, 3, 2)

    await eventually(heard)
    top = (await client.get("/api/v1")).json()
    assert (
        top["api_version"] == "1.0" and top["callsign"] == station.mycall and "stations" in top["endpoints"]
    )

    st = (await client.get("/api/v1/stations")).json()
    assert st["count"] == 2 and {i["name"] for i in st["items"]} == {"W1AW", "FAR1"}
    assert "id" not in st["items"][0] and "distance_km" in st["items"][0]
    assert st["items"][0]["last_heard"].endswith("+00:00") and st["generated"].endswith("+00:00")
    near = (await client.get("/api/v1/stations?km=50&sort=distance")).json()
    assert [i["name"] for i in near["items"]] == ["W1AW"] and near["items"][0]["distance_km"] < 5
    assert (await client.get("/api/v1/stations?near=30,-90&km=10")).json()["items"][0]["name"] == "FAR1"
    assert (await client.get("/api/v1/stations?bbox=-73,48,-71,50")).json()["count"] == 1
    assert (await client.get("/api/v1/stations?q=far")).json()["count"] == 1
    assert (await client.get("/api/v1/stations?since=2099-01-01T00:00:00Z")).json()["count"] == 0
    stamp = st["generated"]  # a time from the API can be sent straight back, "+" and all
    assert "+" in stamp and (await client.get(f"/api/v1/stations?since={stamp}")).json()["count"] == 0
    assert (await client.get("/api/v1/stations", params={"since": "2000-01-01T00:00:00+00:00"})).json()[
        "count"
    ] == 2
    assert (await client.get("/api/v1/stations?since=10m&limit=1")).json() | {"generated": 0, "items": 0} == {
        "generated": 0, "count": 1, "total": 2, "items": 0,
    }  # fmt: skip
    geo = (await client.get("/api/v1/stations?format=geojson")).json()
    assert geo["type"] == "FeatureCollection" and len(geo["features"]) == 2
    assert geo["features"][0]["geometry"]["type"] == "Point" and "name" in geo["features"][0]["properties"]

    obj = (await client.get("/api/v1/objects")).json()
    assert [i["name"] for i in obj["items"]] == ["EVENT"]  # the killed one is left out
    assert obj["items"][0]["source"] == "W1AW" and obj["items"][0]["kind"] == "object"
    assert (await client.get("/api/v1/objects?include_killed=true")).json()["count"] == 2
    assert (await client.get("/api/v1/objects?source=nobody")).json()["count"] == 0

    one = (await client.get("/api/v1/stations/w1aw?track=1h")).json()
    assert one["name"] == "W1AW" and len(one["track"]) == 1
    assert (await client.get("/api/v1/stations/NOBODY")).status_code == 404

    msgs = (await client.get("/api/v1/messages")).json()
    assert {(m["direction"], m["from"], m["to"]) for m in msgs["items"]} == {
        ("in", "W1AW", station.mycall), ("overheard", "W2ABC", "W3XYZ"),
    }  # fmt: skip
    assert (await client.get("/api/v1/messages?direction=overheard")).json()["count"] == 1
    assert (await client.get("/api/v1/messages?call=w3xyz")).json()["items"][0][
        "text"
    ] == "between two others"
    assert (await client.get("/api/v1/messages?q=HELLO")).json()["count"] == 1

    bl = (await client.get("/api/v1/bulletins")).json()
    assert {(b["kind"], b["id"]) for b in bl["items"]} == {
        ("bulletin", "BLN1"), ("announcement", "BLNQ"), ("group", "BLN2WX"),
    }  # fmt: skip
    assert (await client.get("/api/v1/bulletins?kind=group")).json()["items"][0]["group"] == "WX"
    assert (await client.get("/api/v1/bulletins?group=wx")).json()["count"] == 1

    pk = (await client.get("/api/v1/packets?source=FAR1")).json()
    assert pk["count"] == 1 and pk["items"][0]["raw"] == "FAR1>APRS,WIDE1-1*:=3000.00N/09000.00W-Far away"
    text = await client.get("/api/v1/packets?format=text&type=bulletin")
    assert text.headers["content-type"].startswith("text/plain") and len(text.text.splitlines()) == 3

    for bad in ("stations?since=yesterday", "stations?near=here", "stations?limit=0", "stations?sort=best"):
        assert (await client.get(f"/api/v1/{bad}")).status_code == 422, bad
    # Read-only: nothing under /api/v1 accepts a change.
    for method in ("post", "put", "delete"):
        assert (await getattr(client, method)("/api/v1/stations")).status_code == 405


async def test_v1_api_key_and_cross_origin(env: tuple[httpx.AsyncClient, TncStub, AprsStation]) -> None:
    client, _, station = env
    assert (
        "access-control-allow-origin"
        not in (await client.get("/api/v1", headers={"Origin": "https://dash.example.org"})).headers
    )
    station.settings.api_cors_origins = "https://dash.example.org"
    r = await client.get("/api/v1", headers={"Origin": "https://dash.example.org"})
    assert r.headers["access-control-allow-origin"] == "https://dash.example.org"
    assert (
        "access-control-allow-origin"
        not in (await client.get("/api/v1", headers={"Origin": "https://other.example.org"})).headers
    )

    station.settings.api_key = "s3cret"
    assert (await client.get("/api/v1/stations")).status_code == 401
    assert (await client.get("/api/v1/stations?key=wrong")).status_code == 401
    assert (await client.get("/api/v1/stations?key=s3cret")).status_code == 200
    assert (await client.get("/api/v1/stations", headers={"X-API-Key": "s3cret"})).status_code == 200
    assert (await client.get("/api/status")).status_code == 200  # the web page's own API is separate


async def test_links_between_stations(env: tuple[httpx.AsyncClient, TncStub, AprsStation]) -> None:
    client, stub, station = env
    await client.put(
        "/api/config",
        json=(await client.get("/api/config")).json() | {"beacon_lat": 49.05, "beacon_lon": -72.03},
    )
    await stub.send("W1AW", "=4903.50N/07201.75W-Home")  # the stub relays through WIDE1-1*: no callsign
    await stub.send_path("DIGI1", "=4910.00N/07210.00W#Digi", [])
    await stub.send_path("W1AW", "=4903.50N/07201.75W-Home again", ["DIGI1*", "WIDE2-1"])

    async def seen() -> bool:
        return (await client.get("/api/links?hours=1")).json()["count"] == 2

    await eventually(seen)
    d = (await client.get("/api/links?hours=1")).json()
    by = {(i["a"], i["b"]): i for i in d["links"]}
    me = station.mycall
    assert set(by) == {tuple(sorted(("DIGI1", me))), ("DIGI1", "W1AW")}
    mine = by[tuple(sorted(("DIGI1", me)))]
    assert mine["mine"] and mine["packets"] == 2 and mine["health"] == "fair" and mine["km"] > 5
    assert not by[("DIGI1", "W1AW")]["mine"]
    assert (await client.get("/api/v1/links?hours=1")).json()["count"] == 2
    assert (await client.get("/api/links?hours=1&via=nothing")).json()["count"] == 0
