"""EGN/GN-model implementation of ``PhysicalBackend``.

Selected at startup via ``physics.backend: egn`` (YAML) or
``--physics-backend egn`` (CLI). The propagation model is a clean-room
implementation of the closed-form Gaussian-Noise expressions (see
``physics/egn_kernel.py`` for citations); the network is sourced from
the same GNPy JSON file that the GNPy backend uses, translated to an
EGN-shaped (link, span) view via ``loader/egn_topology.py``.

How a channel is evaluated
--------------------------
Each link (terminal to terminal) is walked once for a *reference channel*
at the equipment library's SI power: the booster after the source ROADM,
then each fiber — connector and padding losses included — and the
amplifier after it. Amplifiers hold the operating point GNPy's design gave
them (power mode: output at the reference power plus ``delta_p``; gain
mode: ``gain_target``), and their noise figure is GNPy's own NF model at
that gain. That gives the reference channel's power at every amplifier
input and every fiber input (``_LinkPlan``).

A channel launched at ``P`` sits ``P − SI power_dbm`` above the reference
everywhere — amplifiers and ROADMs keep that offset, as GNPy's
``delta_pdb`` — so its ASE and NLI follow from the plan without walking the
link again. Where an amplifier's equipment model varies over frequency (NF
ripple, gain ripple, a tilt target), the plan also holds what a channel's
own frequency adds (``_LinkProfile``): GNPy's NF ripple at each amplifier,
and the gain deviations accumulated up to each amplifier and fiber input,
with the SI comb carried along the link as GNPy would propagate it.

A channel's neighbours are the *admitted lightpaths*: each one adds
cross-channel NLI in exactly the fibers both paths traverse, at its own
power and frequency. The line is therefore as loaded as the network is,
which is the difference from the GNPy backend (fully loaded SI comb).

With ``physics.nli_model: egn`` (the default) each neighbour's
cross-channel NLI is then corrected for its modulation format
(``egn_kernel.cross_channel_correction``, Semrau 2019 Eq. 15), once per
*co-propagation run* — a stretch of consecutive fibers both routes
traverse — with the single-span term only where the neighbour's light
enters the run straight from its transmitter. ``gn`` leaves the plain GN
model, which is what GNPy's ``gn_model_analytic`` computes.

This backend ships zero runtime dependency on
``optical-networking-gym`` — the EGN library is a *code reference*
under GPL-3.0, not an import.
"""

from __future__ import annotations

import itertools
import json
import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, NamedTuple

import numpy as np

from twinlight.config import TwinConfig
from twinlight.loader.egn_topology import (
    DEFAULT_NF_DB,
    EgnAmplifierData,
    EgnNodeKind,
    EgnSpanData,
    EgnTopologyData,
)
from twinlight.loader.egn_topology import (
    convert as convert_to_egn,
)
from twinlight.loader.gnpy_topology import (
    GnpyTopology,
    load_gnpy_topology,
    parse_gnpy_topology_dict,
)
from twinlight.physics.analytical_metrics import (
    chromatic_dispersion_ps_per_nm,
    latency_ms,
    pmd_ps,
)
from twinlight.physics.backend import LitChannel
from twinlight.physics.channel_plan import (
    common_band,
    load_spectral_defaults,
    si_comb,
)
from twinlight.physics.egn_kernel import (
    DEFAULT_BETA_2_S2_PER_M,
    DEFAULT_GAMMA_PER_W_PER_M,
    FiberSpan,
    Neighbour,
    NoiseBudget,
    RunFiber,
    ase_power,
    cross_channel_correction,
    db_per_km_to_neper_per_m,
    dbm_to_w,
    nf_db_to_linear,
    pump_nli_power,
    self_channel_nli_power,
)
from twinlight.physics.element_params import (
    ParamValidationError as _ParamValidationError,
)
from twinlight.physics.gnpy_adapter import OpmBaseline
from twinlight.physics.modulation import get_params

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Amplifier placement and equipment models
# ---------------------------------------------------------------------------

# EDFA UID → the bands it passes (``Edfa.params.bands`` of the designed network).
EdfaBands = dict[str, list[dict[str, Any]]]
# Noise figure [dB] of one amplifier at (gain [dB], per-channel input [dBm]).
NoiseFigureModel = Callable[[float, float], float]


@dataclass(frozen=True)
class ReferenceComb:
    """The channels an amplifier's gain profile is normalised over: the SI
    comb (``physics/channel_plan.py:si_comb``)."""

    frequency_hz: np.ndarray
    baud_rate_hz: float
    slot_width_hz: float
    roll_off: float


@dataclass(frozen=True)
class FrequencyResponse:
    """How one amplifier's noise figure and gain vary over frequency.

    ``evaluate(gain_db, comb, input_dbm, frequency_hz)`` gives, at the
    operating gain ``gain_db`` with the comb's channels at ``input_dbm``
    (one per comb channel) at the amplifier input, the NF ripple [dB] (the
    NF minus the band average) and the gain minus the operating gain [dB],
    at each of ``frequency_hz``. Both are linear in frequency between
    consecutive ``knots_hz``.
    """

    knots_hz: np.ndarray
    evaluate: Callable[
        [float, ReferenceComb, np.ndarray, np.ndarray], tuple[np.ndarray, np.ndarray]
    ]


@dataclass(frozen=True)
class EquipmentModels:
    """What the equipment library adds to the topology JSON.

    Empty when no library is configured: amplifiers then use the noise
    figure their JSON gives and fibers the standard SSMF nonlinearity.
    """

    edfa_bands: EdfaBands
    noise_figure: dict[str, NoiseFigureModel]
    # Fiber UID → (γ [1/W/m], |β₂| [s²/m]) at the fiber's reference frequency.
    nonlinearity: dict[str, tuple[float, float]]
    # EDFA UID → its frequency response, for the amplifiers whose model
    # varies over frequency (an NF or gain ripple, or a tilt target); an
    # amplifier absent here has a flat NF and gain.
    frequency_response: dict[str, FrequencyResponse] = field(default_factory=dict)


_NO_MODELS = EquipmentModels(edfa_bands={}, noise_figure={}, nonlinearity={})


