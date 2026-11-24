import pytest
from pydantic import ValidationError

from app.core.config import Settings
from app.services.station_config import StationConfig


def base() -> StationConfig:
    return StationConfig.from_settings(
        Settings(mycall="n1abc-1", tnc_host="10.0.0.5", tnc_port=9001, aprs_path="WIDE1-1,WIDE2-1")
    )


def test_from_settings_and_tx_configured() -> None:
    c = base()
    assert (c.mycall, c.beacon_enabled) == ("N1ABC-1", False)
    assert [(t.id, t.host, t.port, t.transmit) for t in c.tncs] == [("tnc1", "10.0.0.5", 9001, True)]
    assert c.tx_configured
    assert not StationConfig.from_settings(Settings(mycall="N0CALL")).tx_configured


def test_round_trip_through_storage_rows() -> None:
    c = StationConfig.model_validate(
        base().model_dump()
        | {"beacon_enabled": True, "beacon_lat": 40.5, "beacon_lon": -75.25, "beacon_comment": "hi"}
    )
    again = base().merged(c.to_rows())
    assert again == c


def test_bad_stored_values_fall_back_to_defaults() -> None:
    b = base()
    assert b.merged({"cfg.tncs": "not json"}) == b
    assert b.merged({"cfg.tncs": '[{"id": "x", "host": "bad host", "port": 1}]'}) == b
    assert b.merged({"cfg.mycall": "WAY-TOO-LONG"}) == b


def test_validation() -> None:
    d = base().model_dump()
    with pytest.raises(ValidationError):
        StationConfig.model_validate(d | {"mycall": "N1ABC-99"})
    with pytest.raises(ValidationError):
        StationConfig.model_validate(d | {"aprs_path": ",".join(["WIDE1-1"] * 9)})
    with pytest.raises(ValidationError):
        StationConfig.model_validate(d | {"beacon_symbol_table": "x"})
    ok = StationConfig.model_validate(d | {"aprs_path": " wide1-1 , wide2-2 ", "beacon_comment": "a|b~c"})
    assert ok.aprs_path == "WIDE1-1,WIDE2-2" and ok.beacon_comment == "abc"


def test_multiple_tncs_round_trip_and_validation() -> None:
    d = base().model_dump()
    two = d | {
        "tncs": [
            {"id": "tnc1", "name": "2m Direwolf", "host": "10.0.0.5", "port": 9001},
            {
                "id": "rx2",
                "name": "RX only",
                "host": "10.0.0.6",
                "port": 8001,
                "kiss_port": 1,
                "transmit": False,
            },
        ]
    }
    c = StationConfig.model_validate(two)
    assert base().merged(c.to_rows()) == c
    with pytest.raises(ValidationError):  # duplicate id
        StationConfig.model_validate(two | {"tncs": [two["tncs"][0], two["tncs"][0] | {"port": 1}]})
    with pytest.raises(ValidationError):  # same address twice
        StationConfig.model_validate(two | {"tncs": [two["tncs"][0], two["tncs"][0] | {"id": "b"}]})
    with pytest.raises(ValidationError):
        StationConfig.model_validate(two | {"tncs": [two["tncs"][0] | {"id": "Bad Id!"}]})


def test_legacy_single_tnc_rows_upgrade() -> None:
    legacy = {
        "cfg.mycall": "N1ABC-1",
        "cfg.tnc_host": "192.168.1.50",
        "cfg.tnc_port": "9001",
        "cfg.tnc_kiss_port": "0",
    }
    c = base().merged(legacy)
    assert [(t.id, t.host, t.port, t.enabled, t.transmit) for t in c.tncs] == [
        ("tnc1", "192.168.1.50", 9001, True, True)
    ]


def test_aprs_is_filter_validation() -> None:
    d = base().model_dump()

    def conn(flt: str) -> dict[str, object]:
        return d | {
            "tncs": [
                {"id": "is1", "kind": "aprsis", "host": "rotate.aprs2.net", "port": 14580, "filter": flt}
            ]
        }

    for good in ("", "100", "r/40.1/-75.3/100", "r/40.1/-75.3/100  p/K3 -t/w", "m/50"):
        assert StationConfig.model_validate(conn(good)).tncs[0].filter == " ".join(good.split())
    for bad in ("0", "5000", "100km", "within 100", "r 40 -75 100"):
        with pytest.raises(ValidationError):
            StationConfig.model_validate(conn(bad))
