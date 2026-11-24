"""KISS framing (as spoken by Direwolf, soundmodems and hardware TNCs over TCP).

Only the standard library is used so this module can also run outside the
container (see ``scripts/fake_tnc.py``).
"""

from __future__ import annotations

FEND = 0xC0
FESC = 0xDB
TFEND = 0xDC
TFESC = 0xDD

CMD_DATA = 0x00


def escape(data: bytes) -> bytes:
    out = bytearray()
    for b in data:
        if b == FEND:
            out += bytes((FESC, TFEND))
        elif b == FESC:
            out += bytes((FESC, TFESC))
        else:
            out.append(b)
    return bytes(out)


def encode(frame: bytes, port: int = 0) -> bytes:
    """Wrap an AX.25 frame in a KISS data frame for the given TNC port."""
    if not 0 <= port <= 15:
        raise ValueError("KISS port must be 0-15")
    return bytes((FEND, (port << 4) | CMD_DATA)) + escape(frame) + bytes((FEND,))


class KissDecoder:
    """Incremental decoder: feed it bytes from the socket, get frames back."""

    def __init__(self, max_frame: int = 4096) -> None:
        self._buf = bytearray()
        self._in_frame = False
        self._escaped = False
        self._max = max_frame

    def feed(self, data: bytes) -> list[tuple[int, bytes]]:
        """Return a list of ``(port, ax25_frame)`` for every complete data frame."""
        frames: list[tuple[int, bytes]] = []
        for b in data:
            if b == FEND:
                if self._in_frame and self._buf:
                    frame = self._finish()
                    if frame is not None:
                        frames.append(frame)
                self._buf.clear()
                self._in_frame = True
                self._escaped = False
                continue
            if not self._in_frame:
                continue
            if self._escaped:
                self._escaped = False
                if b == TFEND:
                    b = FEND
                elif b == TFESC:
                    b = FESC
                # Anything else after FESC is a protocol error; keep the byte.
            elif b == FESC:
                self._escaped = True
                continue
            self._buf.append(b)
            if len(self._buf) > self._max:
                # Runaway frame (missing FEND); drop it.
                self._buf.clear()
                self._in_frame = False
        return frames

    def _finish(self) -> tuple[int, bytes] | None:
        cmd_byte = self._buf[0]
        port, cmd = cmd_byte >> 4, cmd_byte & 0x0F
        if cmd != CMD_DATA or len(self._buf) < 2:
            return None
        return port, bytes(self._buf[1:])
