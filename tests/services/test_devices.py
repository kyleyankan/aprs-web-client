from app.services import aprs
from app.services.devices import identify
from app.services.packet_info import is_alias, path_hops, used_digis
from scripts.fake_tnc import encode_mic_e


def test_tocall_identification() -> None:
    assert identify("APDW18") == "Dire Wolf 1.8"
    assert identify("APDR16") == "APRSdroid 1.6"
    assert identify("APAT51-1") == "AnyTone AT-D578UV"
    assert identify("APY400") == "Yaesu FTM-400DR"
    assert identify("APZWEB") == "this web client"
    assert identify("APXYZ1") == "Xastir"
    assert identify("APQQQQ") == "unknown APRS software"
    assert identify("BEACON") is None


def test_mic_e_identification() -> None:
    dest, info = encode_mic_e(40.0, -75.0, 90, 10, "/", ">", "]Hello=")
    pkt = aprs.parse("N1ABC-9", dest, [], info)
    assert pkt.comment == "Hello"
    assert identify(pkt.dest, pkt.extra) == "Kenwood TM-D710"
    dest, info = encode_mic_e(40.0, -75.0, 90, 10, "/", ">", "`Mobile_0")
    pkt = aprs.parse("N1ABC-9", dest, [], info)
    assert (pkt.comment, identify(pkt.dest, pkt.extra)) == ("Mobile", "Yaesu FT3D")
    dest, info = encode_mic_e(40.0, -75.0, 90, 10, "/", ">", ">Walking^")
    pkt = aprs.parse("N1ABC-9", dest, [], info)
    assert (pkt.comment, identify(pkt.dest, pkt.extra)) == ("Walking", "Kenwood TH-D74")


def test_path_analysis() -> None:
    assert is_alias("WIDE2-1") and is_alias("WIDE1") and is_alias("qAR") and not is_alias("WA3NOA-5")
    hops = path_hops("WA3NOA-5,K3TU*,WIDE2-1")
    assert [h["used"] for h in hops] == [True, True, False]
    assert used_digis("WA3NOA-5,K3TU*,WIDE2-1") == ["WA3NOA-5", "K3TU"]
    assert used_digis("WIDE1-1,WIDE2-1") == []  # heard direct
    assert used_digis("WA3NOA-5,WIDE1*,WIDE2-1") == ["WA3NOA-5"]
