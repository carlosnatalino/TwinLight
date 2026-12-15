"""GN-model closed-form noise terms for a lightpath, element by element,
with the modulation-format (EGN) correction of the cross-channel NLI.

Implementation of the Gaussian-Noise (GN) model — the analytical
alternative to GNPy's split-step simulation. Heavily inspired by the
``optical-networking-gym`` (EGN) project's
``optical/kernels/qot_kernel.py`` (used here with the original
author's blessing — same person owns both projects).

Underlying formulas:

* Poggiolini, Bosco, Carena, Curri, Jiang, Forghieri,
  "The GN-Model of Fiber Non-Linear Propagation and its Applications",
  IEEE/OSA J. Lightwave Technol. 32(4):694 (2014); arXiv:1209.0394,
  Eqs. 120 and 123 — the incoherent closed form for the NLI one channel
  (the "pump") generates on another (the "channel under test", CUT). The
  self-channel term is the same expression with the CUT as its own pump.
  GNPy implements exactly this (``gnpy.core.science_utils.NliSolver.
  _gn_analytic`` and ``_psi``), which the tests check to 1e-9.
* Carena, Curri, Bosco, Poggiolini, Forghieri,
  "Modeling of the Impact of Nonlinear Propagation Effects in
  Uncompensated Optical Coherent Transmission Links",
  IEEE/OSA J. Lightwave Technol. 30(10):1524 (2012) — incoherent
  accumulation of the per-span noise.
* Carena et al., "EGN model of non-linear fiber propagation",
  Opt. Express 22(13):16335 (2014) — the model the correction below
  approximates; Semrau 2019 Eq. 4 quotes its Eq. 17, the cross-channel
  correction in integral form.
* Semrau, Sillekens, Killey, Bayvel, "A Modulation Format Correction
  Formula for the Gaussian Noise Model in the Presence of Inter-Channel
  Stimulated Raman Scattering", IEEE/OSA J. Lightwave Technol. 37(19):5122
  (2019); arXiv:1903.02506, Eqs. 8–12, 14 and 15 — the closed-form
  modulation-format correction of the cross-channel NLI, per pump, for any
  number of spans, used here without ISRS (C_r = 0, ᾱ = α, β₃ = 0). The
  erratum, J. Lightwave Technol. 38(6):1604 (2020), fixes the printed
  φ_i,k: 4π²(f_k − f_i)β₂ in Eq. 14 but 2π²(f_k − f_i)β₂ in Eqs. 15–16, as
  in the arXiv text and below.
* Poggiolini, Bosco, Carena, Curri, Jiang, Forghieri, "A Simple and
  Effective Closed-Form GN Model Correction Formula Accounting for Signal
  Non-Gaussian Distribution", IEEE/OSA J. Lightwave Technol. 33(2):459
  (2015); arXiv:1402.3528, Eq. 2 — the same correction's large-span-count,
  large-spacing limit, which Semrau's asymptotic term reduces to.
* Curri, "GNPy: A network-oriented open-source GN/EGN-model library",
  IEEE/OSA J. Lightwave Technol. 40(11):3498 (2022) — the amplifier noise
  convention (ASE referred to the amplifier input, as GNPy's
  ``Edfa.noise_profile``).

Each noise source is compared with the signal power where it is added,
and the inverse SNRs add along the path (Carena 2012 §IV: inter-span
correlation neglected):

    1/GSNR = Σ_amplifiers P_ASE,i / P_in,i + Σ_fibers P_NLI,j / P_in,j

which is how GNPy accumulates noise on a propagated carrier too. The
modulation-format correction (:func:`cross_channel_correction`) adds a
negative term per pump and per co-propagation run: it reduces the GN
cross-channel NLI of a non-Gaussian pump, and never corrects the
self-channel term (neither closed form does).
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import NamedTuple

# Standard SSMF parameters, used when a fiber's own are unknown (no
# equipment library): |β₂| ≈ 21.3 ps²/km (D = 16.7 ps/nm/km at 1550 nm)
# and the γ of GNPy's SSMF type.
DEFAULT_BETA_2_S2_PER_M = 21.3e-27
DEFAULT_GAMMA_PER_W_PER_M = 1.265e-3
_H_PLANCK_J_S = 6.62607015e-34
_PI_SQ = math.pi * math.pi

# Weights of the incoherent GN model (Poggiolini 2014 Eq. 120; gnpy
# NliSolver.SPM_WEIGHT and XPM_WEIGHT): 16/27 for the channel on itself,
# twice that for each other channel.
_SPM_WEIGHT = 16.0 / 27.0
_XPM_WEIGHT = 2.0 * _SPM_WEIGHT

# Weight of the modulation-format correction of the cross-channel NLI:
# 80/81 (Semrau 2019 Eqs. 4 and 15, quoting Carena 2014 Eq. 17; Poggiolini
# 2015 Eq. 2). Relative to the cross-channel GN weight it is 5/6, the factor of
# Φ in Semrau 2019 Eq. 16: a pump that enters a span un-dispersed has its
# GN term scaled by 1 + (5/6)Φ there, the largest correction the model
# gives (see cross_channel_correction).
_CORRECTION_WEIGHT = 80.0 / 81.0
UNDISPERSED_CORRECTION_RATIO = _CORRECTION_WEIGHT / _XPM_WEIGHT  # 5/6


@dataclass(frozen=True)
class FiberSpan:
    """The fiber parameters the NLI terms need.

    ``attenuation_neper_per_m`` is the **field** attenuation coefficient α
    (convert from dB/km with :func:`db_per_km_to_neper_per_m`): the power
    loss is ``exp(2αL)``. ``beta2_s2_per_m`` is |β₂|.
    """

    length_m: float
    attenuation_neper_per_m: float
    gamma_per_w_per_m: float = DEFAULT_GAMMA_PER_W_PER_M
    beta2_s2_per_m: float = DEFAULT_BETA_2_S2_PER_M


@dataclass(frozen=True)
class Neighbour:
    """Another channel in the same fiber: its offset from the channel under
    test, its power at the fiber input, and its bandwidth (symbol rate)."""

    offset_hz: float
    power_w: float
    bandwidth_hz: float


def db_per_km_to_neper_per_m(loss_db_per_km: float) -> float:
    """Convert fiber loss from dB/km (operator units) to the field
    attenuation coefficient α in Neper/m (SI).

    The dB figure operators quote is a *power* ratio, so the conversion
    carries a factor of one half:

        α_field[Np/m] = α[dB/km] · (ln 10 / 10) · 1e-3 / 2

    Dropping that half doubles every span's modelled loss (an 18 dB span is
    charged 36 dB).
    """
    return loss_db_per_km * (math.log(10) / 10.0) * 1e-3 / 2.0


def nf_db_to_linear(nf_db: float) -> float:
    """Convert an amplifier noise figure from dB to a linear power ratio."""
    return 10.0 ** (nf_db / 10.0)


def dbm_to_w(power_dbm: float) -> float:
    """Convert a power from dBm to W."""
    return 10.0 ** (power_dbm / 10.0) * 1e-3


def _effective_length_m(alpha: float, length_m: float) -> float:
    """L_eff = (1 − exp(−2αL)) / (2α), with α the field coefficient."""
    return (1.0 - math.exp(-2.0 * alpha * length_m)) / (2.0 * alpha)


def ase_power(
    noise_figure_linear: float, bandwidth_hz: float, centre_frequency_hz: float,
) -> float:
    """ASE power of one amplifier in the channel bandwidth, referred to its
    input: ``NF · h · ν · B`` (GNPy ``Edfa.noise_profile``; Curri 2022).

    Compare it with the signal power at the amplifier input.
    """
    return noise_figure_linear * _H_PLANCK_J_S * centre_frequency_hz * bandwidth_hz


def _psi(fiber: FiberSpan, cut_bandwidth_hz: float, pump: Neighbour) -> float:
    """ψ of Poggiolini 2014 Eq. 123, as GNPy's ``NliSolver._psi``:

        ψ(Δf) = ½ [asinh(π² L_a |β₂| B_cut (Δf + B_pump/2))
                  − asinh(π² L_a |β₂| B_cut (Δf − B_pump/2))]
                · L_eff² / (2π |β₂| L_a)

    The paper's α is the power coefficient (2α here), so the asymptotic
    length is L_a = 1/(2α) and L_eff = (1 − e^(−2αL))/(2α).
    """
    alpha = fiber.attenuation_neper_per_m
    beta2 = fiber.beta2_s2_per_m
    l_eff = _effective_length_m(alpha, fiber.length_m)
    l_a = 1.0 / (2.0 * alpha)
    k = _PI_SQ * l_a * beta2 * cut_bandwidth_hz
    half = pump.bandwidth_hz / 2.0
    return 0.5 * (
        math.asinh(k * (pump.offset_hz + half)) - math.asinh(k * (pump.offset_hz - half))
    ) * l_eff * l_eff / (2.0 * math.pi * beta2 * l_a)


def self_channel_nli_power(fiber: FiberSpan, power_w: float, bandwidth_hz: float) -> float:
    """NLI the channel generates on itself in one fiber, at the fiber input.

    Poggiolini 2014 Eqs. 120/123 with the channel as its own pump (Δf = 0):

        P_NLI = (16/27) · γ² · ψ(0) / B² · P³,
        ψ(0) = asinh((π²/2) |β₂| L_a B²) · L_eff² / (2π |β₂| L_a)

    which is the single-channel GN closed form
    (8/27) γ² P³ L_eff² asinh((π²/2)|β₂| L_a B²) / (π |β₂| L_a B²).
    """
    if fiber.attenuation_neper_per_m <= 0.0 or fiber.length_m <= 0.0:
        return 0.0
    psi = _psi(fiber, bandwidth_hz, Neighbour(0.0, power_w, bandwidth_hz))
    return _SPM_WEIGHT * fiber.gamma_per_w_per_m ** 2 * psi / bandwidth_hz ** 2 * power_w ** 3


def cross_channel_nli_power(
    fiber: FiberSpan,
    cut_power_w: float,
    cut_bandwidth_hz: float,
    neighbours: list[Neighbour],
) -> float:
    """NLI the other channels in the fiber generate on the channel under test.

    Incoherent GN model, Poggiolini 2014 Eq. 120 with the ψ of Eq. 123,
    written as GNPy's ``_gn_analytic`` writes it:

        P_NLI = Σ_pump (32/27) · γ² · ψ(Δf) / B_pump² · P_cut · P_pump²

    All powers are at the fiber input.
    """
    if fiber.attenuation_neper_per_m <= 0.0 or fiber.length_m <= 0.0:
        return 0.0
    return sum(pump_nli_power(fiber, cut_power_w, cut_bandwidth_hz, pump) for pump in neighbours)


def pump_nli_power(
    fiber: FiberSpan,
    cut_power_w: float,
    cut_bandwidth_hz: float,
    pump: Neighbour,
) -> float:
    """One pump's term of :func:`cross_channel_nli_power`:
    (32/27) · γ² · ψ(Δf) / B_pump² · P_cut · P_pump² (Poggiolini 2014
    Eqs. 120/123)."""
    if fiber.attenuation_neper_per_m <= 0.0 or fiber.length_m <= 0.0:
        return 0.0
    gamma_sq = fiber.gamma_per_w_per_m ** 2
    return (
        _XPM_WEIGHT * gamma_sq * _psi(fiber, cut_bandwidth_hz, pump)
        / pump.bandwidth_hz ** 2 * cut_power_w * pump.power_w ** 2
    )


# ---------------------------------------------------------------------------
# Modulation-format (EGN) correction of the cross-channel NLI
# ---------------------------------------------------------------------------
#
# Semrau 2019 writes the NLI coefficient of the CUT i as η = η_GN + η_corr
# (Eq. 2), with η_corr a sum over pumps k (Eq. 3) of the cross-channel
# correction (Semrau Eq. 4, quoting Carena 2014 Eq. 17), which scales with the
# pump's excess kurtosis Φ_k = E|X|⁴/E²|X|² − 2 (negative for QAM, zero for
# a Gaussian signal). After n spans it is approximated (Eq. 8) by
#
#     η_corr,n ≈ η_1 + ñ · η_a,   ñ = 0 for n = 1, ñ = n otherwise (Eq. 11)
#
# η_1 the correction of the first span alone (Eq. 9), η_a the asymptotic
# slope per span (Eq. 12, exact in closed form; proof in the Appendix).
# Without inter-channel stimulated Raman scattering (C_r = 0, ᾱ = α,
# T_k = 4α², A = 2α) and without a dispersion slope (β₃ = 0), Eq. 15 is
#
#   η_1 = (80/81) Φ_k (P_k/P_i)² γ²/B_k · atan(φ_ik B_i / α) / (φ_ik α),
#         φ_ik = 2π² |Δf| |β₂|
#   η_a = (80/81) Φ_k (P_k/P_i)² γ²/B_k · |μ|² · 2π / (|φ| B_k²)
#         · [(2|Δf| − B_k) ln((2|Δf| − B_k)/(2|Δf| + B_k)) + 2 B_k],
#         φ = 4π² |β₂| L
#
# with Δf = f_k − f_i, α Semrau's *power* attenuation (twice this module's
# field α) and |μ|² = |μ(f_i, f_k, f_i)|² = L_eff², the single-span link
# function at the CUT's centre (Eq. 15 prints its lossy-span limit 1/α²).
# P_NLI,corr = η · P_i³ at the fiber input, as for the GN terms.


class RunFiber(NamedTuple):
    """One fiber of a pump's co-propagation run with the channel under
    test: the fiber, and the two channels' powers at its input.

    ``gn_nli_w`` is the pump's GN cross-channel NLI in this fiber,
    :func:`pump_nli_power` of these inputs, when the caller has already
    computed it; None computes it here.
    """

    span: FiberSpan
    cut_power_w: float
    pump_power_w: float
    gn_nli_w: float | None = None


def _check_excess_kurtosis(excess_kurtosis: float) -> None:
    # E|X|⁴ ≥ E²|X|² for any distribution (Jensen), so Φ ≥ −1; constant-
    # modulus formats such as QPSK reach the bound.
    if excess_kurtosis < -1.0:
        raise ValueError(f"excess kurtosis {excess_kurtosis} < -1 is impossible")


def _single_span_coefficient(
    fiber: FiberSpan, cut_bandwidth_hz: float, offset_hz: float, pump_bandwidth_hz: float,
) -> float:
    """η_1 / (Φ (P_k/P_i)²): (80/81) γ²/B_k · atan(φB_i/α)/(φα) · (α L_eff)²
    (see :func:`single_span_correction_power`)."""
    alpha = 2.0 * fiber.attenuation_neper_per_m  # Semrau's power attenuation
    if alpha <= 0.0 or fiber.length_m <= 0.0:
        return 0.0
    l_eff = _effective_length_m(fiber.attenuation_neper_per_m, fiber.length_m)
    phi = 2.0 * _PI_SQ * abs(offset_hz) * fiber.beta2_s2_per_m
    x = phi * cut_bandwidth_hz / alpha
    # atan(φB/α)/(φα) = (B/α²)·atan(x)/x, which is B/α² as φ → 0.
    shape = cut_bandwidth_hz / alpha**2 * (math.atan(x) / x if x > 0.0 else 1.0)
    return (
        _CORRECTION_WEIGHT * fiber.gamma_per_w_per_m**2 / pump_bandwidth_hz
        * shape * (alpha * l_eff) ** 2
    )


def _asymptotic_bracket(offset_hz: float, pump_bandwidth_hz: float) -> float:
    """[(2|Δf| − B_k) ln((2|Δf| − B_k)/(2|Δf| + B_k)) + 2 B_k] of Semrau 2019
    Eq. 12, the same for every fiber of a run."""
    two_df = 2.0 * abs(offset_hz)
    width = pump_bandwidth_hz
    if two_df < width:
        raise ValueError(
            f"pump at {offset_hz:g} Hz overlaps the channel under test "
            f"(bandwidth {width:g} Hz); the correction needs |Δf| ≥ B_k/2"
        )
    # ln((2|Δf| − B)/(2|Δf| + B)) = log1p(−2B/(2|Δf| + B)); the product
    # vanishes as 2|Δf| → B.
    bracket = 2.0 * width
    if two_df > width:
        bracket += (two_df - width) * math.log1p(-2.0 * width / (two_df + width))
    return bracket


def _asymptotic_coefficient(
    fiber: FiberSpan, pump_bandwidth_hz: float, bracket: float,
) -> float:
    """η_a / (Φ (P_k/P_i)²): (80/81) γ²/B_k · L_eff² · 2π/(|φ| B_k²) · bracket
    (see :func:`asymptotic_correction_power`)."""
    if fiber.attenuation_neper_per_m <= 0.0 or fiber.length_m <= 0.0:
        return 0.0
    l_eff = _effective_length_m(fiber.attenuation_neper_per_m, fiber.length_m)
    phi = 4.0 * _PI_SQ * fiber.beta2_s2_per_m * fiber.length_m
    return (
        _CORRECTION_WEIGHT * fiber.gamma_per_w_per_m**2 / pump_bandwidth_hz
        * l_eff**2 * 2.0 * math.pi / (phi * pump_bandwidth_hz**2) * bracket
    )


def single_span_correction_power(
    fiber: FiberSpan,
    cut_power_w: float,
    cut_bandwidth_hz: float,
    pump: Neighbour,
    excess_kurtosis: float,
) -> float:
    """Correction of the pump's cross-channel NLI in a span it enters
    un-dispersed (≤ 0 for the QAM formats), at the fiber input.

    Semrau 2019 Eq. 9 with the link function of Eq. 14 (first summand of
    Eq. 15) without ISRS, the integral over the CUT's band done in closed
    form:

        P = (80/81) Φ γ² P_k² P_i / B_k · atan(φ B_i/α) / (φ α) · (α L_eff)²,
        φ = 2π² |Δf| |β₂|,  α the power attenuation

    The (α L_eff)² factor is not in Eq. 15. Eq. 14 is the lossy-span link
    function (|μ(f_i)|² → 1/α² instead of L_eff²), and this module's GN
    term (Poggiolini 2014 Eq. 123) has the lossy-span spectral shape scaled
    by L_eff²; scaling the correction the same way keeps its ratio to the
    GN term independent of the span length, where Eq. 15 as printed would
    exceed the GN term on short spans. Against Eq. 9 integrated with the
    exact single-span link function it is low by about 2 e^(−αL) (2 % on a
    100 km SSMF span), the terms the lossy-span limit drops.
    """
    _check_excess_kurtosis(excess_kurtosis)
    coefficient = _single_span_coefficient(
        fiber, cut_bandwidth_hz, pump.offset_hz, pump.bandwidth_hz,
    )
    return excess_kurtosis * coefficient * pump.power_w**2 * cut_power_w


def asymptotic_correction_power(
    fiber: FiberSpan,
    cut_power_w: float,
    pump: Neighbour,
    excess_kurtosis: float,
) -> float:
    """Asymptotic correction of the pump's cross-channel NLI per span
    (≤ 0 for the QAM formats), at the fiber input.

    Semrau 2019 Eq. 12 (second summand of Eq. 15) without ISRS, with the
    link function at the CUT's centre |μ(f_i, f_k, f_i)|² = L_eff²:

        P = (80/81) Φ γ² P_k² P_i / B_k · L_eff² · 2π / (|φ| B_k²)
            · [(2|Δf| − B_k) ln((2|Δf| − B_k)/(2|Δf| + B_k)) + 2 B_k],
        φ = 4π² |β₂| L

    It is the slope of the correction in the number of spans for a large
    number of spans (Eq. 10), exact in closed form (Semrau's Appendix). For
    |Δf| ≫ B_k it tends to Poggiolini 2015 Eq. 2 for one pump,
    (40/81) Φ γ² L_eff² P_i P_k² / (π |β₂| L B_k |Δf|). The CUT's
    bandwidth does not enter: the slope comes from the CUT's centre alone.
    """
    _check_excess_kurtosis(excess_kurtosis)
    bracket = _asymptotic_bracket(pump.offset_hz, pump.bandwidth_hz)
    coefficient = _asymptotic_coefficient(fiber, pump.bandwidth_hz, bracket)
    return excess_kurtosis * coefficient * pump.power_w**2 * cut_power_w


def cross_channel_correction(
    run: Sequence[RunFiber],
    cut_bandwidth_hz: float,
    offset_hz: float,
    pump_bandwidth_hz: float,
    excess_kurtosis: float,
    *,
    pump_undispersed: bool,
) -> float:
    """Modulation-format correction of one pump's cross-channel NLI over one
    co-propagation run, as a change of the CUT's inverse SNR (≤ 0 for the
    QAM formats).

    ``run`` is a maximal sequence of consecutive fibers that both the CUT
    and the pump traverse, in propagation order, each with its own
    parameters and both powers at its input. Semrau 2019 Eq. 8 per fiber:

    * the single-span term (:func:`single_span_correction_power`) on the
      first fiber, only if ``pump_undispersed``: the pump's light enters that
      fiber straight from its transmitter, so no dispersion has decorrelated
      it yet (the m = 0 span of Semrau Eq. 5). A pump that joins after
      travelling elsewhere gets none;
    * the asymptotic term (:func:`asymptotic_correction_power`) on every
      fiber of the run (ñ = n), except on a run of one fiber with an
      un-dispersed pump, which is Semrau's n = 1 (ñ = 0).

    The result is bounded so the pump's corrected contribution over the run
    is never below (1 + (5/6)·Φ) times its GN contribution (the ratio of
    Semrau 2019 Eq. 16 for an un-dispersed pump; with Φ < 0 a correction
    never exceeds 5/6 of the GN term, and with Φ ≥ −1 the sum stays
    positive). The asymptotic term exceeds that bound on short spans
    (below about 8 dB of loss, where its per-span ratio to the GN term,
    (5/6)|Φ|·2/(αL) for |Δf| ≫ B_k, passes 5/6), and Eq. 8 does on runs of
    two or three shorter spans (up to 73–86 km and 57–65 km of 0.2 dB/km
    fiber), where ñ = n overshoots the integral form (Eq. 5). The bound is a
    guard outside the formula's validity, not part of it.
    """
    _check_excess_kurtosis(excess_kurtosis)
    if excess_kurtosis == 0.0 or not run:
        return 0.0
    asymptotic = len(run) > 1 or not pump_undispersed
    bracket = _asymptotic_bracket(offset_hz, pump_bandwidth_hz) if asymptotic else 0.0
    gn = 0.0
    coefficient = 0.0   # Σ η_corr · P_i² / Φ, i.e. the correction to 1/SNR over Φ
    for index, (span, cut_w, pump_w, gn_w) in enumerate(run):
        if gn_w is None:
            gn_w = pump_nli_power(
                span, cut_w, cut_bandwidth_hz, Neighbour(offset_hz, pump_w, pump_bandwidth_hz),
            )
        gn += gn_w / cut_w
        # The correction power is Φ · c · P_k² · P_i; referred to P_i it
        # is Φ · c · P_k².
        if index == 0 and pump_undispersed:
            coefficient += _single_span_coefficient(
                span, cut_bandwidth_hz, offset_hz, pump_bandwidth_hz,
            ) * pump_w**2
        if asymptotic:
            coefficient += _asymptotic_coefficient(span, pump_bandwidth_hz, bracket) * pump_w**2
    correction = excess_kurtosis * coefficient
    bound = UNDISPERSED_CORRECTION_RATIO * abs(excess_kurtosis) * gn
    return max(-bound, min(bound, correction))


@dataclass(frozen=True)
class PathQoT:
    """Accumulated noise of one channel along a path, in dB."""

    gsnr_db: float       # signal / (ASE + NLI)
    osnr_ase_db: float   # signal / ASE, in the channel bandwidth
    snr_nli_db: float    # signal / NLI


@dataclass
class NoiseBudget:
    """Inverse SNRs of one channel, accumulated element by element.

    Each noise power is compared with the channel's own power where the
    noise is added, so the sum holds whatever the power levels along the
    line are (Carena 2012 §IV).
    """

    inverse_osnr: float = field(default=0.0)
    inverse_snr_nli: float = field(default=0.0)

    def add_ase(self, ase_w: float, signal_w: float) -> None:
        self.inverse_osnr += ase_w / signal_w

    def add_nli(self, nli_w: float, signal_w: float) -> None:
        self.inverse_snr_nli += nli_w / signal_w

    def add_nli_inverse_snr(self, inverse_snr: float) -> None:
        """Add a term already referred to the signal, such as a
        :func:`cross_channel_correction` (negative)."""
        self.inverse_snr_nli += inverse_snr

    def result(self) -> PathQoT:
        """The accumulated SNRs; infinite for a noiseless path."""

        def db(inverse: float) -> float:
            return -10.0 * math.log10(inverse) if inverse > 0.0 else math.inf

        return PathQoT(
            gsnr_db=db(self.inverse_osnr + self.inverse_snr_nli),
            osnr_ase_db=db(self.inverse_osnr),
            snr_nli_db=db(self.inverse_snr_nli),
        )
