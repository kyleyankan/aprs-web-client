"""Best-effort identification of the radio or software that sent a packet.

APRS software announces itself in the AX.25 destination ("tocall"), e.g.
APDW18 = Dire Wolf 1.8. Mic-E packets use the destination for position, so
radios identify themselves with a type character and a short suffix in the
comment instead. This is a curated offline subset of the community
aprs-deviceid database; unknown codes are reported as such.
"""

from __future__ import annotations

import re

# Mic-E: type char -> {suffix: device}. "" suffix = no suffix present.
MICE_SUFFIXES: dict[str, dict[str, str]] = {
    ">": {"=": "Kenwood TH-D72", "^": "Kenwood TH-D74", "&": "Kenwood TH-D75", "": "Kenwood TH-D7A"},
    "]": {"=": "Kenwood TM-D710", "": "Kenwood TM-D700"},
    "`": {
        "_ ": "Yaesu VX-8",
        '_"': "Yaesu FTM-350",
        "_#": "Yaesu VX-8G",
        "_$": "Yaesu FT1D",
        "_%": "Yaesu FTM-400DR",
        "_)": "Yaesu FTM-100D",
        "_(": "Yaesu FT2D",
        "_0": "Yaesu FT3D",
        "_1": "Yaesu FTM-300D",
        "_2": "Yaesu FTM-200D",
        "_3": "Yaesu FT5D",
        "_5": "Yaesu FTM-500D",
        "(5": "AnyTone D578UV",
        "(8": "AnyTone D878UV",
        "": "Mic-E radio",
    },
    "'": {"|3": "Byonics TinyTrak3", "|4": "Byonics TinyTrak4", "": "Mic-E tracker"},
    " ": {"": "Original Mic-E"},
}

# Tocall prefixes, longest match wins. Values may use {v} for a version
# built from the remaining characters (e.g. APDW18 -> "1.8").
TOCALLS: dict[str, str] = {
    "APDW": "Dire Wolf {v}",
    "APDR": "APRSdroid {v}",
    "APAT": "AnyTone radio",
    "APAT51": "AnyTone AT-D578UV",
    "APAT81": "AnyTone AT-D878UV",
    "APK0": "Kenwood TH-D7",
    "APK1": "Kenwood TM-D700",
    "APK003": "Kenwood TH-D72",
    "APK004": "Kenwood TH-D74",
    "APK005": "Kenwood TH-D75",
    "APKD": "Kenwood TM-D710",
    "APY01D": "Yaesu FT1D",
    "APY02D": "Yaesu FT2D",
    "APY03D": "Yaesu FT3D",
    "APY05D": "Yaesu FT5D",
    "APY100": "Yaesu FTM-100D",
    "APY200": "Yaesu FTM-200D",
    "APY300": "Yaesu FTM-300D",
    "APY350": "Yaesu FTM-350",
    "APY400": "Yaesu FTM-400DR",
    "APY500": "Yaesu FTM-500D",
    "APY": "Yaesu radio",
    "APBT62": "BTech DMR 6x2",
    "APX": "Xastir",
    "APU2": "UI-View",
    "APWW": "APRSIS32",
    "APWM": "APRSISCE",
    "APAGW": "AGWtracker",
    "APJI": "jAPRSIgate",
    "APJY": "YAAC",
    "APRX": "aprx",
    "APMI": "Microsat WX3in1",
    "APOT": "Argent OpenTracker",
    "APTT": "Byonics TinyTrak",
    "APT3": "Byonics TinyTrak3",
    "APT4": "Byonics TinyTrak4",
    "APN3": "Kantronics KPC-3",
    "APN9": "Kantronics KPC-9612",
    "APNU": "UIdigi",
    "APLRG": "LoRa APRS iGate",
    "APLRT": "LoRa APRS tracker",
    "APLG": "LoRa APRS gateway",
    "APLT": "LoRa APRS tracker",
    "APBM": "BrandMeister DMR",
    "APDG": "ircDDB D-Star gateway",
    "APDI": "DIXPRS",
    "APTW": "Byonics WXTrak",
    "APMT": "Micro-Trak",
    "APHT": "HamHUD",
    "APOA": "OpenAPRS app",
    "APIC": "PICiGATE",
    "APNW": "SQ3FYK WX digi",
    "APZWEB": "this web client",
    "APZ": "experimental software",
    "APRS": "generic / unspecified",
    "AP": "unknown APRS software",
}

# Tocalls of LoRa APRS trackers, iGates and digipeaters (433 MHz and the like, not 1200-baud
# packet), from the same database.  Used to tell which of your radios could have heard a packet.
LORA_TOCALLS: tuple[str, ...] = (
    "APLAB0", "APLDAG", "APLDG", "APLDH", "APLDI", "APLDL", "APLDM", "APLER", "APLES", "APLETK",
    "APLFG", "APLFL", "APLG", "APLHB9", "APLHI", "APLHM", "APLHT", "APLIF", "APLJR", "APLLT",
    "APLO", "APLP1", "APLPIK", "APLPS", "APLRF", "APLRG", "APLRT", "APLT", "APLU0", "APLU1",
    "APLUL", "APLVGL", "APLXY", "APLZA", "APLZX", "APEP", "APJMF2", "APRFG", "APSFLG", "APSFTL",
)  # fmt: skip

_VERSION_RE = re.compile(r"^(\d)(\d+)$")


def _version(rest: str) -> str:
    m = _VERSION_RE.match(rest)
    return f"{m.group(1)}.{m.group(2)}" if m else rest


def identify(dest: str, extra: dict[str, str] | None = None) -> str | None:
    """Return a human-readable device/software name, or None if unknown."""
    extra = extra or {}
    if "mice_type" in extra:
        table = MICE_SUFFIXES.get(extra["mice_type"], {})
        return table.get(extra.get("mice_suffix", ""), table.get("")) or "Mic-E radio"
    call = dest.split("-")[0].upper()
    for prefix in sorted(TOCALLS, key=len, reverse=True):
        if call.startswith(prefix):
            name = TOCALLS[prefix]
            return name.format(v=_version(call[len(prefix) :])).strip()
    return None


def is_lora(dest: str) -> bool:
    """Was this packet sent by a LoRa APRS device, going by its destination address?"""
    return dest.split("-")[0].upper().startswith(LORA_TOCALLS)
