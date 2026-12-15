"""The modulation-format (EGN) correction of the cross-channel NLI.

Semrau, Sillekens, Killey, Bayvel, JLT 37(19):5122 (2019), Eqs. 8–12, 14
and 15 without ISRS; its large-spacing limit is Poggiolini et al., JLT
33(2):459 (2015), Eq. 2. The closed forms are checked against the source's
own integrals evaluated numerically here (scipy/numpy, tests only), with
the tolerance each approximation deserves, not one tuned to pass.
"""

from __future__ import annotations

import itertools
import math

import numpy as np
import pytest
from scipy import integrate

from twinlight.physics.egn_kernel import (
    UNDISPERSED_CORRECTION_RATIO,
    FiberSpan,
    Neighbour,
    RunFiber,
    asymptotic_correction_power,
    cross_channel_correction,
    cross_channel_nli_power,
    db_per_km_to_neper_per_m,
    single_span_correction_power,
)
from twinlight.physics.modulation import ModulationFormat, get_params

QPSK = get_params(ModulationFormat.DP_QPSK).excess_kurtosis
QAM16 = get_params(ModulationFormat.DP_16QAM).excess_kurtosis
QAM64 = get_params(ModulationFormat.DP_64QAM).excess_kurtosis
BAUD = 32e9


def _fiber(length_km: float = 80.0, loss_db_per_km: float = 0.2) -> FiberSpan:
    return FiberSpan(length_m=length_km * 1e3,
                     attenuation_neper_per_m=db_per_km_to_neper_per_m(loss_db_per_km))


def _power_alpha(fiber: FiberSpan) -> float:
    """Semrau's α: the power attenuation, twice the kernel's field α."""
    return 2.0 * fiber.attenuation_neper_per_m


def _l_eff(fiber: FiberSpan) -> float:
    alpha = _power_alpha(fiber)
    return (1.0 - math.exp(-alpha * fiber.length_m)) / alpha


def _gamma_tilde(fiber: FiberSpan, phi: float, pump_w: float, cut_w: float,
                 pump_bandwidth_hz: float) -> float:
    """γ̃ of Semrau Eq. 5, (P_k/P_i)² (80/81) γ² Φ / B_k, times P_i³ so that
    γ̃ · (integral) is a power."""
    return ((pump_w / cut_w) ** 2 * 80 / 81 * fiber.gamma_per_w_per_m**2 * phi
            / pump_bandwidth_hz * cut_w**3)


class TestGaussianPumps:
    def test_a_gaussian_pump_needs_no_correction(self) -> None:
        fiber = _fiber()
        pump = Neighbour(50e9, 1e-3, BAUD)
        assert single_span_correction_power(fiber, 1e-3, BAUD, pump, 0.0) == 0.0
        assert asymptotic_correction_power(fiber, 1e-3, pump, 0.0) == 0.0
        run = [RunFiber(fiber, 1e-3, 1e-3)] * 3
        assert cross_channel_correction(run, BAUD, 50e9, BAUD, 0.0, pump_undispersed=True) == 0.0

    def test_the_correction_is_linear_in_phi_and_negative_for_qam(self) -> None:
        fiber = _fiber()
        pump = Neighbour(100e9, 2e-3, BAUD)
        for term in (
            lambda phi: single_span_correction_power(fiber, 1e-3, BAUD, pump, phi),
            lambda phi: asymptotic_correction_power(fiber, 1e-3, pump, phi),
        ):
            assert term(QPSK) < term(QAM16) < term(QAM64) < 0.0
            assert term(QAM16) == pytest.approx(QAM16 / QPSK * term(QPSK), rel=1e-14)

    def test_an_impossible_kurtosis_is_refused(self) -> None:
        with pytest.raises(ValueError, match="impossible"):
            asymptotic_correction_power(_fiber(), 1e-3, Neighbour(50e9, 1e-3, BAUD), -1.2)


