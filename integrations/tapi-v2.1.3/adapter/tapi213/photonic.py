"""The photonic values T-API v2.1.3 and the twin's v2.6.0 spell differently.

Frequencies: v2.1.3 ``tapi-photonic-media`` gives them in MHz (``uint64``,
"in MHz" in each leaf's description), v2.6.0 in Hz; every frequency the
twin reports is on its 6.25 GHz grid, so the MHz value is exact. Power:
v2.1.3's ``total-power`` is a ``decimal64`` in dBm with 7 fraction digits;
the twin's ``otsi-config/channel-output-power`` is in 0.01 dBm. The grid
and the modulation are enumerations in v2.1.3 and identities in v2.6.0.
"""

from __future__ import annotations

from decimal import ROUND_HALF_EVEN, Decimal
from typing import Any

from tapi213.yang import canonical_decimal

PHOTONIC_MEDIA = "PHOTONIC_MEDIA"
PM = "tapi-photonic-media"

#: v2.1.3 grid-type → v2.6.0 identity. v2.6.0 has no UNSPECIFIED.
GRID_TYPE = {
    "DWDM": "GRID_TYPE_DWDM",
    "CWDM": "GRID_TYPE_CWDM",
    "FLEX": "GRID_TYPE_FLEX",
    "GRIDLESS": "GRID_TYPE_GRIDLESS",
}
GRID_TYPE_213 = {v: k for k, v in GRID_TYPE.items()}

#: v2.1.3 adjustment-granularity → v2.6.0 identity.
GRANULARITY = {
    name: f"ADJUSTMENT_GRANULARITY_{name}"
    for name in (
        "G_100GHZ", "G_50GHZ", "G_25GHZ", "G_12_5GHZ", "G_6_25GHZ", "G_3_125GHZ",
        "UNCONSTRAINED",
    )
}
GRANULARITY_213 = {v: k for k, v in GRANULARITY.items()}

#: v2.1.3 modulation-technique → the twin's v2.6.0 standard-modulation-
#: technique. v2.1.3 names the constellation only; the twin's formats are
#: all dual-polarisation, so QPSK is DP-QPSK and 16QAM DP-16QAM. v2.1.3 has
#: no 64QAM, so a DP-64QAM lightpath reports ``UNDEFINED``.
MODULATION = {"QPSK": "MT_DP-QPSK", "16QAM": "MT_DP-QAM16"}
MODULATION_213 = {v: k for k, v in MODULATION.items()}
UNDEFINED_MODULATION = "UNDEFINED"

#: The twin's formats (its /internal name) → its v2.6.0 identity.
FORMAT_TO_MT = {"DP-QPSK": "MT_DP-QPSK", "DP-16QAM": "MT_DP-QAM16", "DP-64QAM": "MT_DP-QAM64"}
MT_TO_FORMAT = {v: k for k, v in FORMAT_TO_MT.items()}

#: The photonic layer qualifiers a connectivity-service end-point may ask
#: for: what one lightpath is (an OTSi, the assembly of that one OTSi, its
#: media channel, network media channel or OCh). The section layers (OMS,
#: OTS) and the groups of several signals or channels (OTSiG, NMCA, MCA,
#: SMC, SMCA, OTSiMCA) are not what the twin provisions.
SERVICE_QUALIFIERS = tuple(
    f"{PM}:PHOTONIC_LAYER_QUALIFIER_{q}"
    for q in ("OTSi", "OTSiA", "OTSiMC", "MC", "NMC", "OCH")
)
QUALIFIER_MC = f"{PM}:PHOTONIC_LAYER_QUALIFIER_MC"
QUALIFIER_OTSI = f"{PM}:PHOTONIC_LAYER_QUALIFIER_OTSi"

_MHZ = 1_000_000


def hz_to_mhz(hz: int | str) -> str:
    """A v2.6.0 frequency (Hz) as a v2.1.3 one (MHz), rounded to the MHz."""
    return str((int(hz) + _MHZ // 2) // _MHZ)


def mhz_to_hz(mhz: int | str) -> str:
    return str(int(mhz) * _MHZ)


def centi_dbm_to_dbm(value: str | float) -> str:
    """The twin's channel-output-power (0.01 dBm) as a v2.1.3 total-power
    (dBm, 7 fraction digits)."""
    dbm = (Decimal(str(value)) / 100).quantize(Decimal("1e-7"), rounding=ROUND_HALF_EVEN)
    return canonical_decimal(dbm, 7)


def dbm_to_centi_dbm(value: str) -> str:
    """A v2.1.3 total-power (dBm) as the twin's channel-output-power."""
    return canonical_decimal(Decimal(value) * 100, 5)


def unqualified(identity: str) -> str:
    """An identity name without its module, as the twin writes its own."""
    return identity.split(":", 1)[-1]


def frequency_constraint(constraint: Any) -> dict[str, str]:
    """A v2.6.0 frequency constraint (identities) in v2.1.3 (enumerations)."""
    out: dict[str, str] = {}
    if not isinstance(constraint, dict):
        return out
    granularity = GRANULARITY_213.get(unqualified(str(constraint.get("adjustment-granularity", ""))))
    grid = GRID_TYPE_213.get(unqualified(str(constraint.get("grid-type", ""))))
    if granularity:
        out["adjustment-granularity"] = granularity
    if grid:
        out["grid-type"] = grid
    return out
