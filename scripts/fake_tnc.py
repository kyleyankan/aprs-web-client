"""A fake KISS-over-TCP TNC for trying the client without a radio.

It plays a handful of simulated stations (fixed, mobile, Mic-E), an object,
bulletins and an announcement, and answers APRS messages: anything sent to
one of its stations is acked and echoed back.

    python scripts/fake_tnc.py --mycall N0CALL-1 --lat 39.8 --lon -98.6

Then point the client at it (TNC_HOST / TNC_PORT). Nothing is sent over RF.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import math
import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.services import aprs, ax25, kiss  # noqa: E402

SIM_CALLS = ["SIM1", "SIM2-9", "SIM3-7", "SIMWX"]
DIGI_PATH = "SIMDIG-1*,WIDE2-1"  # relayed by the simulated digipeater


def encode_mic_e(
    lat: float, lon: float, course: int, speed: int, table: str, code: str, comment: str = ""
) -> tuple[str, str]:
    """Return ``(dest_callsign, info)`` for a Mic-E position (APRS 1.0.1 ch. 10)."""
    lat_s = aprs.format_lat(lat)  # DDMM.HHN
    digits = lat_s[0:4] + lat_s[5:7]
    deg = int(abs(lon))
    minutes_total = round((abs(lon) - deg) * 6000)
    mins, hund = divmod(minutes_total, 100)
    if mins == 60:
        deg, mins = deg + 1, 0
    offset = deg < 10 or deg >= 100
    flags = [False, False, False, lat >= 0, offset, lon < 0]
    dest = "".join(chr(ord("P") + int(d)) if flag else d for d, flag in zip(digits, flags, strict=True))
    # Use message bits "111" (standard "Off duty") on the first three chars.
    dest = "".join(chr(ord("P") + int(c)) if i < 3 and c.isdigit() else c for i, c in enumerate(dest))
    if deg < 10:
        d = deg + 118
    elif deg < 100:
        d = deg + 28
    elif deg < 110:
        d = deg + 8
    else:
        d = deg - 100 + 28
    m = mins + 88 if mins < 10 else mins + 28
    h = hund + 28
    sp = speed // 10 + 28
    dc = (speed % 10) * 10 + course // 100 + 28
    se = course % 100 + 28
    info = "`" + "".join(map(chr, (d, m, h, sp, dc, se))) + code + table + comment
    return dest, info


class FakeTnc:
    def __init__(self, mycall: str, lat: float, lon: float, interval: float) -> None:
        self.mycall = mycall.upper()
        self.lat, self.lon = lat, lon
        self.interval = interval
        self.clients: set[asyncio.StreamWriter] = set()
        self.step = 0

    def frame(self, source: str, info: str, dest: str = "APRS", path: str = "WIDE1-1,WIDE2-1*") -> bytes:
        digis = [ax25.Address.parse(p) for p in path.split(",") if p]
        return ax25.encode_ui(
            ax25.Address.parse(source), ax25.Address.parse(dest), digis, info.encode("utf-8")
        )

    async def broadcast(self, raw: bytes) -> None:
        data = kiss.encode(raw)
        for w in list(self.clients):
            try:
                w.write(data)
                await w.drain()
            except OSError:
                self.clients.discard(w)

    def scripted_packets(self) -> list[bytes]:
        lat, lon = self.lat, self.lon
        t = self.step
        out: list[bytes] = []
        # Simulated digipeater (its own position beacon) and a fixed home station
        out.append(
            self.frame(
                "SIMDIG-1",
                f"!{aprs.format_lat(lat + 0.15)}/{aprs.format_lon(lon + 0.2)}#Sim digi",
                dest="APNU19",
            )
        )
        out.append(
            self.frame(
                "SIM1",
                f"={aprs.format_lat(lat + 0.05)}/{aprs.format_lon(lon - 0.08)}-Fake home station",
            )
        )
        # Mobile car driving a circle
        a = t / 10
        mlat, mlon = lat + 0.1 * math.sin(a), lon + 0.15 * math.cos(a)
        course = int((math.degrees(-a) + 360) % 360) or 360
        out.append(
            self.frame(
                "SIM2-9",
                f"!{aprs.format_lat(mlat)}/{aprs.format_lon(mlon)}>{course:03d}/045/A=001200 Mobile sim",
                dest="APDW18",
                path=DIGI_PATH,
            )
        )
        # Mic-E walker
        dest, info = encode_mic_e(lat - 0.04, lon + 0.03 + 0.002 * t, 90, 3, "/", "[", ">Walking^")
        out.append(self.frame("SIM3-7", info, dest=dest))
        # Weather station + status
        out.append(
            self.frame(
                "SIMWX",
                f"!{aprs.format_lat(lat - 0.1)}/{aprs.format_lon(lon - 0.12)}"
                f"_090/{5 + t % 7:03d}g{10 + t % 9:03d}t{60 + int(10 * math.sin(t / 6)):03d}"
                f"r000p000P000h{50 + t % 20:02d}b{10132 - t % 30:05d}",
            )
        )
        if t % 3 == 0:
            out.append(self.frame("SIM1", ">Monitoring 144.390"))
        # Object and item owned by SIM1
        out.append(
            self.frame(
                "SIM1",
                aprs.encode_object("NETCTRL", lat + 0.02, lon + 0.1, "/", "c", "Net control tonight 7pm"),
            )
        )
        # A misconfigured station: placeholder callsign and a weather program with no sensors.
        if t % 4 == 0:
            out.append(self.frame("NOCALL", "_11241804c000s255g255t3276r000p000P000h22b10140wDVP"))
        # A storm with wind radii, slowly tracking north-west.
        storm = aprs.encode_object("IDA", lat - 0.9 + t * 0.002, lon + 1.2 - t * 0.003, "\\", "@", "")
        out.append(self.frame("SIM1", storm + "315/012" + aprs.encode_storm("HC", 95, 115, 962, 25, 60, 90)))
        # An announcement and a group bulletin alongside the plain bulletins.
        if t % 3 == 0:
            out.append(self.frame("SIM1", aprs.encode_bulletin("A", "Club meeting first Tuesday 7pm, EOC")))
            out.append(self.frame("SIM1", aprs.encode_bulletin("1", "Spotter net active on 146.94", "WX")))
            out.append(
                self.frame(
                    "SIM2-9", aprs.encode_bulletin("1", "Marathon: aid station 3 needs water", "EVENT")
                )
            )
        # A weather-watch style polygon (multiline) and a plain area object.
        ring = [
            (lat + 0.25, lon - 0.3),
            (lat + 0.3, lon + 0.2),
            (lat + 0.05, lon + 0.35),
            (lat - 0.2, lon + 0.1),
            (lat - 0.15, lon - 0.25),
        ]  # noqa: E501
        out.append(
            self.frame(
                "SIM1",
                aprs.encode_object("WXWATCH", lat + 0.05, lon, "\\", "g", "HIGH WIND WATCH til 01:00")
                + aprs.encode_multiline(lat + 0.05, lon, ring, style="l", seq="SIM01"),
            )
        )
        out.append(
            self.frame(
                "SIM1",
                aprs.encode_object(
                    "FLOOD",
                    lat - 0.1,
                    lon + 0.15,
                    "\\",
                    "l",
                    aprs.encode_area("box", 0.09, 0.16, 1, filled=True) + "Road closed",  # noqa: E501
                ),
            )
        )
        if t % 2 == 0:
            out.append(
                self.frame(
                    "SIM2-9",
                    f"){'RALLY'}!{aprs.format_lat(lat - 0.07)}/" f"{aprs.format_lon(lon + 0.12)}nRally point",
                )
            )
        if t % 4 == 0:
            out.append(self.frame("SIM1", aprs.encode_bulletin("0", "Field day this weekend, all welcome")))
            out.append(
                self.frame("SIM1", aprs.encode_bulletin("1", "Repeater 146.94 down for service", "ARES"))
            )
            out.append(self.frame("SIMWX", aprs.encode_bulletin("A", "Severe weather spotter class Tue")))
        if t == 1:
            out.append(self.frame("SIM1", aprs.encode_message(self.mycall, "Hello from the fake TNC!", "1")))
        # Telemetry from SIM1, with its labels/units/scaling sent now and then
        if t % 6 == 1:
            for line in (
                "PARM.Battery,Temp,Solar,A4,A5,Door,Charging",
                "UNIT.V,C,W,,,open,on",
                "EQNS.0,0.1,0,0,0.5,-40,0,2,0,0,1,0,0,1,0",
                "BITS.11111111,Sim solar site",
            ):
                out.append(self.frame("SIM1", f":{'SIM1':<9}:{line}"))
        volts = 120 + int(8 * math.sin(t / 5))
        temp = 130 + int(20 * math.sin(t / 9))
        out.append(
            self.frame(
                "SIM1", f"T#{t % 1000:03d},{volts:03d},{temp:03d},{(t * 7) % 60:03d},000,000,{t % 2}1000000"
            )
        )
        if t == 2:
            out.append(self.frame("SIM2-9", aprs.encode_message(self.mycall, "?APRSP")))
        # Overheard traffic between two other stations
        if t % 5 == 2:
            out.append(self.frame("SIM2-9", aprs.encode_message("SIM1", f"Overheard test {t}", str(100 + t))))
        return out

    async def beacon_loop(self) -> None:
        while True:
            self.step += 1
            for raw in self.scripted_packets():
                await self.broadcast(raw)
                await asyncio.sleep(random.uniform(0.05, 0.3))
            await asyncio.sleep(self.interval)

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        peer = writer.get_extra_info("peername")
        print(f"client connected: {peer}", flush=True)
        self.clients.add(writer)
        decoder = kiss.KissDecoder()
        try:
            while data := await reader.read(4096):
                for _port, raw in decoder.feed(data):
                    await self.on_tx(raw)
        except OSError:
            pass
        finally:
            self.clients.discard(writer)
            print(f"client disconnected: {peer}", flush=True)

    async def on_tx(self, raw: bytes) -> None:
        frame = ax25.decode_frame(raw)
        pkt = aprs.parse_frame(frame)
        print(f"TX from client: {frame.source}>{frame.dest},{','.join(frame.path())}:{pkt.info}", flush=True)
        if pkt.type == "message" and pkt.addressee and pkt.addressee.upper() in SIM_CALLS:
            me = pkt.addressee.upper()
            await asyncio.sleep(0.5)
            if pkt.msgno:
                await self.broadcast(self.frame(me, aprs.encode_ack(pkt.source, pkt.msgno)))
            await asyncio.sleep(1.0)
            reply = aprs.encode_message(pkt.source, f"Echo: {pkt.text}", str(random.randint(200, 999)))
            await self.broadcast(self.frame(me, reply))


async def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=8001)
    ap.add_argument("--mycall", default="N0CALL", help="the client's MYCALL, to send it messages")
    ap.add_argument("--lat", type=float, default=39.8)
    ap.add_argument("--lon", type=float, default=-98.6)
    ap.add_argument("--interval", type=float, default=10.0, help="seconds between beacon rounds")
    args = ap.parse_args()
    tnc = FakeTnc(args.mycall, args.lat, args.lon, args.interval)
    server = await asyncio.start_server(tnc.handle, args.host, args.port)
    print(f"Fake KISS TNC listening on {args.host}:{args.port}", flush=True)
    async with server:
        await asyncio.gather(server.serve_forever(), tnc.beacon_loop())


if __name__ == "__main__":
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(main())
