"""Physical-layer backend Protocol.

The twin can compute QoT baselines via more than one propagation engine
— today GNPy is the only implementation; M4 adds an EGN backend from
``optical-networking-gym``. Both engines plug in through this Protocol
so ``TapiContext`` stays backend-agnostic and the transient layer
(`physics/transients/*`) is reused unchanged.

Backends own:
* their propagation engine + the network/uid-map state it needs,
* per-element parameter read/write (so the /config plane can mutate
  whichever engine is selected),
* a per-backend re-design hook (GNPy: ``designed_network``; EGN: no-op),
* per-backend graph mutation for fiber-link failure (the routing
  graph in ``TopologyGraph`` is mutated by ``TapiContext`` itself —
  the backend only needs to invalidate its own caches / state).

This module deliberately stays small. The Protocol is structural —
implementations don't have to inherit from it.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    import networkx as nx

    from twinlight.loader.gnpy_topology import GnpyTopology
    from twinlight.physics.channel_plan import SpectralDefaults
    from twinlight.physics.gnpy_adapter import OpmBaseline


class PropagationError(RuntimeError):
    """The engine could not propagate a path (an element it rejects, a
    numerical failure). Admission names it and skips the candidate; OPM
    falls back to mock data."""


@dataclass(frozen=True)
class LitChannel:
    """An admitted lightpath's channel, as another channel's neighbour.

    What a backend that models the actual line load needs to place it: the
    route (to find the fibers it shares with the channel under test), where
    it sits, how wide its signal is, its launch power, and how far its
    modulation format is from Gaussian (the excess kurtosis Φ of
    ``physics/modulation.py``, which scales the EGN backend's
    modulation-format correction of the NLI it causes).
    """

    path_uids: tuple[str, ...]
    centre_frequency_hz: float
    baud_rate_hz: float
    launch_power_dbm: float
    excess_kurtosis: float


class PhysicalBackend(Protocol):
    """Common surface for GNPy / EGN / future QoT backends."""

    # Short stable identifier used in CLI/YAML/snapshot. "gnpy" or "egn".
    name: str
    # True if the backend's underlying engine loaded successfully. When
    # False, OPM falls back to the sinusoidal mock — same behaviour as
    # today when GNPy fails to import.
    available: bool
    # uid → element-like object for every node in the topology. GNPy's
    # values are the real ``gnpy.core.elements`` objects; EGN's are
    # lightweight stand-ins (a dict or a typed namespace) carrying at
    # least the ``.uid`` and class-name semantics that the rest of the
    # twin reads. Used by topology serialization, ``services_for_element``,
    # and the /config plane's "what type is this UID?" checks.
    uid_map: dict[str, Any]
    # GNPy uses a NetworkX DiGraph of element objects for path
    # computation; the EGN backend leaves this ``None`` (path computation
    # falls back to the TopologyGraph-based NetworkX k-shortest).
    network: nx.DiGraph | None
    # The elements a backend without a ``network`` propagates over, and their
    # connections, as GNPy JSON: the EGN backend's is GNPy's designed network
    # (boosters, preamplifiers, split fibers), the same elements as the GNPy
    # backend's ``network``. The context indexes links and lists the physical
    # inventory from whichever of the two the backend has. ``None`` when
    # ``network`` describes the elements.
    element_topology: GnpyTopology | None
    # The equipment library's SI.default: reference comb, symbol rate, design
    # launch power (physics/channel_plan.py).
    spectral_defaults: SpectralDefaults
    # True when a baseline depends on the other lightpaths (``line_load``):
    # the context then passes the admitted channels and re-evaluates the
    # lightpaths sharing fibers with one that is added or removed. False
    # when the backend assumes a fully loaded line, so baselines do not
    # depend on what else is lit.
    uses_line_load: bool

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
        """Return a static QoT baseline for the path, or ``None`` if
        the engine is unavailable or has no model of the route; raise
        :class:`PropagationError` when propagation failed. Either puts the OPM
        endpoint into mock-data fallback, and makes admission skip the
        candidate.

        The metrics are the service channel's: at ``centre_frequency_hz`` in a
        media channel ``media_channel_width_hz`` wide, launched at
        ``launch_power_dbm``. The rest of the line is either the other
        admitted lightpaths, ``line_load`` (backends with
        ``uses_line_load``), or the SI comb fully loaded
        (``physics/channel_plan.py:line_comb``), in which case ``line_load``
        is ignored.
        """

    def amplifier_bands(self, path_uids: list[str]) -> list[tuple[float, float]] | None:
        """Frequency ranges [Hz] every amplifier on the path passes, or None
        when the backend has no amplifier model (then nothing is excluded).
        Spectrum outside them is dropped by an EDFA, so it is not assignable.
        """

    def route_fibers(self, path_uids: list[str]) -> list[str]:
        """The fibers the backend models on the route, under the UIDs its
        baselines report (``OpmBaseline.fiber_uids``), failed or not.

        Needs no propagation, so the context can tell which lightpaths share
        a fiber even for one whose baseline is a failure sentinel.
        """

    def read_attribute(self, uid: str, attr: str) -> Any:
        """Read a /config-mutable attribute as a JSON-friendly user value."""

    def write_attribute(self, uid: str, attr: str, value: Any) -> None:
        """Write a /config-mutable attribute. Raises ``ParamValidationError``
        if the attribute is not supported on this element/backend.
        """

    def read_all_attributes(self, uid: str) -> dict[str, Any]:
        """Return every allow-listed attribute for the element."""

    def capture_attribute(self, uid: str, attr: str) -> Any:
        """Return an opaque token of the attribute's stored state.

        Unlike ``read_attribute`` the token round-trips an *unset* value, so
        ``restore_attribute`` can put back exactly what the engine loaded.
        Used to revert to startup values and to undo a QoT what-if.
        """

    def restore_attribute(self, uid: str, attr: str, token: Any) -> None:
        """Restore state captured by ``capture_attribute`` (no validation)."""

    def supported_attributes(
        self,
    ) -> dict[str, dict[str, dict[str, Any]]]:
        """Self-describing schema: per element class name → attr → spec."""

    def redesign(self) -> None:
        """Re-equalise the network's design state (GNPy: ``designed_network``).
        Backends without a redesign step raise ``NotImplementedError`` and
        the /config router converts that to a 501.
        """

    def is_fiber(self, uid: str) -> bool:
        """True if ``uid`` is a fiber span. Used by ``TapiContext.set_link_failed``
        to validate the input without backend-specific isinstance checks."""

    def notify_fiber_failed(self, uid: str, failed: bool) -> None:
        """Called after ``TapiContext`` mutates the routing graphs, so a
        backend can update any failure state it keeps internally.
        GNPy backend has none — graph-edge removal is sufficient. The
        EGN backend tracks a set used by ``compute_baseline`` to
        short-circuit to ``status="link-failed"``."""


def element_kind_name(el: Any) -> str:
    """Return ``"Fiber"`` / ``"Edfa"`` / ``"Roadm"`` / ``"Transceiver"`` for
    either a real GNPy element object (via ``type(el).__name__``) or an
    EGN ``_UidStub`` (which carries the kind in its ``.type`` attribute).

    Several call sites in ``TapiContext`` and the API layer key off the
    element's kind name. The GNPy backend's uid_map holds real GNPy
    element instances; the EGN backend's uid_map holds lightweight
    stand-ins (no real Fiber/Edfa class hierarchy). This helper hides
    that difference.
    """
    if el is None:
        return ""
    cls_name = type(el).__name__
    if cls_name == "_UidStub":
        return getattr(el, "type", "")
    return cls_name


def build_backend(config: TwinConfig) -> PhysicalBackend:
    """Construct the configured backend. Imported lazily to keep optional
    deps (the EGN library) off the import path when they're not used.

    Raises ``ValueError`` if the configured backend name is unknown, or
    ``ImportError`` if the EGN extra was selected without installing it.
    """
    name = config.physics.backend
    if name == "gnpy":
        from twinlight.physics.gnpy_backend import GnpyBackend

        return GnpyBackend(config)
    if name == "egn":
        try:
            # EgnBackend lands in M4 of the egn_backend branch; until then
            # this import always fails. The error path below surfaces a
            # clear message to the user.
            from twinlight.physics.egn_backend import EgnBackend
        except ImportError as exc:
            raise ImportError(
                "Physics backend 'egn' selected but the EGN library is "
                "not installed. Install with: pip install -e \".[egn]\""
            ) from exc
        return EgnBackend(config)
    raise ValueError(f"Unknown physics backend: {name!r}")


if TYPE_CHECKING:
    from twinlight.config import TwinConfig