class TestAsymptoticTerm:
    @pytest.mark.parametrize("offset_hz", [0.5e12, 1e12, 2e12, 4e12, -1e12])
    def test_large_spacing_limit_is_poggiolini_2015(self, offset_hz: float) -> None:
        """For |Δf| ≫ B_k Semrau Eq. 12 tends to Poggiolini 2015 Eq. 2 for one
        pump, (40/81) Φ γ² L_eff² P_i P_k² / (π |β₂| L_s B_k |Δf|). Expanding
        the bracket in x = B_k/(2|Δf|) gives the ratio 1 − x/3 + x²/3 − …,
        so the residual after the first-order term is bounded by x²/3."""
        fiber = _fiber(100.0)
        cut_w, pump_w = 1e-3, 2e-3
        ours = asymptotic_correction_power(fiber, cut_w, Neighbour(offset_hz, pump_w, BAUD), QPSK)
        poggiolini = (40 / 81 * QPSK * fiber.gamma_per_w_per_m**2 * _l_eff(fiber) ** 2
                      * cut_w * pump_w**2
                      / (math.pi * fiber.beta2_s2_per_m * fiber.length_m * BAUD * abs(offset_hz)))
        x = BAUD / (2 * abs(offset_hz))
        assert ours / poggiolini == pytest.approx(1 - x / 3, abs=x**2 / 3)

    @pytest.mark.parametrize("offset_hz", [50e9, 160e9])
    def test_is_the_slope_of_semrau_eq7_for_many_spans(self, offset_hz: float) -> None:
        """Semrau Eq. 10: η_a = γ̃ |μ(f_i)|² · lim ∂C_n/∂n, with C_n of Eq. 7.
        C_n is integrated numerically on a fine grid at n = 100 and 200; the
        slope between them converges as O(1/n), and is within 1e-3 of the
        closed form here (1e-5 and 2e-4 measured)."""
        fiber = _fiber(80.0)
        phi = 4 * math.pi**2 * fiber.beta2_s2_per_m * fiber.length_m   # Eq. 4's φ (β₃ = 0)
        a, b = phi * BAUD / 2, phi * offset_hz                          # sinc(m a f₁) e^{j m b f₁}
        # Dimensionless: f₁ = u / a, so C_n = Ĉ_n(b/a) / a.
        r, step, u_max = b / a, 1e-4, 40.0
        u = np.arange(step / 2, u_max, step)       # the integrand is even in u
        partial = np.zeros_like(u, dtype=complex)
        c_n = {}
        for m in range(1, 201):
            partial += np.sin(m * u) / (m * u) * np.exp(1j * m * r * u)
            if m in (100, 200):
                c_n[m] = 2.0 * float(np.sum(np.abs(partial) ** 2) * step) / a
        slope = (c_n[200] - c_n[100]) / 100
        cut_w, pump_w = 1e-3, 1e-3
        expected = _gamma_tilde(fiber, QPSK, pump_w, cut_w, BAUD) * _l_eff(fiber) ** 2 * slope
        ours = asymptotic_correction_power(fiber, cut_w, Neighbour(offset_hz, pump_w, BAUD), QPSK)
        assert ours == pytest.approx(expected, rel=1e-3)

    def test_needs_a_pump_beside_the_channel(self) -> None:
        with pytest.raises(ValueError, match="overlaps"):
            asymptotic_correction_power(_fiber(), 1e-3, Neighbour(10e9, 1e-3, BAUD), QPSK)
        # At 2|Δf| = B_k exactly the bracket's logarithmic term vanishes.
        edge = asymptotic_correction_power(_fiber(), 1e-3, Neighbour(16e9, 1e-3, BAUD), QPSK)
        assert edge < 0.0 and math.isfinite(edge)