def _load_topology_with_amplifiers(config: TwinConfig) -> tuple[GnpyTopology, EquipmentModels]:
    """Parse the topology, applying GNPy's amplifier design when possible.

    The GN model needs every span to end in an amplifier: hand it a single
    un-split 336 km span and it charges one amplifier with ~67 dB of gain,
    putting GSNR tens of dB below anything physical.

    GNPy solves exactly this in ``designed_network()``, which splits long
    fibers into sub-spans, inserts boosters and preamplifiers, and sets
    every amplifier's operating point. gnpy is a hard dependency of this
    project regardless of the selected backend, so we reuse that result
    rather than reimplementing it: the designed network is serialised back
    to GNPy JSON — the same schema this loader already reads — so the EGN
    converter consumes it unchanged and both backends end up with identical
    amplifier placement and operating points.

    Design needs an equipment library. Without one (``gnpy.equipment``
    unset) the topology is used exactly as written, which stays correct
    for topologies that already carry their own amplifiers and keeps the
    EGN backend usable with no equipment file at all.

    Also returns the equipment models of the designed elements (bands,
    noise-figure models, fiber nonlinearity); empty when the topology was
    not designed.
    """
    if config.gnpy.equipment is None:
        logger.info(
            "EGN backend: no gnpy.equipment configured — using the topology as "
            "written. Bare fiber spans will each be modelled as one amplified "
            "span, which understates GSNR on long spans."
        )
        return load_gnpy_topology(config.gnpy.topology), _NO_MODELS

    try:
        designed, models = _designed_topology_json(
            config.gnpy.topology, config.gnpy.equipment
        )
    except Exception:
        # A design failure must never take the backend down: the raw
        # topology still yields a usable, if pessimistic, model.
        logger.warning(
            "EGN backend: GNPy amplifier design failed — falling back to the "
            "topology as written. QoT on bare-fiber spans will be pessimistic.",
            exc_info=True,
        )
        return load_gnpy_topology(config.gnpy.topology), _NO_MODELS

    topo = parse_gnpy_topology_dict(designed, name=config.gnpy.topology.stem)
    logger.info(
        "EGN backend: applied GNPy amplifier design (%d elements)",
        len(topo.elements),
    )
    return topo, models


def _designed_topology_json(
    topology_path: Path, equipment_path: Path,
) -> tuple[dict, EquipmentModels]:
    """Return the GNPy-designed network, serialised back to GNPy JSON, and
    the equipment models of its elements (which the JSON does not carry)."""
    from gnpy.tools.json_io import load_equipment, network_from_json, network_to_json
    from gnpy.tools.worker_utils import designed_network

    equipment = load_equipment(str(equipment_path))
    # network_from_json mutates the document it is handed (it pops keys
    # while building elements), so give it a freshly parsed copy.
    network = network_from_json(json.loads(topology_path.read_text()), equipment)
    network, _ref_req, _ref_chan = designed_network(equipment, network)
    result: dict = network_to_json(network)
    edfas = [el for el in network.nodes() if type(el).__name__ == "Edfa"]
    fibers = [el for el in network.nodes() if type(el).__name__ == "Fiber"]
    models = EquipmentModels(
        edfa_bands={el.uid: list(el.params.bands) for el in edfas},
        noise_figure={el.uid: _gnpy_noise_figure(el) for el in edfas},
        nonlinearity={
            el.uid: (
                float(el.gamma(el.params.ref_frequency)),
                abs(float(el.beta2(el.params.ref_frequency))),
            )
            for el in fibers
        },
        frequency_response={
            el.uid: _gnpy_frequency_response(el)
            for el in edfas if _varies_over_frequency(el)
        },
    )
    return result, models


def _gnpy_noise_figure(edfa: Any) -> NoiseFigureModel:
    """GNPy's noise-figure model of one designed amplifier.

    ``Edfa._calc_nf(avg=True)`` is the per-type model GNPy itself uses when
    it propagates (variable gain, fixed gain, polynomial fit, dual stage,
    the OpenROADM masks). It reads the operating gain from
    ``effective_gain`` and, for the OpenROADM types, the input power, so
    those are set before each call; the element is private to this
    backend. Without a ripple: the NF is the band average.
    """

    def noise_figure_db(gain_db: float, input_dbm: float) -> float:
        edfa.effective_gain = gain_db
        # The OpenROADM masks read the per-channel input power of a
        # 50 GHz-slot channel: one such channel at the given power.
        edfa.pin_db = input_dbm
        edfa.nch = 1
        edfa.slot_width = 50e9
        return float(edfa._calc_nf(avg=True))

    return noise_figure_db


def _varies_over_frequency(edfa: Any) -> bool:
    """Whether GNPy gives the amplifier's channels different NFs or gains:
    an NF or gain ripple in its equipment model, or a tilt target (which
    ``Edfa._gain_profile`` applies through the dynamic gain tilt). Without
    them ``_calc_nf`` adds a zero ripple and the gain profile is flat."""
    params = edfa.params
    return bool(
        np.any(np.asarray(params.nf_ripple, dtype=float) != 0.0)
        or np.any(np.asarray(params.gain_ripple, dtype=float) != 0.0)
        or edfa.tilt_target
    )


