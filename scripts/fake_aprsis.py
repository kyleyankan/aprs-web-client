"""A fake APRS-IS server for trying the APRS-IS connection offline.

    python scripts/fake_aprsis.py --port 14580

Accepts any login (any passcode other than -1 is "verified"), then sends a
few simulated internet-only stations and prints whatever the client sends.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import math
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.services import aprs  # noqa: E402


async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, lat: float, lon: float) -> None:
    writer.write(b"# fake-aprsis 0.1\r\n")
    login = (await reader.readline()).decode().strip()
    print(f"login: {login}", flush=True)
    parts = login.split()
    call = parts[1] if len(parts) > 1 else "N0CALL"
    ok = "pass -1" not in login
    writer.write(f"# logresp {call} {'verified' if ok else 'unverified'}, server FAKE\r\n".encode())
    await writer.drain()

    async def feed() -> None:
        t = 0
        while True:
            t += 1
            pos = f"{aprs.format_lat(lat + 0.3)}/{aprs.format_lon(lon + 0.4 + 0.01 * math.sin(t))}"
            lines = [
                "# keepalive",
                f"NET1>APDR16,TCPIP*,qAC,T2FAKE:={pos}$Phone on APRSdroid",
                f"NET2-9>APAT51,WIDE1-1,WIDE2-1,qAR,IGATE-10:!{aprs.format_lat(lat + 0.25)}/"
                f"{aprs.format_lon(lon - 0.3)}>Heard by a far iGate",
                f"IGATE-10>APDW18,TCPIP*,qAC,T2FAKE:!{aprs.format_lat(lat + 0.2)}I"
                f"{aprs.format_lon(lon - 0.25)}&iGate",
            ]
            for line in lines:
                writer.write((line + "\r\n").encode())
            await writer.drain()
            await asyncio.sleep(8)

    task = asyncio.create_task(feed())
    try:
        while raw := await reader.readline():
            print(f"from client: {raw.decode().rstrip()}", flush=True)
    except OSError:
        pass
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError, OSError):
            await task


async def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", type=int, default=14580)
    ap.add_argument("--lat", type=float, default=39.8)
    ap.add_argument("--lon", type=float, default=-98.6)
    args = ap.parse_args()
    server = await asyncio.start_server(lambda r, w: handle(r, w, args.lat, args.lon), "0.0.0.0", args.port)
    print(f"Fake APRS-IS listening on port {args.port}", flush=True)
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(main())
