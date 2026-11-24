"""AX.25 UI frame encoding/decoding (enough for APRS). Standard library only."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

CONTROL_UI = 0x03
PID_NO_L3 = 0xF0

_CALL_RE = re.compile(r"^([A-Z0-9]{1,6})(?:-(\d{1,2}))?$")


class Ax25Error(ValueError):
    pass


@dataclass(frozen=True)
class Address:
    call: str
    ssid: int = 0
    repeated: bool = False  # the H bit on digipeater addresses

    @classmethod
    def parse(cls, text: str) -> Address:
        """Parse ``CALL-SSID`` (optionally with a trailing ``*``)."""
        repeated = text.endswith("*")
        text = text.rstrip("*").strip().upper()
        m = _CALL_RE.match(text)
        if not m:
            raise Ax25Error(f"invalid AX.25 address: {text!r}")
        ssid = int(m.group(2) or 0)
        if ssid > 15:
            raise Ax25Error(f"SSID out of range: {text!r}")
        return cls(m.group(1), ssid, repeated)

    def __str__(self) -> str:
        return self.call if self.ssid == 0 else f"{self.call}-{self.ssid}"


@dataclass
class Ax25Frame:
    dest: Address
    source: Address
    digis: list[Address] = field(default_factory=list)
    control: int = CONTROL_UI
    pid: int | None = PID_NO_L3
    info: bytes = b""

    @property
    def is_ui(self) -> bool:
        return self.control == CONTROL_UI and self.pid == PID_NO_L3

    def path(self) -> list[str]:
        """Digipeater path, with ``*`` after the last digi that repeated it."""
        last = max((i for i, d in enumerate(self.digis) if d.repeated), default=-1)
        return [str(d) + ("*" if i == last else "") for i, d in enumerate(self.digis)]


def _encode_address(addr: Address, *, last: bool, high_bit: bool) -> bytes:
    call = addr.call.upper().ljust(6)
    if len(call) != 6:
        raise Ax25Error(f"callsign too long: {addr.call!r}")
    out = bytearray((ord(c) << 1) & 0xFE for c in call)
    ssid_byte = 0x60 | ((addr.ssid & 0x0F) << 1)
    if high_bit:
        ssid_byte |= 0x80
    if last:
        ssid_byte |= 0x01
    out.append(ssid_byte)
    return bytes(out)


def _decode_address(chunk: bytes) -> tuple[Address, bool, bool]:
    call = "".join(chr(b >> 1) for b in chunk[:6]).strip()
    ssid_byte = chunk[6]
    return (
        Address(call, (ssid_byte >> 1) & 0x0F),
        bool(ssid_byte & 0x80),
        bool(ssid_byte & 0x01),
    )


def encode_ui(source: Address, dest: Address, digis: list[Address], info: bytes) -> bytes:
    if len(digis) > 8:
        raise Ax25Error("at most 8 digipeaters")
    out = bytearray()
    # AX.25 v2 command frame: C bit set on destination, clear on source.
    out += _encode_address(dest, last=False, high_bit=True)
    out += _encode_address(source, last=not digis, high_bit=False)
    for i, d in enumerate(digis):
        out += _encode_address(d, last=i == len(digis) - 1, high_bit=d.repeated)
    out += bytes((CONTROL_UI, PID_NO_L3))
    out += info
    return bytes(out)


def decode_frame(data: bytes) -> Ax25Frame:
    addrs: list[tuple[Address, bool]] = []
    pos = 0
    while True:
        if pos + 7 > len(data):
            raise Ax25Error("truncated address field")
        addr, high, last = _decode_address(data[pos : pos + 7])
        addrs.append((addr, high))
        pos += 7
        if last:
            break
        if len(addrs) >= 10:
            raise Ax25Error("too many addresses")
    if len(addrs) < 2:
        raise Ax25Error("missing source address")
    if pos >= len(data):
        raise Ax25Error("missing control field")
    control = data[pos]
    pos += 1
    pid: int | None = None
    # I frames and UI frames carry a PID byte.
    if control & 0x01 == 0 or (control & 0xEF) == CONTROL_UI:
        if pos >= len(data):
            raise Ax25Error("missing PID")
        pid = data[pos]
        pos += 1
    dest = addrs[0][0]
    source = addrs[1][0]
    digis = [Address(a.call, a.ssid, high) for a, high in addrs[2:]]
    return Ax25Frame(dest, source, digis, control & 0xEF, pid, data[pos:])