def _gnpy_frequency_response(edfa: Any) -> FrequencyResponse:
    """GNPy's frequency-resolved model of one designed amplifier.

    When GNPy propagates, ``Edfa.interpol_params`` gives each channel its
    own noise figure and gain:

    - NF(f) = nf_avg + nf_ripple(f) (``Edfa._calc_nf``), the band average of
      ``_gnpy_noise_figure`` plus the equipment model's ripple;
    - G(f) = gain_ripple(f) + gain_flatmax − voa + dgt(f)·x
      (``Edfa._gain_profile``; dynamic gain tilt of di Muro, J. Lightwave
      Technol. 18(3):343, 2000 [diMuro_2000]), where voa and x make the gain
      averaged over the carriers, at their input powers, the operating gain
      and give the tilt target.

    nf_ripple, gain_ripple and dgt are the equipment tables interpolated
    linearly over GNPy's grid (``arrange_frequencies`` from f_min to f_max,
    then ``numpy.interp``), so both responses are linear between the grids'
    points, ``knots_hz``.

    ``evaluate`` runs ``interpol_params`` on the comb at its input powers, so
    voa and x are GNPy's own. G(f) is affine in the interpolated gain ripple
    and dgt with the ripple's coefficient one, so x and the constant follow
    exactly from the comb's gains (a straight-line fit with no residual),
    and the response is GNPy's at any frequency, not only the comb's. The
    element is private to this backend; each call sets what it reads.
    """
    from gnpy.core.info import create_arbitrary_spectral_information
    from gnpy.core.utils import arrange_frequencies

    params = edfa.params

    def table(values: Any) -> tuple[np.ndarray, np.ndarray]:
        values = np.atleast_1d(np.asarray(values, dtype=float))
        return arrange_frequencies(values.size, params.f_min, params.f_max), values

    nf_grid, nf_ripple = table(params.nf_ripple)
    gain_grid, gain_ripple = table(params.gain_ripple)
    dgt_grid, dgt = table(params.dgt)
    knots = np.unique(np.concatenate((nf_grid, gain_grid, dgt_grid)))

    def evaluate(
        gain_db: float, comb: ReferenceComb, input_dbm: np.ndarray, frequency_hz: np.ndarray,
    ) -> tuple[np.ndarray, np.ndarray]:
        edfa.effective_gain = gain_db
        edfa.interpol_params(create_arbitrary_spectral_information(
            comb.frequency_hz, pch=10.0 ** (input_dbm / 10.0) * 1e-3,
            baud_rate=comb.baud_rate_hz, slot_width=comb.slot_width_hz,
            roll_off=comb.roll_off, tx_osnr=100.0,
        ))
        # interpol_params may lower effective_gain to the amplifier's p_max:
        # the deviation is taken from the gain it settled on.
        offset = (np.asarray(edfa.gprofile, dtype=float) - edfa.effective_gain
                  - edfa.interpol_gain_ripple)
        tilt = np.asarray(edfa.interpol_dgt, dtype=float)
        if np.ptp(tilt) > 0.0:
            slope, constant = (float(c) for c in np.polyfit(tilt, offset, 1))
        else:
            slope, constant = 0.0, float(np.mean(offset))
        if np.max(np.abs(offset - (slope * tilt + constant))) > 1e-6:
            raise ValueError(f"{edfa.uid}: GNPy's gain profile is not ripple + tilt")
        frequency_hz = np.asarray(frequency_hz, dtype=float)
        gain = (np.interp(frequency_hz, gain_grid, gain_ripple)
                + slope * np.interp(frequency_hz, dgt_grid, dgt) + constant)
        return np.interp(frequency_hz, nf_grid, nf_ripple), gain

    return FrequencyResponse(knots_hz=knots, evaluate=evaluate)


# Per-attribute writable contract — mirrors physics/element_params.py
# with the subset the GN model reads: a fiber's attenuation and its input
# padding, an amplifier's noise figure. ROADM knobs and EDFA gain/tilt/VOA
# have no EGN-side state to write, so /config rejects them here.
_EGN_FIBER_ATTRS = ("loss_coef", "att_in")
_EGN_EDFA_ATTRS = ("nf0",)


# ---------------------------------------------------------------------------
# Link plans: the reference channel's power along a link
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _AmplifierStage:
    """One amplifier as the reference channel sees it."""

    uid: str | None            # None: the implicit amplifier after a bare span
    input_dbm: float           # reference channel at the amplifier input
    gain_db: float
    noise_figure_db: float     # band average (GNPy's nf_avg), or an nf0 write


@dataclass(frozen=True)
class _FiberStage:
    """One fiber as the reference channel sees it."""

    uid: str
    span: FiberSpan
    input_dbm: float           # reference channel at the fiber input
    length_km: float


def _at(knots: np.ndarray, table: np.ndarray, frequency_hz: np.ndarray) -> np.ndarray:
    """Every row of ``table`` at each of ``frequency_hz``: (rows, frequencies).

    The rows are linear between consecutive ``knots`` and held at the end
    values beyond them, which is what ``numpy.interp`` does to one row.
    """
    f = np.clip(frequency_hz, knots[0], knots[-1])
    i = np.clip(np.searchsorted(knots, f, side="right") - 1, 0, knots.size - 2)
    w = (f - knots[i]) / (knots[i + 1] - knots[i])
    result: np.ndarray = table[:, i] * (1.0 - w) + table[:, i + 1] * w
    return result


@dataclass(frozen=True)
class _LinkProfile:
    """What a channel's own frequency changes along a link whose amplifiers
    vary over frequency (``FrequencyResponse``).

    ``rows`` are functions of frequency sampled at ``knots_hz``, linear
    between consecutive knots and constant beyond the ends, as the
    amplifiers' responses are, so :func:`_at` gives them exactly at any
    frequency: per amplifier its NF ripple (the NF minus the stage's band
    average), then per amplifier and per fiber the power offset at its
    input — a channel's power minus the reference channel's there. The
    offsets are zero at the link's start, where a ROADM (or the
    transmitter) sets every channel to its target.
    """

    knots_hz: np.ndarray
    rows: np.ndarray       # (2 × amplifiers + fibers, knots)
    amplifiers: int

    def at(self, frequency_hz: float) -> tuple[list[float], list[float], list[float]]:
        """At one frequency: each amplifier's NF ripple and input offset,
        and each fiber's input offset [dB]."""
        values = _at(self.knots_hz, self.rows, np.array([frequency_hz]))[:, 0].tolist()
        n = self.amplifiers
        return values[:n], values[n:2 * n], values[2 * n:]

    def fiber_offsets(self, frequency_hz: np.ndarray) -> list[list[float]]:
        """Each fiber's input offset [dB] at each of ``frequency_hz``."""
        rows = self.rows[2 * self.amplifiers:]
        result: list[list[float]] = _at(self.knots_hz, rows, frequency_hz).tolist()
        return result


@dataclass(frozen=True)
class _LinkPlan:
    amplifiers: tuple[_AmplifierStage, ...]
    fibers: tuple[_FiberStage, ...]
    # None when every amplifier of the link is flat: every channel then sits
    # at the reference channel's power, offset by its launch power.
    profile: _LinkProfile | None = None


@dataclass(frozen=True)
class _Pump:
    """A lit channel as a neighbour of the channel under test."""

    frequency_hz: float
    offset_hz: float           # its frequency minus the channel under test's
    power_offset_db: float     # its launch power above the reference channel's
    baud_rate_hz: float
    excess_kurtosis: float
    # The fibers its light reaches, by UID, with their position along its
    # route (0: the first fiber after its transmitter). Shared with the
    # backend's per-route cache: read only.
    lit: Mapping[str, int]


