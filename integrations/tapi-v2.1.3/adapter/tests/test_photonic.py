"""Unit conversions and enumerations between the twin's v2.6.0 and v2.1.3."""

from __future__ import annotations

from tapi213 import photonic as ph


def test_frequencies() -> None:
    # v2.6.0 counts Hz, v2.1.3 MHz; both uint64, written as strings.
    assert ph.hz_to_mhz(191_334_375_000_000) == "191334375"
    assert ph.hz_to_mhz("191334375499999") == "191334375"
    assert ph.hz_to_mhz("191334375500000") == "191334376"
    assert ph.mhz_to_hz("191334375") == "191334375000000"


def test_power() -> None:
    # The twin's channel-output-power is in 0.01 dBm; v2.1.3's total-power in
    # dBm with seven fraction digits.
    assert ph.centi_dbm_to_dbm("150") == "1.5"
    assert ph.centi_dbm_to_dbm(-325) == "-3.25"
    assert ph.centi_dbm_to_dbm("0") == "0.0"
    assert ph.dbm_to_centi_dbm("1.5") == "150.0"
    assert ph.dbm_to_centi_dbm("-0.0123") == "-1.23"


def test_frequency_constraint() -> None:
    twin = {
        "adjustment-granularity": "tapi-photonic-media:ADJUSTMENT_GRANULARITY_G_6_25GHZ",
        "grid-type": "GRID_TYPE_FLEX",
    }
    assert ph.frequency_constraint(twin) == {"adjustment-granularity": "G_6_25GHZ", "grid-type": "FLEX"}
    assert ph.frequency_constraint({"grid-type": "GRID_TYPE_SOMETHING_NEW"}) == {}
    assert ph.frequency_constraint(None) == {}


def test_modulations() -> None:
    # v2.1.3 names the constellation; the twin's formats are dual-polarisation.
    assert ph.MODULATION == {"QPSK": "MT_DP-QPSK", "16QAM": "MT_DP-QAM16"}
    assert ph.MODULATION_213["MT_DP-QAM16"] == "16QAM"
    # v2.1.3 has no 64QAM: such a lightpath reports UNDEFINED.
    assert "MT_DP-QAM64" not in ph.MODULATION_213
    assert ph.UNDEFINED_MODULATION == "UNDEFINED"


def test_service_qualifiers_are_one_lightpaths_layers() -> None:
    names = {q.split("_QUALIFIER_")[1] for q in ph.SERVICE_QUALIFIERS}
    assert names == {"OTSi", "OTSiA", "OTSiMC", "MC", "NMC", "OCH"}
