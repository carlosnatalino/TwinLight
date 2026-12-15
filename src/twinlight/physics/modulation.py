"""Modulation format definitions and parameters for coherent optical systems.

Supported formats (all DP = dual-polarization):
    DP-QPSK   — 100G class, 2 bits/symbol/polarization
    DP-16QAM  — 200G class, 4 bits/symbol/polarization
    DP-64QAM  — 300G class, 6 bits/symbol/polarization
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from enum import Enum
from fractions import Fraction


class ModulationFormat(str, Enum):
    DP_QPSK = "DP-QPSK"
    DP_16QAM = "DP-16QAM"
    DP_64QAM = "DP-64QAM"


def square_qam_excess_kurtosis(bits_per_symbol: int) -> float:
    """Excess kurtosis Φ = E|X|⁴ / E²|X|² − 2 of a uniform square QAM with
    2**bits_per_symbol points, from the constellation's moments.

    Semrau, Sillekens, Killey, Bayvel, J. Lightwave Technol. 37(19):5122
    (2019), Eq. 4 and Table I (QPSK −1, 16-QAM −0.68, 64-QAM −0.619,
    Gaussian 0); Poggiolini et al., J. Lightwave Technol. 33(2):459 (2015)
    list the same values with the opposite sign (1, 17/25, 13/21). The
    in-phase and quadrature levels are the PAM levels ±1, ±3, …, ±(L − 1),
    L = √M; the sums are exact (rational) before the conversion to float.
    """
    levels_per_axis = math.isqrt(2 ** bits_per_symbol)
    if bits_per_symbol < 2 or bits_per_symbol % 2 or levels_per_axis < 2:
        raise ValueError(f"not a square QAM: {bits_per_symbol} bits per symbol")
    pam = [2 * k - levels_per_axis + 1 for k in range(levels_per_axis)]
    points = [(i, q) for i in pam for q in pam]
    second = Fraction(sum(i * i + q * q for i, q in points), len(points))
    fourth = Fraction(sum((i * i + q * q) ** 2 for i, q in points), len(points))
    return float(fourth / second**2 - 2)


@dataclass(frozen=True)
class ModulationParams:
    baud_rate_hz: float   # Symbol rate [Hz]
    spacing_hz: float     # Channel spacing [Hz]
    # No launch power here: it is a property of the line, not the format.
    # The default is the equipment library's SI power_dbm
    # (physics/channel_plan.py); a service may request its own through
    # otsi-config/channel-output-power.
    # Required GSNR for admission [dB]. Not at one common BER: QPSK sits at
    # the 7% HD-FEC limit (3.8e-3), 16QAM and 64QAM at ~6.6e-3 and ~6.1e-3,
    # which need 15.2 and 21.1 dB to reach 3.8e-3 — see PHYSICS.md § 3.
    req_gsnr_db: float
    bits_per_symbol: int  # Selects BER Gaussian approximation formula
    # Excess kurtosis Φ of the constellation (square_qam_excess_kurtosis):
    # how far the format is from Gaussian. Scales the EGN backend's
    # modulation-format correction of the NLI this channel causes on others
    # (physics/egn_kernel.py); 0 for a Gaussian signal.
    excess_kurtosis: float


# Standard ITU-T parameters for 50 GHz gridded C-band coherent channels.
MODULATION_TABLE: dict[str, ModulationParams] = {
    ModulationFormat.DP_QPSK: ModulationParams(
        baud_rate_hz=32e9,
        spacing_hz=50e9,
        req_gsnr_db=8.5,
        bits_per_symbol=2,
        excess_kurtosis=square_qam_excess_kurtosis(2),
    ),
    ModulationFormat.DP_16QAM: ModulationParams(
        baud_rate_hz=32e9,
        spacing_hz=50e9,
        req_gsnr_db=14.5,
        bits_per_symbol=4,
        excess_kurtosis=square_qam_excess_kurtosis(4),
    ),
    ModulationFormat.DP_64QAM: ModulationParams(
        baud_rate_hz=32e9,
        spacing_hz=50e9,
        req_gsnr_db=20.5,
        bits_per_symbol=6,
        excess_kurtosis=square_qam_excess_kurtosis(6),
    ),
}


def spectral_efficiency(fmt: str | ModulationFormat) -> float:
    """Net line rate per hertz of channel spacing [b/s/Hz], both polarisations."""
    params = get_params(fmt)
    return 2 * params.bits_per_symbol * params.baud_rate_hz / params.spacing_hz


def formats_by_spectral_efficiency() -> list[ModulationFormat]:
    """Every supported format, highest spectral efficiency first.

    The order RMSA tries formats in when a request names none: the densest
    format whose QoT passes uses the least spectrum per bit.
    """
    return sorted(ModulationFormat, key=spectral_efficiency, reverse=True)


# T-API v2.6.0 spells modulation as a `tapi-photonic-media:MT` identity on
# the connectivity-service end-point (see models/connectivity.py). These are
# the identities defined in tapi-photonic-media.yang; note the ONF naming is
# MT_DP-QAM16, not MT_DP-16QAM.
MODULATION_TO_MT: dict[ModulationFormat, str] = {
    ModulationFormat.DP_QPSK: "MT_DP-QPSK",
    ModulationFormat.DP_16QAM: "MT_DP-QAM16",
    ModulationFormat.DP_64QAM: "MT_DP-QAM64",
}

MT_TO_MODULATION: dict[str, ModulationFormat] = {
    mt: fmt for fmt, mt in MODULATION_TO_MT.items()
}


def modulation_from_mt(identity: str) -> ModulationFormat:
    """Resolve a T-API ``MT`` identityref to a :class:`ModulationFormat`.

    RFC 7951 §6.8 only requires the module prefix when the identity comes
    from a different module than the leaf, which is not the case here — so
    the canonical encoding is the bare ``MT_DP-QPSK``. A prefixed spelling
    is still legal, and clients do send it, so both are accepted.

    Raises:
        ValueError: The identity is not one this twin can transmit.
    """
    bare = identity.split(":")[-1].strip()
    try:
        return MT_TO_MODULATION[bare]
    except KeyError:
        raise ValueError(
            f"Unsupported modulation technique {identity!r}; "
            f"this twin supports {sorted(MT_TO_MODULATION)}"
        ) from None


# ITU-T reference bandwidth for OSNR, 0.1 nm at 1550 nm.
OSNR_REFERENCE_BANDWIDTH_HZ = 12.5e9


def get_params(fmt: str | ModulationFormat) -> ModulationParams:
    """Return ModulationParams for a given format string or enum value."""
    key = ModulationFormat(fmt) if isinstance(fmt, str) else fmt
    return MODULATION_TABLE[key]


def osnr_to_01nm_db(
    osnr_db: float,
    fmt: str | ModulationFormat,
) -> float:
    """Re-reference an OSNR from the signal bandwidth to 0.1 nm.

    OSNR depends on the bandwidth the noise is measured over. This project
    computes it over the channel's own bandwidth — the SNR the receiver
    actually sees, and the reference the required-GSNR thresholds in
    ``MODULATION_TABLE`` are quoted against. Optical-networking literature
    and OSA traces almost always quote 0.1 nm (12.5 GHz at 1550 nm)
    instead, which for a 32 GBd channel reads 4.08 dB higher.

    The two differ by a constant, so this is a pure re-labelling of the
    same measurement — and because it is constant in dB it commutes with
    the transient layer's additive perturbations, which is why it can be
    applied at the end rather than threaded through each model.

    gnpy draws the same distinction, between ``osnr_ase`` and
    ``osnr_ase_01nm`` (``gnpy/core/elements.py``).
    """
    baud_rate_hz = get_params(fmt).baud_rate_hz
    return osnr_db + 10.0 * math.log10(
        baud_rate_hz / OSNR_REFERENCE_BANDWIDTH_HZ
    )


def slots_required_for_modulation(
    modulation_format: str | ModulationFormat,
    slot_width_hz: float,
) -> int:
    """Return the number of spectrum slots required for one channel.

    Current formats use 50 GHz channel spacing (MODULATION_TABLE). Slots
    are ceil(channel_spacing / slot_width) on the ITU-T G.694.1 flexible
    grid — e.g. 50/6.25 = 8 slots.
    """
    import math
    params = get_params(modulation_format)
    return max(1, math.ceil(params.spacing_hz / slot_width_hz))