class TestSingleSpanTerm:
    @pytest.mark.parametrize("length_km", [80.0, 100.0, 120.0])
    @pytest.mark.parametrize("offset_hz", [50e9, 200e9, -1e12])
    def test_against_semrau_eq9_with_the_exact_link_function(
        self, length_km: float, offset_hz: float,
    ) -> None:
        """Semrau Eq. 9 integrated numerically with the exact single-span
        link function, |μ|² = (1 − 2e cos(φ f₁ L) + e²)/(α² + φ² f₁²),
        e = exp(−αL), φ = 4π²|Δf||β₂|. The closed form is the lossy-span
        limit scaled by (α L_eff)², i.e. the numerator (1 − e)²: it is never
        above the exact integral and never below (1 − e)²/(1 + e)² of it.
        The cosine averages out over the band, so the exact numerator is
        about 1 + e² and the closed form is about 2e low (4.9 % at 80 km,
        2.0 % at 100 km, 0.8 % at 120 km)."""
        fiber = _fiber(length_km)
        alpha, length = _power_alpha(fiber), fiber.length_m
        e = math.exp(-alpha * length)
        phi = 4 * math.pi**2 * abs(offset_hz) * fiber.beta2_s2_per_m

        def link_squared(f1: float) -> float:
            return (1 - 2 * e * math.cos(phi * f1 * length) + e * e) / (alpha**2 + (phi * f1) ** 2)

        integral, error = integrate.quad(link_squared, -BAUD / 2, BAUD / 2, limit=2000,
                                         points=[0.0])
        assert error < 1e-6 * integral  # far below the 2e being measured
        cut_w, pump_w = 1e-3, 3e-3
        exact = _gamma_tilde(fiber, QPSK, pump_w, cut_w, BAUD) * integral
        ours = single_span_correction_power(fiber, cut_w, BAUD, Neighbour(offset_hz, pump_w, BAUD),
                                            QPSK)
        ratio = ours / exact
        assert (1 - e) ** 2 / (1 + e) ** 2 <= ratio <= 1.0
        assert 1 - ratio == pytest.approx(2 * e, rel=0.05)

    def test_ratio_to_the_gn_term_is_set_by_the_spectral_shapes(self) -> None:
        """Both terms scale as L_eff² on the lossy-span shape, so the ratio
        does not depend on the span length; far from the channel it is
        (5/6)Φ (Semrau Eq. 16)."""
        def ratio(length_km: float, offset_hz: float) -> float:
            fiber, pump = _fiber(length_km), Neighbour(offset_hz, 1e-3, BAUD)
            return (single_span_correction_power(fiber, 1e-3, BAUD, pump, QPSK)
                    / cross_channel_nli_power(fiber, 1e-3, BAUD, [pump]))

        for offset_hz in (50e9, 400e9):
            assert ratio(5.0, offset_hz) == pytest.approx(ratio(120.0, offset_hz), rel=1e-12)
        assert ratio(80.0, 4e12) == pytest.approx(UNDISPERSED_CORRECTION_RATIO * QPSK, rel=1e-2)
        assert UNDISPERSED_CORRECTION_RATIO == pytest.approx(5 / 6)


def _run(lengths_km: list[float], cut_w: float = 1e-3, pump_w: float = 1e-3) -> list[RunFiber]:
    return [RunFiber(_fiber(length), cut_w, pump_w) for length in lengths_km]


def _gn(run: list[RunFiber], offset_hz: float, cut_baud: float = BAUD,
        pump_baud: float = BAUD) -> float:
    return sum(
        cross_channel_nli_power(f.span, f.cut_power_w, cut_baud,
                                [Neighbour(offset_hz, f.pump_power_w, pump_baud)]) / f.cut_power_w
        for f in run
    )


class TestRuns:
    """Semrau Eq. 8 per co-propagation run: the single-span term once, if
    the pump enters un-dispersed; the asymptotic term on every fiber, except
    on a run of one fiber with an un-dispersed pump (ñ = 0, Eq. 11)."""

    def test_one_fiber_un_dispersed_is_the_single_span_term(self) -> None:
        (step,) = _run([100.0])
        pump = Neighbour(50e9, step.pump_power_w, BAUD)
        got = cross_channel_correction([step], BAUD, 50e9, BAUD, QPSK, pump_undispersed=True)
        assert got == pytest.approx(
            single_span_correction_power(step.span, 1e-3, BAUD, pump, QPSK) / 1e-3, rel=1e-14)

    def test_one_fiber_joining_is_the_asymptotic_term(self) -> None:
        (step,) = _run([100.0])
        pump = Neighbour(200e9, step.pump_power_w, BAUD)
        got = cross_channel_correction([step], BAUD, 200e9, BAUD, QPSK, pump_undispersed=False)
        assert got == pytest.approx(
            asymptotic_correction_power(step.span, 1e-3, pump, QPSK) / 1e-3, rel=1e-14)

    def test_several_fibers_add_the_first_span_once_and_every_slope(self) -> None:
        """Lossy 120 km spans, where nothing reaches the bound."""
        run = _run([120.0, 110.0, 120.0], pump_w=2e-3)
        pump = Neighbour(200e9, 2e-3, BAUD)
        slopes = sum(asymptotic_correction_power(f.span, 1e-3, pump, QPSK) for f in run) / 1e-3
        first = single_span_correction_power(run[0].span, 1e-3, BAUD, pump, QPSK) / 1e-3
        undispersed = cross_channel_correction(run, BAUD, 200e9, BAUD, QPSK, pump_undispersed=True)
        joining = cross_channel_correction(run, BAUD, 200e9, BAUD, QPSK, pump_undispersed=False)
        assert undispersed == pytest.approx(first + slopes, rel=1e-14)
        assert joining == pytest.approx(slopes, rel=1e-14)
        assert undispersed < joining < 0.0

    def test_short_spans_are_clamped_to_the_undispersed_ratio(self) -> None:
        """On 10 km spans the asymptotic slope alone is ~(5/6)Φ·2/(αL) ≈ 4×
        the bound: the correction is the bound, (5/6)Φ of the GN term."""
        run = _run([10.0, 10.0, 10.0])
        got = cross_channel_correction(run, BAUD, 200e9, BAUD, QPSK, pump_undispersed=False)
        assert got == pytest.approx(UNDISPERSED_CORRECTION_RATIO * QPSK * _gn(run, 200e9),
                                    rel=1e-14)