class _SharedFiber(NamedTuple):
    """A fiber the channel under test shares with one pump."""

    cut_position: int    # along the channel under test's route
    pump_position: int   # along the pump's route (0: first after its transmitter)
    step: RunFiber       # the fiber, both powers and the pump's GN term in it


def _co_propagation_runs(
    shared: Sequence[_SharedFiber],
) -> list[tuple[list[RunFiber], bool]]:
    """A pump's co-propagation runs with the channel under test, from the
    fibers they share in the channel's propagation order: each maximal
    stretch of fibers consecutive along both routes, with whether the pump
    enters it at the first fiber of its own route (un-dispersed)."""
    runs: list[tuple[list[RunFiber], bool]] = []
    previous: _SharedFiber | None = None
    for item in shared:
        if previous is None or (
            item.cut_position != previous.cut_position + 1
            or item.pump_position != previous.pump_position + 1
        ):
            runs.append(([], item.pump_position == 0))
        runs[-1][0].append(item.step)
        previous = item
    return runs


class EgnBackend:
    """GN-model QoT propagation + per-element /config mutation."""

    name = "egn"
    # Baselines depend on the admitted lightpaths (module docstring).
    uses_line_load = True

    def __init__(self, config: TwinConfig) -> None:
        # Parse the topology and convert to EGN's per-span view. When an
        # equipment library is available the topology is first run through
        # GNPy's design step, so both backends see the same amplifiers.
        gnpy_topo, self._models = _load_topology_with_amplifiers(config)
        # The elements propagated over, designed when an equipment library is
        # configured: the context indexes links and the inventory from them,
        # so both backends list the same elements (PhysicalBackend).
        self.element_topology: GnpyTopology | None = gnpy_topo
        # The reference channel and design launch power: the configured
        # equipment library's SI, else GNPy's bundled one (channel_plan.py).
        self.spectral_defaults = load_spectral_defaults(config.gnpy.equipment)
        self._egn_topo: EgnTopologyData = convert_to_egn(gnpy_topo)

        # Build a uid_map mirror so the PhysicalBackend Protocol's
        # ``uid_map``-based UID presence checks (used by TapiContext's
        # apply_element_overrides and services_for_element) work
        # uniformly. Values are stand-ins carrying ``.uid`` and ``.type``.
        self.uid_map: dict[str, Any] = {
            uid: _UidStub(uid=uid, type=kind.kind.title())
            for uid, kind in self._egn_topo.gnpy_uid_index.items()
        }
        # EGN does not need GNPy's DiGraph (routing falls back to the
        # TopologyGraph k-shortest path) — Protocol requires the field.
        self.network = None
        self.available: bool = True
        # "egn": GN plus the modulation-format correction of the
        # cross-channel NLI; "gn": the plain GN model. Fixed at startup.
        self.nli_model: str = config.physics.nli_model

        # Runtime writes, element UID → {attribute: value}. An attribute
        # absent here has its loaded value; the topology itself is never
        # mutated, so a revert is just a delete.
        self._overrides: dict[str, dict[str, float]] = {}
        # Failed fibers (by GNPy fiber UID). Short-circuits
        # compute_baseline to a link-failed sentinel.
        self._failed_fibers: set[str] = set()
        # link_id → plan of the reference channel; dropped when a write
        # touches an element of the link.
        self._link_plans: dict[int, _LinkPlan] = {}
        # Route → the bands common to its amplifiers. The bands are the
        # equipment models', taken at load and never written, and a write
        # changes no link's amplifiers, so an entry never goes stale.
        self._route_bands: dict[tuple[str, ...], list[tuple[float, float]]] = {}
        # Route → the fibers its light reaches, each with its position along
        # the route (0: the first fiber after the transmitter); dropped on
        # every cut or restore, the only thing that changes it.
        self._route_lit_fibers: dict[tuple[str, ...], dict[str, int]] = {}

        logger.info(
            "EGN backend ready: %d links, %d spans, %d boosters",
            len(self._egn_topo.links),
            sum(len(lnk.spans) for lnk in self._egn_topo.links),
            sum(lnk.booster is not None for lnk in self._egn_topo.links),
        )

    # -- QoT propagation -------------------------------------------------

    async def compute_baseline(
        self,
        path_uids: list[str],
        modulation_format: str,
        *,
        centre_frequency_hz: float,
        media_channel_width_hz: float,
        launch_power_dbm: float,
        line_load: Sequence[LitChannel] = (),
    ) -> OpmBaseline | None:
        """The channel's QoT with the lightpaths in ``line_load`` lit.

        ``media_channel_width_hz`` is not needed: neighbours are the
        admitted channels, which occupy their own blocks.
        """
        link_ids = self._links_for_path(path_uids)
        if link_ids is None:
            # No leg of the route resolved to an EGN link — skip silently
            # so OPM falls back to mock data rather than reporting the
            # "no spans" saturated GSNR as if it were a real measurement.
            return None
        plans = [self._link_plan(link_id) for link_id in link_ids]
        fiber_uids = [f.uid for plan in plans for f in plan.fibers]
        edfa_uids = [a.uid for plan in plans for a in plan.amplifiers if a.uid is not None]

        # Failure can be flagged against either the route's own fiber UIDs
        # or the (possibly design-split) span UIDs, depending on which
        # topology the caller addressed.
        failed = self._failed_fibers
        if failed and (failed.intersection(path_uids) or failed.intersection(fiber_uids)):
            return OpmBaseline(
                gsnr_db=0.0, osnr_ase_db=0.0, cd_ps_nm=0.0, pmd_ps=0.0,
                latency_ms=0.0, total_fiber_km=0.0, status="link-failed",
            )

        baud_hz = get_params(modulation_format).baud_rate_hz
        # Every power along the line is the reference channel's plus this
        # offset (amplifiers and ROADMs keep it, as GNPy's delta_pdb).
        offset_db = launch_power_dbm - self.spectral_defaults.power_dbm
        pumps = self._pumps(line_load, centre_frequency_hz, baud_hz)
        fiber_set = set(fiber_uids)
        # Fiber UID → the pumps in it (indices into ``pumps``), in
        # ``line_load`` order.
        neighbours: dict[str, list[int]] = {}
        for index, pump in enumerate(pumps):
            for uid in pump.lit.keys() & fiber_set:
                neighbours.setdefault(uid, []).append(index)
        # Per pump, the fibers it shares with this channel in propagation
        # order, for the modulation-format correction.
        correcting = self.nli_model == "egn"
        shared: list[list[_SharedFiber]] = [[] for _ in pumps] if correcting else []

        budget = NoiseBudget()
        position = 0  # of the fiber along this channel's route
        for plan in plans:
            # Where the link's amplifiers vary over frequency, this channel
            # and each pump are offset from the reference channel by their
            # own frequency's gain deviation, and the ASE takes this
            # channel's NF there; a flat link adds nothing.
            profile = plan.profile
            if profile is not None:
                nf_ripple, amp_offset, fiber_offset = profile.at(centre_frequency_hz)
                # The pumps in this link: pump index → its column.
                column = {index: c for c, index in enumerate(sorted({
                    index for fiber in plan.fibers for index in neighbours.get(fiber.uid, ())
                }))}
                pump_offset = profile.fiber_offsets(
                    np.array([pumps[index].frequency_hz for index in column]),
                ) if column else []
            for j, amp in enumerate(plan.amplifiers):
                nf_db = amp.noise_figure_db
                input_dbm = amp.input_dbm + offset_db
                if profile is not None:
                    nf_db += nf_ripple[j]
                    input_dbm += amp_offset[j]
                budget.add_ase(
                    ase_power(nf_db_to_linear(nf_db), baud_hz, centre_frequency_hz),
                    dbm_to_w(input_dbm),
                )
            for i, fiber in enumerate(plan.fibers):
                cut_dbm = fiber.input_dbm + offset_db
                if profile is not None:
                    cut_dbm += fiber_offset[i]
                cut_w = dbm_to_w(cut_dbm)
                # Each pump's GN term, summed in line-load order as
                # cross_channel_nli_power sums them.
                cross: list[float] = []
                for index in neighbours.get(fiber.uid, ()):
                    pump = pumps[index]
                    pump_dbm = fiber.input_dbm + pump.power_offset_db
                    if profile is not None:
                        pump_dbm += pump_offset[i][column[index]]
                    pump_w = dbm_to_w(pump_dbm)
                    nli_w = pump_nli_power(
                        fiber.span, cut_w, baud_hz,
                        Neighbour(pump.offset_hz, pump_w, pump.baud_rate_hz),
                    )
                    cross.append(nli_w)
                    if correcting:
                        shared[index].append(_SharedFiber(
                            position, pump.lit[fiber.uid],
                            RunFiber(fiber.span, cut_w, pump_w, nli_w),
                        ))
                budget.add_nli(self_channel_nli_power(fiber.span, cut_w, baud_hz) + sum(cross),
                               cut_w)
                position += 1
        if correcting:
            budget.add_nli_inverse_snr(self._format_correction(pumps, shared, baud_hz))
        qot = budget.result()
        # Treat infinite GSNR (no noise source) as a saturated 60 dB so
        # the BER calculation downstream stays finite.
        lengths_km = [f.length_km for plan in plans for f in plan.fibers]
        total_km = sum(lengths_km)
        return OpmBaseline(
            gsnr_db=min(qot.gsnr_db, 60.0),
            osnr_ase_db=min(qot.osnr_ase_db, 60.0),
            cd_ps_nm=chromatic_dispersion_ps_per_nm(total_km),
            pmd_ps=pmd_ps(total_km),
            latency_ms=latency_ms(total_km),
            total_fiber_km=total_km,
            edfa_uids=edfa_uids,
            fiber_uids=fiber_uids,
            fiber_lengths_km=lengths_km,
            pdl_elements=self._pdl_hinges(path_uids),
        )

    def _pumps(
        self,
        line_load: Sequence[LitChannel],
        centre_frequency_hz: float,
        baud_hz: float,
    ) -> list[_Pump]:
        """The lit channels as neighbours of the channel under test, in
        ``line_load`` order.

        A lit channel counts only in the fibers its own route traverses and
        its light reaches: up to the first failed fiber, not past it. One
        whose signal would overlap the channel under test cannot share a
        fiber with it (spectrum assignment forbids it), so it is left out.
        """
        reference_dbm = self.spectral_defaults.power_dbm
        pumps: list[_Pump] = []
        for channel in line_load:
            offset_hz = channel.centre_frequency_hz - centre_frequency_hz
            if abs(offset_hz) < (baud_hz + channel.baud_rate_hz) / 2:
                continue
            lit = self._route_lit_fibers.get(channel.path_uids)
            if lit is None:
                lit = {
                    uid: position
                    for position, uid in enumerate(self._lit_fibers(list(channel.path_uids)))
                }
                self._route_lit_fibers[channel.path_uids] = lit
            pumps.append(_Pump(
                frequency_hz=channel.centre_frequency_hz,
                offset_hz=offset_hz,
                power_offset_db=channel.launch_power_dbm - reference_dbm,
                baud_rate_hz=channel.baud_rate_hz,
                excess_kurtosis=channel.excess_kurtosis,
                lit=lit,
            ))
        return pumps

    @staticmethod
    def _format_correction(
        pumps: Sequence[_Pump],
        shared: Sequence[Sequence[_SharedFiber]],
        baud_hz: float,
    ) -> float:
        """The modulation-format correction of the channel's inverse SNR:
        every pump's, over each of its co-propagation runs with the channel
        (``egn_kernel.cross_channel_correction``). ``shared[i]`` are the
        fibers pump ``i`` shares with the channel, in propagation order."""
        total = 0.0
        for pump, fibers in zip(pumps, shared, strict=True):
            if pump.excess_kurtosis == 0.0:
                continue
            for run, undispersed in _co_propagation_runs(fibers):
                total += cross_channel_correction(
                    run, baud_hz, pump.offset_hz, pump.baud_rate_hz, pump.excess_kurtosis,
                    pump_undispersed=undispersed,
                )
        return total

    def route_fibers(self, path_uids: list[str]) -> list[str]:
        """The designed spans of the route's links: the ``fiber_uids`` a
        baseline of the route reports."""
        link_ids = self._links_for_path(path_uids) or []
        return [f.uid for link_id in link_ids for f in self._link_plan(link_id).fibers]

    def _lit_fibers(self, path_uids: list[str]) -> list[str]:
        """The fibers of a route its light reaches, in order: all of them, or
        those before the first failed one (the transmitter still emits; the
        cut stops the light)."""
        index = self._egn_topo.gnpy_uid_index
        terminals = [
            uid for uid in path_uids
            if (loc := index.get(uid)) is not None and loc.kind in ("roadm", "transceiver")
        ]
        lit: list[str] = []
        position = 0  # where in path_uids the current leg starts
        for source, target in itertools.pairwise(terminals):
            end = path_uids.index(target, position)
            leg = path_uids[position:end]
            position = end
            link_id = self._egn_topo.link_by_endpoints.get((source, target))
            if link_id is None:
                continue
            fibers = [f.uid for f in self._link_plan(link_id).fibers]
            # A failure named by a route UID the design renamed (a split
            # fiber) cuts the leg it lies on, from its start.
            if self._failed_fibers.intersection(leg) - set(fibers):
                return lit
            for uid in fibers:
                if uid in self._failed_fibers:
                    return lit
                lit.append(uid)
        return lit

    def _link_plan(self, link_id: int) -> _LinkPlan:
        """Walk one link with the reference channel (module docstring)."""
        cached = self._link_plans.get(link_id)
        if cached is not None:
            return cached
        link = self._egn_topo.links[link_id]
        reference = self.spectral_defaults.power_dbm
        amplifiers: list[_AmplifierStage] = []
        fibers: list[_FiberStage] = []

        # The fiber launch level. Without a booster the first fiber is
        # launched at the reference power (the ROADM output is not modelled).
        level = reference
        if link.booster is not None:
            level, stage = self._booster(link.booster, reference)
            if stage is not None:
                amplifiers.append(stage)

        for span in link.spans:
            loss_coef = self._value(span.fiber_uid, "loss_coef", span.attenuation_db_per_km)
            att_in = self._value(span.fiber_uid, "att_in", span.att_in_db)
            fiber_in = level - span.con_in_db - att_in
            gamma, beta2 = self._models.nonlinearity.get(
                span.fiber_uid, (DEFAULT_GAMMA_PER_W_PER_M, DEFAULT_BETA_2_S2_PER_M),
            )
            fibers.append(_FiberStage(
                uid=span.fiber_uid,
                span=FiberSpan(
                    length_m=span.length_km * 1e3,
                    attenuation_neper_per_m=db_per_km_to_neper_per_m(loss_coef),
                    gamma_per_w_per_m=gamma,
                    beta2_s2_per_m=beta2,
                ),
                input_dbm=fiber_in,
                length_km=span.length_km,
            ))
            fiber_out = fiber_in - loss_coef * span.length_km - span.con_out_db
            level, stage = self._inline_amplifier(span, fiber_out, restore_dbm=level)
            amplifiers.append(stage)

        plan = _LinkPlan(
            amplifiers=tuple(amplifiers), fibers=tuple(fibers),
            # One amplifier follows each fiber; any other is the booster,
            # which precedes them all.
            profile=self._link_profile(amplifiers, boosted=len(amplifiers) > len(fibers)),
        )
        self._link_plans[link_id] = plan
        return plan

    def _link_profile(
        self, amplifiers: Sequence[_AmplifierStage], *, boosted: bool,
    ) -> _LinkProfile | None:
        """The link's per-frequency offsets (``_LinkProfile``), or None when
        none of its amplifiers varies over frequency.

        The SI comb is carried along the link as GNPy propagates it: it
        leaves the ROADM flat at the reference power, each amplifier applies
        its gain profile, normalised over the comb at the per-channel powers
        reaching it, and the fibers' flat losses keep the differences. The
        ROADM at the far end equalises every channel again, so the offsets
        start from zero on every link.
        """
        responses: list[FrequencyResponse | None] = []
        for stage in amplifiers:
            response = (self._models.frequency_response.get(stage.uid)
                        if stage.uid is not None else None)
            responses.append(response)
        if not any(responses):
            return None
        defaults = self.spectral_defaults
        # The comb the line carries: the SI channels inside the band every
        # amplifier of the link passes (each would drop the others).
        frequency, in_band = si_comb(defaults, common_band(
            [self._models.edfa_bands[stage.uid] for stage in amplifiers
             if stage.uid in self._models.edfa_bands],
            defaults,
        ))
        comb = ReferenceComb(
            frequency_hz=frequency[in_band], baud_rate_hz=defaults.baud_rate_hz,
            slot_width_hz=defaults.spacing_hz, roll_off=defaults.roll_off,
        )
        knots = np.unique(np.concatenate([r.knots_hz for r in responses if r is not None]))
        # Evaluated at the knots (the profile's rows) and at the comb's
        # channels (whose powers each amplifier normalises its gain over).
        at = np.concatenate((knots, comb.frequency_hz))
        offset = np.zeros(at.size)  # after the amplifiers walked so far
        nf_rows: list[np.ndarray] = []
        input_rows: list[np.ndarray] = []
        after: list[np.ndarray] = []  # the offset after each amplifier
        for stage, response in zip(amplifiers, responses, strict=True):
            input_rows.append(offset[:knots.size])
            ripple = np.zeros(knots.size)
            if response is not None:
                try:
                    nf, gain = response.evaluate(
                        stage.gain_db, comb, stage.input_dbm + offset[knots.size:], at,
                    )
                except Exception:  # a gap in a model must not stop the QoT
                    logger.warning("GNPy frequency response failed for %s; taken as flat",
                                   stage.uid, exc_info=True)
                else:
                    ripple = nf[:knots.size]
                    offset = offset + gain
            nf_rows.append(ripple)
            after.append(offset[:knots.size])
        # Fiber i follows the booster (if any) and the amplifiers after the
        # fibers before it.
        first = 1 if boosted else 0
        fiber_rows = [
            after[first + i - 1] if first + i > 0 else np.zeros(knots.size)
            for i in range(len(amplifiers) - first)
        ]
        return _LinkProfile(
            knots_hz=knots, rows=np.array(nf_rows + input_rows + fiber_rows),
            amplifiers=len(amplifiers),
        )

    def _booster(
        self, amp: EgnAmplifierData, reference_dbm: float,
    ) -> tuple[float, _AmplifierStage | None]:
        """The booster's output level and stage.

        Its output is the reference power plus ``delta_p`` (power mode) or
        the reference power; its gain is the designed ``gain_target`` (the
        ROADM's output to that level). Without a gain the input is unknown,
        so the booster adds no noise.
        """
        output = reference_dbm + (amp.delta_p_db or 0.0)
        if amp.gain_target_db is None:
            return output, None
        input_dbm = output + amp.out_voa_db - amp.gain_target_db
        return output, self._stage(amp, input_dbm, amp.gain_target_db)

    def _inline_amplifier(
        self, span: EgnSpanData, input_dbm: float, *, restore_dbm: float,
    ) -> tuple[float, _AmplifierStage]:
        """The output level and stage of the amplifier after a fiber.

        Power mode holds the output at the reference plus ``delta_p``, gain
        mode applies ``gain_target``; with neither — or with no amplifier at
        all, when an implicit one with the default noise figure stands in —
        the amplifier restores the level the span lost.
        """
        amp = span.amplifier
        reference = self.spectral_defaults.power_dbm
        if amp is None:
            return restore_dbm, _AmplifierStage(
                uid=None, input_dbm=input_dbm, gain_db=restore_dbm - input_dbm,
                noise_figure_db=DEFAULT_NF_DB,
            )
        amp_in = input_dbm - amp.in_voa_db
        if amp.delta_p_db is not None:
            output = reference + amp.delta_p_db
        elif amp.gain_target_db is not None:
            output = amp_in + amp.gain_target_db - amp.out_voa_db
        else:
            output = restore_dbm
        gain = output + amp.out_voa_db - amp_in
        return output, self._stage(amp, amp_in, gain)

    def _stage(self, amp: EgnAmplifierData, input_dbm: float, gain_db: float) -> _AmplifierStage:
        """An amplifier stage with its band-average noise figure: a /config
        ``nf0`` write, else GNPy's NF model at this gain, else the JSON's
        figure. The ripple over frequency is the link profile's."""
        nf = self._overrides.get(amp.uid, {}).get("nf0")
        if nf is None:
            model = self._models.noise_figure.get(amp.uid)
            nf = amp.noise_figure_db
            if model is not None:
                try:
                    nf = model(gain_db, input_dbm)
                except Exception:  # a gap in a model must not stop the QoT
                    logger.warning("GNPy NF model failed for %s; using %.1f dB",
                                   amp.uid, nf, exc_info=True)
        return _AmplifierStage(uid=amp.uid, input_dbm=input_dbm, gain_db=gain_db,
                               noise_figure_db=nf)

    def amplifier_bands(self, path_uids: list[str]) -> list[tuple[float, float]] | None:
        """The bands common to the path's EDFAs, as GNPy computes them
        (``find_common_range``). Without a designed topology the EDFAs' bands
        are unknown and the SI comb range applies, as GNPy does for a path
        with no amplifier."""
        key = tuple(path_uids)
        if key in self._route_bands:
            return self._route_bands[key]
        link_ids = self._links_for_path(path_uids) or []
        bands = [
            self._models.edfa_bands[a.uid]
            for link_id in link_ids
            for a in self._link_plan(link_id).amplifiers
            if a.uid in self._models.edfa_bands
        ]
        self._route_bands[key] = common = common_band(bands, self.spectral_defaults)
        return common

    # -- /config plane: per-element parameter reads/writes ---------------

    def read_attribute(self, uid: str, attr: str) -> Any:
        """The value propagation uses: a write, else the loaded value; for an
        amplifier's ``nf0``, its band-average noise figure at the current
        operating gain (a channel's NF adds the ripple at its frequency)."""
        loc = self._locate(uid)
        if loc.kind == "fiber":
            if attr not in _EGN_FIBER_ATTRS:
                self._reject_unsupported("Fiber", attr, _EGN_FIBER_ATTRS)
            span = self._span(loc)
            loaded = span.attenuation_db_per_km if attr == "loss_coef" else span.att_in_db
            return self._value(uid, attr, loaded)
        if loc.kind == "edfa":
            if attr not in _EGN_EDFA_ATTRS:
                self._reject_unsupported("Edfa", attr, _EGN_EDFA_ATTRS)
            assert loc.link_id is not None
            plan = self._link_plan(loc.link_id)
            return next(a.noise_figure_db for a in plan.amplifiers if a.uid == uid)
        # ROADM / Transceiver — no writable params under EGN.
        raise _ParamValidationError(
            f"{loc.kind.title()} {uid!r}: EGN backend exposes no writable "
            f"attributes for this element type"
        )

    def write_attribute(self, uid: str, attr: str, value: Any) -> None:
        loc = self._locate(uid)
        if loc.kind not in ("fiber", "edfa"):
            raise _ParamValidationError(
                f"{loc.kind.title()} {uid!r}: EGN backend exposes no "
                f"writable attributes for this element type"
            )
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise _ParamValidationError(
                f"{uid}.{attr}: expected float, got {type(value).__name__}"
            )
        numeric = float(value)
        supported = _EGN_FIBER_ATTRS if loc.kind == "fiber" else _EGN_EDFA_ATTRS
        if attr not in supported:
            self._reject_unsupported(loc.kind.title(), attr, supported)
        spec = self.supported_attributes()[loc.kind.title()][attr]
        if not spec["min"] <= numeric <= spec["max"]:
            raise _ParamValidationError(
                f"{uid}.{attr}={numeric} out of range "
                f"[{spec['min']:g}, {spec['max']:g}] {spec['unit']}"
            )
        self._set(uid, attr, numeric)

    def read_all_attributes(self, uid: str) -> dict[str, Any]:
        loc = self._locate(uid)
        if loc.kind == "fiber":
            return {attr: self.read_attribute(uid, attr) for attr in _EGN_FIBER_ATTRS}
        if loc.kind == "edfa":
            return {attr: self.read_attribute(uid, attr) for attr in _EGN_EDFA_ATTRS}
        return {}

    def capture_attribute(self, uid: str, attr: str) -> Any:
        """The written value, or None while the attribute has its loaded
        value; :meth:`restore_attribute` puts it back."""
        self.read_attribute(uid, attr)  # same KeyError / validation errors
        return self._overrides.get(uid, {}).get(attr)

    def restore_attribute(self, uid: str, attr: str, token: Any) -> None:
        self._locate(uid)
        if token is None:
            self._overrides.get(uid, {}).pop(attr, None)
            self._invalidate(uid)
        else:
            self._set(uid, attr, float(token))

    def supported_attributes(self) -> dict[str, dict[str, dict[str, Any]]]:
        return {
            "Fiber": {
                "loss_coef": {"type": "float", "unit": "dB/km",
                              "min": 0.0, "max": 2.0,
                              "description": "Span attenuation coefficient"},
                "att_in": {"type": "float", "unit": "dB",
                           "min": 0.0, "max": 20.0,
                           "description": "Padding attenuation at the fiber input"},
            },
            "Edfa": {
                "nf0": {"type": "float", "unit": "dB",
                        "min": 3.0, "max": 12.0,
                        "description": "Amplifier noise figure, band average "
                                       "(replaces the equipment model's figure at "
                                       "the operating gain; the model's NF ripple, "
                                       "if it has one, still applies per channel)"},
            },
            "Roadm": {},  # no writable params under EGN
        }

    def redesign(self) -> None:
        """EGN has no separate equalisation step; reject loudly so the
        /config router can convert this to a 501."""
        raise NotImplementedError(
            "redesign is not supported by the EGN backend"
        )

    # -- Element kind queries & failure hook ----------------------------

    def is_fiber(self, uid: str) -> bool:
        loc = self._egn_topo.gnpy_uid_index.get(uid)
        return loc is not None and loc.kind == "fiber"

    def notify_fiber_failed(self, fiber_uid: str, failed: bool) -> None:
        """Idempotent flag toggle. Called by ``TapiContext.set_link_failed``
        after the routing graphs are mutated, so EGN's compute_baseline
        short-circuits to ``status="link-failed"`` for any service
        traversing a failed span. The GNPy backend gets failure for
        free from graph-edge removal — this backend has no graph, so
        it tracks the set explicitly."""
        if failed:
            self._failed_fibers.add(fiber_uid)
        else:
            self._failed_fibers.discard(fiber_uid)
        self._route_lit_fibers.clear()

    # -- Internals -------------------------------------------------------

    def _links_for_path(self, path_uids: list[str]) -> list[int] | None:
        """Resolve a route to its EGN links, in propagation order.

        Routes are computed over the topology as written, so their fiber
        UIDs do not survive GNPy's amplifier design — it splits a long
        fiber into ``…_(1/4)``-style sub-spans under new UIDs. Matching
        individual fibers would therefore silently resolve to *no* spans
        on a designed topology, and an empty span list reads as infinite
        GSNR.

        The terminals are the stable part: design never renames a ROADM
        or transceiver. So walk the route's terminals in order and look
        up each consecutive pair as an EGN link. This is correct for both
        the as-written and the designed topology, and needs no knowledge of
        GNPy's sub-span naming convention.

        Returns None when no leg of the route resolved to a link.
        """
        link_ids = [
            link_id
            for pair in itertools.pairwise(self._route_terminals(path_uids))
            # Legs with no fiber (a transceiver's access hop to its own
            # ROADM) are not EGN links; they contribute no noise.
            if (link_id := self._egn_topo.link_by_endpoints.get(pair)) is not None
        ]
        return link_ids or None

    def _route_terminals(self, path_uids: list[str]) -> list[str]:
        """The route's ROADMs and transceivers, in order."""
        index = self._egn_topo.gnpy_uid_index
        # Keep only UIDs the designed topology knows as terminals. A raw
        # fiber UID from the route is absent from the designed index; it
        # must be dropped, not defaulted to a terminal, or it would break
        # the ROADM adjacency the link lookup depends on.
        return [
            uid for uid in path_uids
            if (loc := index.get(uid)) is not None
            and loc.kind in ("roadm", "transceiver")
        ]

    def _pdl_hinges(self, path_uids: list[str]) -> list[tuple[str, str]]:
        """The route's PDL hinges in propagation order: every ROADM, and
        between two terminals the amplifiers of the link joining them.

        Hinge model of Zarkosvky & Shtaif, Opt. Lett. 45(5):1224 (2020):
        ROADMs/WSSs and EDFAs are the discrete PDL elements, the same list
        ``gnpy_adapter.compute_path_baseline`` builds from GNPy's path. The
        ROADMs carry the larger PDL (``pdl_per_roadm_db``), so leaving them
        out would understate the PDL penalty under this backend.
        """
        index = self._egn_topo.gnpy_uid_index
        hinges: list[tuple[str, str]] = []
        previous: str | None = None
        for uid in self._route_terminals(path_uids):
            if previous is not None:
                link_id = self._egn_topo.link_by_endpoints.get((previous, uid))
                if link_id is not None:
                    hinges.extend(
                        (amp.uid, "Edfa")
                        for amp in self._link_plan(link_id).amplifiers
                        if amp.uid is not None
                    )
            if index[uid].kind == "roadm":
                hinges.append((uid, "Roadm"))
            previous = uid
        return hinges

    def _locate(self, uid: str) -> EgnNodeKind:
        loc = self._egn_topo.gnpy_uid_index.get(uid)
        if loc is None:
            raise KeyError(f"Unknown element UID: {uid!r}")
        return loc

    def _span(self, loc: EgnNodeKind) -> EgnSpanData:
        assert loc.link_id is not None and loc.span_index is not None
        return self._egn_topo.links[loc.link_id].spans[loc.span_index]

    def _value(self, uid: str, attr: str, loaded: float) -> float:
        return self._overrides.get(uid, {}).get(attr, loaded)

    def _set(self, uid: str, attr: str, value: float) -> None:
        self._overrides.setdefault(uid, {})[attr] = value
        self._invalidate(uid)

    def _invalidate(self, uid: str) -> None:
        """Drop the plan of the link holding ``uid``: a fiber's loss moves
        the gain (so the noise figure) of the amplifier after it."""
        loc = self._egn_topo.gnpy_uid_index.get(uid)
        if loc is not None and loc.link_id is not None:
            self._link_plans.pop(loc.link_id, None)

    @staticmethod
    def _reject_unsupported(
        kind: str, attr: str, supported: tuple[str, ...],
    ) -> None:
        raise _ParamValidationError(
            f"{kind} attribute {attr!r} is not writable under the EGN "
            f"backend (supported: {list(supported)!r})"
        )


# Lightweight stand-ins. Kept module-local so the rest of the codebase
# doesn't grow accidental imports of them.


@dataclass(frozen=True)
class _UidStub:
    """Minimal element stand-in carrying just ``uid`` and ``type`` for
    code paths that do ``type(el).__name__`` on values pulled from
    ``backend.uid_map``."""

    uid: str
    type: str

