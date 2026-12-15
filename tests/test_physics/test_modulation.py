"""The modulation table's excess kurtosis Φ, which scales the EGN backend's
modulation-format correction of the cross-channel NLI."""

from __future__ import annotations

import pytest

from twinlight.physics.modulation import (
    MODULATION_TABLE,
    ModulationFormat,
    get_params,
    square_qam_excess_kurtosis,
)


class TestExcessKurtosis:
    @pytest.mark.parametrize(("bits", "expected"), [
        # Poggiolini et al., JLT 33(2):459 (2015), after Eq. 3: Φ = 1, 17/25
        # and 13/21 for PM-QPSK, PM-16QAM and PM-64QAM, with the sign that
        # makes G_EGN = G_GN − G_corr; Semrau et al., JLT 37(19):5122 (2019),
        # Table I: −1, −0.6800, −0.6190 (and −0.6050 for 256-QAM) with
        # Φ = E|X|⁴/E²|X|² − 2.
        (2, -1.0),
        (4, -17 / 25),
        (6, -13 / 21),
    ])
    def test_matches_the_published_values(self, bits: int, expected: float) -> None:
        assert square_qam_excess_kurtosis(bits) == pytest.approx(expected, rel=1e-15)

    def test_tends_to_the_continuous_uniform_square(self) -> None:
        """Semrau Table I: 256-QAM −0.6050, ∞-QAM −0.6, given to three
        decimals. Closed form for L levels per axis:
        3(3L² − 7)/(10(L² − 1)) − 3/2, −0.60471 for 256-QAM."""
        assert square_qam_excess_kurtosis(8) == pytest.approx(-0.605, abs=5e-4)
        assert square_qam_excess_kurtosis(20) == pytest.approx(-0.6, abs=1e-5)
        values = [square_qam_excess_kurtosis(bits) for bits in (2, 4, 6, 8, 10)]
        assert values == sorted(values)  # denser QAM: closer to Gaussian

    @pytest.mark.parametrize("bits", [0, 1, 3, 5])
    def test_rejects_formats_that_are_not_square_qam(self, bits: int) -> None:
        with pytest.raises(ValueError, match="square QAM"):
            square_qam_excess_kurtosis(bits)

    def test_every_format_in_the_table_carries_its_constellation_value(self) -> None:
        assert set(MODULATION_TABLE) == set(ModulationFormat)
        for params in MODULATION_TABLE.values():
            assert params.excess_kurtosis == square_qam_excess_kurtosis(params.bits_per_symbol)
        assert get_params(ModulationFormat.DP_QPSK).excess_kurtosis == -1.0