# The invariant over a sweep: span lengths 1–150 km (runs mixing them),
# adjacent to distant pumps, several symbol rates, every format, both entry
# conditions and run lengths 1–6.
_LENGTHS_KM = [1.0, 5.0, 20.0, 50.0, 80.0, 100.0, 150.0]
_RUNS = [[length] * count for length in _LENGTHS_KM for count in (1, 2, 3, 6)] + [
    [150.0, 1.0], [1.0, 150.0, 80.0], [50.0, 80.0, 100.0, 5.0, 120.0],
]
_RATES = [(32e9, 32e9), (32e9, 64e9), (64e9, 32e9), (96e9, 96e9)]
_SPACINGS = [1.0, 1.5625, 3.0, 10.0, 100.0]   # × (B_i + B_k)/2
_FORMATS = [QPSK, QAM16, QAM64, -0.3]


class TestInvariant:
    @pytest.mark.parametrize(("cut_baud", "pump_baud"), _RATES)
    def test_never_below_the_undispersed_ratio_of_the_gn_term(
        self, cut_baud: float, pump_baud: float,
    ) -> None:
        """Over a run, (GN + correction) ≥ (1 + (5/6)Φ)·GN > 0 for every pump,
        and the correction of a QAM pump is never positive."""
        checked = 0
        for lengths, spacing, sign, phi, undispersed in itertools.product(
            _RUNS, _SPACINGS, (1, -1), _FORMATS, (True, False),
        ):
            offset = sign * spacing * (cut_baud + pump_baud) / 2
            run = _run(lengths, cut_w=1e-3, pump_w=2.5e-3)
            gn = _gn(run, offset, cut_baud, pump_baud)
            correction = cross_channel_correction(
                run, cut_baud, offset, pump_baud, phi, pump_undispersed=undispersed,
            )
            assert correction <= 0.0
            assert gn + correction >= (1 + UNDISPERSED_CORRECTION_RATIO * phi) * gn * (1 - 1e-12)
            assert gn + correction > 0.0
            checked += 1
        assert checked == len(_RUNS) * len(_SPACINGS) * 2 * len(_FORMATS) * 2

    def test_the_bound_binds_only_outside_the_validity_range(self) -> None:
        """On lossy spans far from the channel the closed form stays inside
        the bound once the run is long enough; on 1–20 km spans it does not
        (the asymptotic formula needs roughly ≥ 8 dB of span loss)."""
        offset = 500e9

        def fraction_of_bound(lengths: list[float]) -> float:
            run = _run(lengths)
            correction = cross_channel_correction(run, BAUD, offset, BAUD, QPSK,
                                                  pump_undispersed=False)
            return correction / (UNDISPERSED_CORRECTION_RATIO * QPSK * _gn(run, offset))

        assert fraction_of_bound([100.0] * 6) < 0.5
        assert fraction_of_bound([20.0] * 6) == pytest.approx(1.0)


def _cross_channel_integrals(
    fiber: FiberSpan, n_spans: int, offset_hz: float, phi: float,
    cut_baud: float = BAUD, pump_baud: float = BAUD, *, spans_before: int = 0,
) -> tuple[float, float]:
    """(η_GN, η_corr) of one pump on the CUT over ``n_spans`` identical spans,
    at equal powers, by midpoint quadrature on a grid of at least eight
    points per cycle of the fastest phase. ``spans_before`` is the number of
    such spans the pump has already crossed when the run starts (0: launched
    with the CUT).

    Both are integrals of the same integrand g = μ·χ_n over the CUT's band
    (f₁) and the pump's band (f₂):

        η_corr = (80/81) γ² Φ / B_k³ · ∫ df₁ |∫ g df₂|²     (Semrau 2019 Eq. 4)
        η_GN   = (32/27) γ² / B_k²   · ∫∫ |g|² df₁ df₂

    the second being the GN-model reference formula over the cross-channel
    region for flat spectra (Poggiolini 2014 Eq. 1; twice 16/27 for the two
    symmetric regions), evaluated at the CUT's centre as the kernel does.
    μ(f₁, f₂) = ∫₀ᴸ e^(−αz) e^(jκz) dz is the exact single-span link function,
    κ = −4π² β₂ f₁ (f₂ + Δf), and χ = Σ_m e^(jmκL) the span sum over the
    run's spans, m counting the spans the pump has crossed, so nothing of
    the closed forms' approximations (lossy span, |Δf| ≫ B_k, the
    Dirac-delta limit, incoherent accumulation of the GN term) enters. The
    phase that depends on f₂ is set by the pump's own accumulated
    dispersion; what the CUT accumulated elsewhere is a factor common to
    the run's spans and drops out of |χ|.
    """
    alpha, length = _power_alpha(fiber), fiber.length_m
    phase = -4 * math.pi**2 * fiber.beta2_s2_per_m * length          # κL per Hz²
    last = max(spans_before + n_spans, 4)
    cycles_1 = last * abs(phase) * (abs(offset_hz) + pump_baud / 2) * cut_baud
    cycles_2 = last * abs(phase) * (cut_baud / 2) * pump_baud
    n1 = max(600, int(8 * cycles_1 / (2 * math.pi)))
    n2 = max(600, int(8 * cycles_2 / (2 * math.pi)))
    f1 = (-cut_baud / 2 + (np.arange(n1) + 0.5) * cut_baud / n1)[:, None]
    f2 = (-pump_baud / 2 + (np.arange(n2) + 0.5) * pump_baud / n2)[None, :]
    theta = f1 * (f2 + offset_hz) * phase
    link = (1 - np.exp((-alpha + 1j * theta / length) * length)) / (alpha - 1j * theta / length)
    spans = sum(np.exp(1j * m * theta) for m in range(spans_before, spans_before + n_spans))
    g = link * spans
    d1, d2 = cut_baud / n1, pump_baud / n2
    gamma_sq = fiber.gamma_per_w_per_m**2
    eta_gn = 32 / 27 * gamma_sq / pump_baud**2 * float(np.sum(np.abs(g) ** 2)) * d1 * d2
    inner = np.sum(g, axis=1) * d2
    eta_corr = 80 / 81 * gamma_sq * phi / pump_baud**3 * float(np.sum(np.abs(inner) ** 2)) * d1
    return eta_gn, eta_corr


class TestAgainstTheEgnIntegral:
    """The whole chain — the kernel's GN term plus the correction of a run —
    against direct quadrature of the cross-channel integrals, for a QPSK pump
    launched with the CUT over identical 0.2 dB/km SSMF spans. This is what
    PHYSICS.md § Known limitations quotes; the numbers in the comments are
    measured, and the tolerances are those the approximation has, not ones
    tuned to pass."""

    @staticmethod
    def _errors_db(length_km: float, offset_hz: float, n_spans: int) -> tuple[float, float]:
        """(corrected, plain GN) cross-channel NLI of the kernel over the
        integral's corrected NLI, in dB; positive is too much NLI."""
        fiber = _fiber(length_km)
        run = _run([length_km] * n_spans)
        gn = _gn(run, offset_hz)
        corrected = gn + cross_channel_correction(run, BAUD, offset_hz, BAUD, QPSK,
                                                  pump_undispersed=True)
        eta_gn, eta_corr = _cross_channel_integrals(fiber, n_spans, offset_hz, QPSK)
        truth = (eta_gn + eta_corr) * 1e-3**2      # η·P² is the inverse SNR at 1 mW
        return 10 * math.log10(corrected / truth), 10 * math.log10(gn / truth)

    @pytest.mark.parametrize("length_km", [80.0, 100.0, 120.0])
    def test_single_span_adjacent_pump(self, length_km: float) -> None:
        """One span: the GN model is 7.4–7.6 dB high for a QPSK pump at
        50 GHz, the corrected value 0.8–1.0 dB high (the |Δf| ≫ B_k
        approximation of Eq. 5 is at its weakest beside the channel)."""
        corrected, plain = self._errors_db(length_km, 50e9, 1)
        assert 7.0 < plain < 8.0
        assert 0.5 < corrected < 1.2

    @pytest.mark.parametrize(("length_km", "low", "high"), [
        (80.0, -3.0, -2.2),      # −2.6 dB measured
        (100.0, -1.8, -1.0),     # −1.4 dB
        (120.0, -1.2, -0.5),     # −0.8 dB
    ])
    def test_two_spans_over_correct_an_adjacent_pump(
        self, length_km: float, low: float, high: float,
    ) -> None:
        """Two spans: ñ = n (Semrau Eq. 11) counts the slope twice where the
        integral has grown by about one slope, so the corrected NLI of an
        adjacent pump is low. A known limit of the closed form, pinned here
        so a change to the rule is noticed."""
        corrected, plain = self._errors_db(length_km, 50e9, 2)
        assert low < corrected < high
        assert abs(corrected) < plain      # still nearer than the GN model (3.9–4.3 dB high)

    @pytest.mark.parametrize(("length_km", "n_spans", "tolerance_db"), [
        (80.0, 5, 0.8), (80.0, 10, 0.45), (80.0, 20, 0.3),     # −0.74, −0.39, −0.24 dB measured
        (100.0, 5, 0.4), (100.0, 10, 0.15),                    # −0.30, −0.07 dB
    ])
    def test_converges_for_an_adjacent_pump(
        self, length_km: float, n_spans: int, tolerance_db: float,
    ) -> None:
        """From five spans on the corrected NLI of an adjacent pump is within
        0.8 dB of the integral, and it closes on it as spans are added; the
        GN model stays 2.2–2.9 dB high."""
        corrected, plain = self._errors_db(length_km, 50e9, n_spans)
        assert abs(corrected) < tolerance_db
        assert plain > 2.0

    @pytest.mark.parametrize(("n_spans", "low", "high"), [
        (1, -0.3, 0.3),          # +0.06 dB measured
        (5, -0.2, 0.4),          # +0.06 dB
        (10, -0.4, 0.2),         # −0.14 dB
    ])
    def test_a_pump_four_channels_away(self, n_spans: int, low: float, high: float) -> None:
        corrected, plain = self._errors_db(80.0, 200e9, n_spans)
        assert low < corrected < high
        assert plain > 3.0

    def test_short_spans_are_outside_the_range(self) -> None:
        """On 50 km spans (10 dB of loss) the GN closed form is itself 0.7 dB
        low (the lossy-span approximation of Poggiolini 2014 Eq. 123) and the
        correction is not, so the corrected NLI of an adjacent pump is 2–4 dB
        low: the validity limit PHYSICS.md records."""
        fiber = _fiber(50.0)
        eta_gn, _ = _cross_channel_integrals(fiber, 1, 50e9, QPSK)
        closed = _gn(_run([50.0]), 50e9) / 1e-3**2
        assert -0.9 < 10 * math.log10(closed / eta_gn) < -0.5
        corrected, _plain = self._errors_db(50.0, 50e9, 5)
        assert -4.5 < corrected < -3.0     # −3.85 dB measured

    @pytest.mark.parametrize(("spans_before", "low", "high"), [
        (1, -0.3, 0.3),          # −0.03 dB measured: one span is enough to reach the slope
        (3, -1.7, -1.0),         # −1.43 dB
        (10, -2.3, -1.6),        # −2.04 dB
    ])
    def test_a_pump_that_joins_dispersed(self, spans_before: int, low: float, high: float) -> None:
        """A pump that shares one span after ``spans_before`` spans elsewhere
        gets the asymptotic term. One span of dispersion is enough for an
        adjacent pump to reach that slope; the more dispersed it is, the
        nearer it is to a Gaussian signal and the less the integral corrects,
        which the rule does not follow: the corrected NLI is then low, and
        the GN model (2.2, 0.9 and 0.2 dB high) becomes the better of the two."""
        fiber = _fiber(80.0)
        run = _run([80.0])
        gn = _gn(run, 50e9)
        corrected = gn + cross_channel_correction(run, BAUD, 50e9, BAUD, QPSK,
                                                  pump_undispersed=False)
        eta_gn, eta_corr = _cross_channel_integrals(fiber, 1, 50e9, QPSK,
                                                    spans_before=spans_before)
        error_db = 10 * math.log10(corrected / ((eta_gn + eta_corr) * 1e-3**2))
        assert low < error_db < high
