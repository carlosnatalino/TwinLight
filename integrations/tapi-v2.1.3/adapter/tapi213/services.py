"""v2.1.3 connectivity and path computation services ↔ the twin's v2.6.0 ones.

The twin provisions lightpaths: one way, one channel, one media channel, from
a source SIP to a sink SIP. A v2.1.3 connectivity-service is one lightpath
(``connectivity-direction`` UNIDIRECTIONAL, the default) or two
(BIDIRECTIONAL: the second runs the other way, with the same request). What
:func:`to_twin` makes of each configuration member:

==============================================  ================================
v2.1.3                                          the twin (v2.6.0)
==============================================  ================================
``uuid``, ``name``                              the lightpath's (the reverse
                                                one of a pair: a UUID derived
                                                from it)
``administrative-state``                        ``administrative-state``
``end-point`` (two)                             ``end-point``: INPUT is the
                                                SOURCE, OUTPUT the SINK; with
                                                no direction, the first listed
                                                is the source
``…/service-interface-point``                   ``service-interface-point``
``…/otsi[a]-…-spec/otsi-config``                ``…/otsia-…-spec/otsi-config``:
  ``central-frequency`` (MHz)                     ``central-frequency`` (Hz)
  ``modulation`` QPSK, 16QAM                      MT_DP-QPSK, MT_DP-QAM16
  ``transmit-power/total-power`` (dBm)            ``channel-output-power``
                                                  (0.01 dBm)
``…/media-channel|mca-…-spec/mc-config``        ``…/mcg-…-spec/mc-spectrum-
  ``spectrum`` (MHz)                            config-pac``: ``spectrum``
                                                (Hz), ``edge-frequency-
                                                constraint``
``requested-capacity`` in b/s                   the least dense format that
                                                carries it (``FORMAT_RATES``)
``requested-capacity`` in GHz or MHz            the least width of the media
                                                channel, whose band the twin
                                                chooses (TR-547 v1.1 §6.2.12,
                                                use case 2c, "capacity
                                                constraints"); with an
                                                ``mc-config/spectrum``, the
                                                width of that, exactly
``route-objective-function``                    MIN_WORK_ROUTE_LATENCY (what
                                                the twin's ranking does)
``is-exclusive``                                true (the twin's spectrum is
                                                always exclusive)
``include-/exclude-link``, ``-node``            ``topology-constraint``
==============================================  ================================

``service-layer`` PHOTONIC_MEDIA, ``service-type`` POINT_TO_POINT_CONNECTIVITY,
``layer-protocol-name`` PHOTONIC_MEDIA and the photonic
``layer-protocol-qualifier``s of a lightpath (``photonic.SERVICE_QUALIFIERS``)
describe what the twin provisions, and are accepted as such. Every other
configuration member is refused with 501, by name, as the twin refuses what it
does not implement: a service admitted without it would not honour what the
client asked for.

The twin keeps no v2.1.3 configuration, so the adapter stores the entry its
client sent on the lightpath, as one entry of its ``name`` list
(``STASH``), and reports that configuration back (RFC 6243's "explicit"
basic mode: what the client set). The values the twin chose (the channel, the
format, the power) are reported where v2.1.3 reports what is in effect: the
connection end points (``otsi-termination``, ``media-channel``). A stored
configuration is used only while the lightpath still runs what it asks for
(:func:`_matches`); a lightpath another client of the twin changed, or
created, reports the twin's own configuration instead.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING, Any

from tapi213 import photonic as ph
from tapi213.errors import RestconfError, unsupported
from tapi213.ids import derived_uuid

if TYPE_CHECKING:
    from tapi213.view import Builder

#: The ``value-name`` of the name entry holding the v2.1.3 configuration.
STASH = "tapi-v2.1.3-config"

OTSI_SPEC = f"{ph.PM}:otsi-connectivity-service-end-point-spec"
OTSIA_SPEC = f"{ph.PM}:otsia-connectivity-service-end-point-spec"
MC_SPEC = f"{ph.PM}:media-channel-connectivity-service-end-point-spec"
MCA_SPEC = f"{ph.PM}:mca-connectivity-service-end-point-spec"
TWIN_OTSIA_SPEC = f"{ph.PM}:otsia-connectivity-service-end-point-spec"
TWIN_MCG_SPEC = f"{ph.PM}:mcg-connectivity-service-end-point-spec"

#: The client bit rate each of the twin's formats carries, by its class
#: (32 GBd, dual polarisation: 100G QPSK, 200G 16QAM, 300G 64QAM).
FORMAT_RATES = {"DP-QPSK": 100 * 10**9, "DP-16QAM": 200 * 10**9, "DP-64QAM": 300 * 10**9}
_RATE_UNITS = {"TBPS": 10**12, "GBPS": 10**9, "MBPS": 10**6, "KBPS": 10**3}
_SPECTRAL_UNITS = {"GHz": 1000, "MHz": 1}  # in MHz
_LATENCY = "MIN_WORK_ROUTE_LATENCY"
_DIRECTIONS = ("UNIDIRECTIONAL", "BIDIRECTIONAL")

SERVICE_PATH = "/tapi-common:context/tapi-connectivity:connectivity-context/connectivity-service"
PCS_PATH = "/tapi-common:context/tapi-path-computation:path-computation-context/path-comp-service"


# -- the stored configuration ---------------------------------------------------


def encode_stash(role: str, service: str, config: dict[str, Any] | None) -> dict[str, str]:
    """The name entry recording a lightpath's part in a v2.1.3 service."""
    value: dict[str, Any] = {"role": role, "service": service}
    if config is not None:
        value["config"] = config
    return {"value-name": STASH, "value": json.dumps(value, separators=(",", ":"), sort_keys=True)}


def decode_stash(entity: dict[str, Any]) -> dict[str, Any] | None:
    for entry in entity.get("name") or []:
        if isinstance(entry, dict) and entry.get("value-name") == STASH:
            try:
                value = json.loads(str(entry.get("value")))
            except ValueError:
                return None
            if isinstance(value, dict) and value.get("role") in ("single", "forward", "reverse", "pcs"):
                return value
    return None


def visible_names(entity: dict[str, Any]) -> list[dict[str, str]]:
    out = []
    for entry in entity.get("name") or []:
        if isinstance(entry, dict) and entry.get("value-name") not in (None, STASH):
            item = {"value-name": str(entry["value-name"])}
            if entry.get("value") is not None:
                item["value"] = str(entry["value"])
            out.append(item)
    return out


# -- the channel a lightpath runs -------------------------------------------------


@dataclass
class Channel:
    """What a lightpath runs, from the twin's entry (its admitted values)."""

    central_frequency_hz: int | None = None
    modulation: str | None = None  # the twin's identity, MT_…
    power_centi_dbm: str | None = None
    spectrum_hz: tuple[int, int] | None = None
    edge_constraint: dict[str, Any] | None = None

    def cep_augments(self, *, terminal: bool, source: bool) -> dict[str, Any]:
        """The photonic augments of a connection end point of the lightpath:
        the media channel on every one, the OTSi termination at its ends."""
        out: dict[str, Any] = {}
        constraint = ph.frequency_constraint(self.edge_constraint)
        if self.spectrum_hz is not None:
            occupied: dict[str, Any] = {
                "upper-frequency": ph.hz_to_mhz(self.spectrum_hz[1]),
                "lower-frequency": ph.hz_to_mhz(self.spectrum_hz[0]),
            }
            if constraint:
                occupied["frequency-constraint"] = constraint
            out[f"{ph.PM}:media-channel-connection-end-point-spec"] = {
                "media-channel": {"occupied-spectrum": occupied},
            }
        if terminal:
            termination: dict[str, Any] = {}
            if self.central_frequency_hz is not None:
                centre: dict[str, Any] = {"central-frequency": ph.hz_to_mhz(self.central_frequency_hz)}
                if constraint:
                    centre["frequency-constraint"] = constraint
                termination["selected-central-frequency"] = centre
            if self.modulation is not None:
                termination["selected-modulation"] = ph.MODULATION_213.get(
                    self.modulation, ph.UNDEFINED_MODULATION,
                )
            if self.spectrum_hz is not None:
                termination["selected-spectrum"] = dict(
                    out[f"{ph.PM}:media-channel-connection-end-point-spec"]["media-channel"][
                        "occupied-spectrum"
                    ],
                )
            if source and self.power_centi_dbm is not None:
                termination["transmited-power"] = {
                    "total-power": ph.centi_dbm_to_dbm(self.power_centi_dbm),
                }
            if termination:
                out[f"{ph.PM}:otsi-connection-end-point-spec"] = {"otsi-termination": termination}
        return out


def _objects(value: Any) -> list[dict[str, Any]]:
    if isinstance(value, dict):
        return [value]
    return [v for v in value or [] if isinstance(v, dict)]


def channel_of(lightpath: dict[str, Any]) -> Channel:
    channel = Channel()
    for end_point in _objects(lightpath.get("end-point")):
        for lpc in _objects(end_point.get("layer-protocol-constraint")):
            for cfg in _objects((lpc.get(TWIN_OTSIA_SPEC) or {}).get("otsi-config")):
                if cfg.get("central-frequency") is not None and channel.central_frequency_hz is None:
                    channel.central_frequency_hz = int(cfg["central-frequency"])
                mt = (cfg.get("modulation") or {}).get("standard-modulation-technique")
                if isinstance(mt, str) and channel.modulation is None:
                    channel.modulation = ph.unqualified(mt)
                if cfg.get("channel-output-power") is not None and channel.power_centi_dbm is None:
                    channel.power_centi_dbm = str(cfg["channel-output-power"])
            for pac in _objects((lpc.get(TWIN_MCG_SPEC) or {}).get("mc-spectrum-config-pac")):
                spectrum = pac.get("spectrum") or {}
                if channel.spectrum_hz is None and "lower-frequency" in spectrum:
                    channel.spectrum_hz = (
                        int(spectrum["lower-frequency"]), int(spectrum["upper-frequency"]),
                    )
                    channel.edge_constraint = pac.get("edge-frequency-constraint")
    return channel


# -- grouping lightpaths into v2.1.3 services --------------------------------------


@dataclass
class Group:
    """One v2.1.3 connectivity-service: its configuration and lightpaths."""

    uuid: str
    names: list[dict[str, str]]
    config: dict[str, Any]
    lightpaths: list[dict[str, Any]] = field(default_factory=list)


def reverse_uuid(service_uuid: str) -> str:
    return derived_uuid("reverse", service_uuid)


def group(twin_services: list[dict[str, Any]], builder: Builder) -> list[Group]:
    """The v2.1.3 services the twin's lightpaths make up, in the twin's order."""
    by_uuid = {s["uuid"]: s for s in twin_services}
    claimed: set[str] = set()
    groups: dict[str, Group] = {}
    for svc in twin_services:
        stash = decode_stash(svc)
        if not stash or stash.get("service") != svc["uuid"] or stash["role"] not in ("single", "forward"):
            continue
        config = stash.get("config")
        if not isinstance(config, dict):
            continue
        lightpaths = [svc]
        if stash["role"] == "forward":
            reverse = by_uuid.get(reverse_uuid(svc["uuid"]))
            rstash = decode_stash(reverse) if reverse else None
            if reverse is None or not rstash or rstash.get("role") != "reverse" \
                    or rstash.get("service") != svc["uuid"]:
                continue
            lightpaths.append(reverse)
        try:
            expected = to_twin(config, svc["uuid"], visible_names(svc), builder)
        except RestconfError:
            continue
        if len(expected) != len(lightpaths) or not all(
            _matches(want, have) for want, have in zip(expected, lightpaths, strict=True)
        ):
            continue
        # The twin's entry does not hold the width it was admitted for, so
        # what it runs is compared with it.
        asked = requested_width_mhz(config, svc["uuid"])
        if asked is not None and not all(_as_wide_as(asked, channel_of(lp)) for lp in lightpaths):
            continue
        groups[svc["uuid"]] = Group(svc["uuid"], visible_names(svc), config, lightpaths)
        claimed.update(lp["uuid"] for lp in lightpaths)
    out = []
    for svc in twin_services:
        if svc["uuid"] in groups:
            out.append(groups[svc["uuid"]])
        elif svc["uuid"] not in claimed:
            out.append(Group(svc["uuid"], visible_names(svc), derive_config(svc, builder), [svc]))
    return out


def _matches(want: Any, have: Any) -> bool:
    """Whether the twin's entry ``have`` still holds every value of the
    request ``want`` the adapter made of a stored configuration: admission
    adds values (the channel it chose), it does not change requested ones."""
    if isinstance(want, dict):
        if not isinstance(have, dict):
            return False
        return all(_matches(v, have.get(k)) for k, v in want.items())
    if isinstance(want, list):
        if not isinstance(have, list):
            return False
        if all(isinstance(w, dict) for w in want):
            for w in want:
                key = next((k for k in ("local-id", "uuid", "value-name", "link-uuid", "node-uuid") if k in w), None)
                if key is None:
                    return len(want) == len(have) and all(_matches(a, b) for a, b in zip(want, have, strict=False))
                if not any(isinstance(h, dict) and h.get(key) == w[key] and _matches(w, h) for h in have):
                    return False
            return True
        return [_scalar(w) for w in want] == [_scalar(h) for h in have]
    return bool(_scalar(want) == _scalar(have))


def _as_wide_as(mhz: int, channel: Channel) -> bool:
    if channel.spectrum_hz is None:
        return True
    return channel.spectrum_hz[1] - channel.spectrum_hz[0] >= int(ph.mhz_to_hz(mhz))


def _scalar(value: Any) -> Any:
    if isinstance(value, bool) or value is None:
        return value
    try:
        return Decimal(str(value))
    except InvalidOperation:
        return str(value)


# -- the twin's view of a service, in v2.1.3 ---------------------------------------


def derive_config(svc: dict[str, Any], builder: Builder) -> dict[str, Any]:
    """The v2.1.3 configuration of a lightpath the adapter did not admit (or
    whose stored configuration no longer holds): the twin's, translated."""
    config: dict[str, Any] = {
        "service-layer": ph.PHOTONIC_MEDIA,
        "service-type": "POINT_TO_POINT_CONNECTIVITY",
        "connectivity-direction": "UNIDIRECTIONAL",
    }
    if svc.get("administrative-state") in ("LOCKED", "UNLOCKED"):
        config["administrative-state"] = svc["administrative-state"]
    routing = svc.get("routing-constraint") or {}
    if routing.get("route-objective-function") == _LATENCY:
        config["route-objective-function"] = _LATENCY
    if routing.get("is-exclusive") is True:
        config["is-exclusive"] = True
    for tc in _objects(svc.get("topology-constraint")):
        for member, key in (
            ("include-link", "link-uuid"), ("exclude-link", "link-uuid"),
            ("include-node", "node-uuid"), ("exclude-node", "node-uuid"),
        ):
            refs = [r[key] for r in _objects(tc.get(member)) if key in r]
            if refs:
                config.setdefault(member, []).extend(refs)
    channel = channel_of(svc)
    end_points = []
    for index, ep in enumerate(_objects(svc.get("end-point"))):
        out: dict[str, Any] = {"local-id": str(ep.get("local-id", index + 1))}
        names = visible_names(ep)
        if names:
            out["name"] = names
        if ep.get("layer-protocol-name") == ph.PHOTONIC_MEDIA:
            out["layer-protocol-name"] = ph.PHOTONIC_MEDIA
        sip = (ep.get("service-interface-point") or {}).get("service-interface-point-uuid")
        if isinstance(sip, str):
            out["service-interface-point"] = {"service-interface-point-uuid": sip}
        direction = {"SOURCE": "INPUT", "SINK": "OUTPUT"}.get(str(ep.get("direction")))
        if direction:
            out["direction"] = direction
        otsi: dict[str, Any] = {}
        if channel.central_frequency_hz is not None:
            otsi["central-frequency"] = {"central-frequency": ph.hz_to_mhz(channel.central_frequency_hz)}
        if channel.modulation is not None:
            otsi["modulation"] = ph.MODULATION_213.get(channel.modulation, ph.UNDEFINED_MODULATION)
        if channel.power_centi_dbm is not None:
            otsi["transmit-power"] = {"total-power": ph.centi_dbm_to_dbm(channel.power_centi_dbm)}
        if otsi:
            out[OTSI_SPEC] = {"otsi-config": otsi}
        if channel.spectrum_hz is not None:
            spectrum: dict[str, Any] = {
                "upper-frequency": ph.hz_to_mhz(channel.spectrum_hz[1]),
                "lower-frequency": ph.hz_to_mhz(channel.spectrum_hz[0]),
            }
            constraint = ph.frequency_constraint(channel.edge_constraint)
            if constraint:
                spectrum["frequency-constraint"] = constraint
            out[MC_SPEC] = {"mc-config": {"spectrum": spectrum}}
        end_points.append(out)
    if end_points:
        config["end-point"] = end_points
    return config


def view_entry(
    group_: Group, lightpaths: list[tuple[dict[str, Any], dict[str, Any] | None]], builder: Builder,
) -> dict[str, Any]:
    """The v2.1.3 connectivity-service entry of a group: its configuration
    and the state its lightpaths are in."""
    entry: dict[str, Any] = {"uuid": group_.uuid}
    if group_.names:
        entry["name"] = group_.names
    config = json.loads(json.dumps(group_.config))
    end_points = {ep["local-id"]: ep for ep in config.get("end-point", []) if "local-id" in ep}
    connections = []
    for lightpath, top in lightpaths:
        if top is None:
            continue
        connections.append({"connection-uuid": top["uuid"]})
        source, sink = _source_sink(lightpath)
        for local_id, cep in ((source, top["connection-end-point"][0]), (sink, top["connection-end-point"][1])):
            if local_id in end_points:
                end_points[local_id].setdefault("connection-end-point", []).append(cep)
    states = [lp for lp, _ in lightpaths]
    operational = (
        "ENABLED" if states and all(s.get("operational-state") == "ENABLED" for s in states) else "DISABLED"
    )
    lifecycle = _lifecycle([s.get("lifecycle-state") for s in states])
    for ep in end_points.values():
        ep["operational-state"] = operational
        if isinstance(lifecycle, str):
            ep["lifecycle-state"] = lifecycle
    entry.update(config)
    if connections:
        entry["connection"] = connections
    entry["operational-state"] = operational
    if isinstance(lifecycle, str):
        entry["lifecycle-state"] = lifecycle
    return entry


def _lifecycle(states: list[Any]) -> str | None:
    """The lifecycle of a service from its lightpaths': being removed if one
    is, planned until all are installed."""
    for state in ("PENDING_REMOVAL", "PLANNED", "POTENTIAL_BUSY", "POTENTIAL_AVAILABLE", "INSTALLED"):
        if state in states:
            return state
    return None


def _source_sink(lightpath: dict[str, Any]) -> tuple[str | None, str | None]:
    eps = _objects(lightpath.get("end-point"))
    source = next((ep.get("local-id") for ep in eps if ep.get("direction") == "SOURCE"), None)
    sink = next((ep.get("local-id") for ep in eps if ep.get("direction") == "SINK"), None)
    if source is None and eps:
        source = eps[0].get("local-id")
    if sink is None and len(eps) > 1:
        sink = eps[1].get("local-id")
    return (None if source is None else str(source)), (None if sink is None else str(sink))


# -- a v2.1.3 configuration, as the twin's lightpaths ----------------------------------


class _Members:
    """A configuration object being taken apart: what is not taken is
    refused (501) by :meth:`done`."""

    def __init__(self, obj: dict[str, Any], path: str) -> None:
        self.rest = dict(obj)
        self.path = path

    def take(self, member: str) -> Any:
        return self.rest.pop(member, None)

    def done(self, why: str = "") -> None:
        if self.rest:
            member = min(self.rest)
            raise unsupported(
                f"{member} is not implemented by the twin behind this adapter"
                + (f" ({why})" if why else "")
                + "; remove it from the request",
                f"{self.path}/{member}",
            )


def _invalid(path: str, message: str) -> RestconfError:
    return RestconfError(400, "invalid-value", message, path=path)


@dataclass
class _Request:
    """The channel a v2.1.3 service asks for, agreed across its end points."""

    central_frequency_mhz: int | None = None
    modulation: str | None = None  # the twin's identity
    power_dbm: str | None = None
    spectrum_mhz: tuple[int, int] | None = None
    edge_constraint: dict[str, str] | None = None

    def merge(self, other: _Request, path: str) -> None:
        for name in ("central_frequency_mhz", "modulation", "power_dbm", "spectrum_mhz", "edge_constraint"):
            mine, theirs = getattr(self, name), getattr(other, name)
            if theirs is None:
                continue
            if mine is not None and mine != theirs:
                raise _invalid(
                    path,
                    "the end points ask for different channels; a lightpath has one, so "
                    f"every end point that names one must name the same ({name.replace('_', '-')})",
                )
            setattr(self, name, theirs)

    @property
    def central_frequency_hz(self) -> str | None:
        """The centre frequency in the twin's Hz."""
        return None if self.central_frequency_mhz is None else ph.mhz_to_hz(self.central_frequency_mhz)


_GRID_STEP_MHZ = {
    "G_100GHZ": 100_000, "G_50GHZ": 50_000, "G_25GHZ": 25_000, "G_12_5GHZ": 12_500,
    "G_6_25GHZ": 6_250, "G_3_125GHZ": 3_125,
}
_ANCHOR_MHZ = 193_100_000  # ITU-T G.694.1's 193.1 THz


def _otsi_config(cfg: dict[str, Any], path: str) -> _Request:
    members = _Members(cfg, path)
    request = _Request()
    centre = members.take("central-frequency")
    if centre is not None:
        centre_members = _Members(centre, f"{path}/central-frequency")
        value = centre_members.take("central-frequency")
        constraint = centre_members.take("frequency-constraint") or {}
        centre_members.done()
        if value is not None:
            request.central_frequency_mhz = int(value)
            _check_on_grid(int(value), constraint, f"{path}/central-frequency")
        elif constraint:
            raise unsupported(
                "a frequency-constraint without a central-frequency would constrain the "
                "frequency the twin chooses, which it does not support",
                f"{path}/central-frequency/frequency-constraint",
            )
    modulation = members.take("modulation")
    if modulation is not None and modulation != ph.UNDEFINED_MODULATION:
        if modulation not in ph.MODULATION:
            raise unsupported(
                f"modulation {modulation} is not one of the twin's formats in T-API v2.1.3 "
                f"({', '.join(ph.MODULATION)}, or UNDEFINED to let the twin choose)",
                f"{path}/modulation",
            )
        request.modulation = ph.MODULATION[modulation]
    power = members.take("transmit-power")
    if power is not None:
        power_members = _Members(power, f"{path}/transmit-power")
        total = power_members.take("total-power")
        power_members.done()
        if total is not None:
            request.power_dbm = str(total)
    members.take("local-id")
    members.take("name")
    members.done("the twin sets an OTSi's centre frequency, format and launch power")
    return request


def _check_on_grid(mhz: int, constraint: dict[str, Any], path: str) -> None:
    grid = constraint.get("grid-type")
    granularity = constraint.get("adjustment-granularity")
    if grid == "CWDM":
        raise unsupported("the twin's channels are on a DWDM or flexible grid, not CWDM", path)
    step = _GRID_STEP_MHZ.get(str(granularity)) if granularity else None
    if step is not None and (mhz - _ANCHOR_MHZ) % step:
        raise _invalid(
            path,
            f"{mhz} MHz is not on the {granularity} grid of 193.1 THz ± n × "
            f"{step / 1000:g} GHz that its frequency-constraint names",
        )


def _mc_config(cfg: dict[str, Any], path: str) -> _Request:
    members = _Members(cfg, path)
    request = _Request()
    spectrum = members.take("spectrum")
    if spectrum is not None:
        spectrum_members = _Members(spectrum, f"{path}/spectrum")
        lower = spectrum_members.take("lower-frequency")
        upper = spectrum_members.take("upper-frequency")
        constraint = spectrum_members.take("frequency-constraint") or {}
        spectrum_members.done()
        if lower is None or upper is None:
            if lower is not None or upper is not None or constraint:
                raise _invalid(
                    f"{path}/spectrum",
                    "a media channel's spectrum needs both its lower-frequency and its upper-frequency",
                )
        else:
            if int(lower) >= int(upper):
                raise _invalid(
                    f"{path}/spectrum", f"lower-frequency {lower} must be below upper-frequency {upper}",
                )
            request.spectrum_mhz = (int(lower), int(upper))
            edge: dict[str, str] = {}
            if constraint.get("grid-type") in ph.GRID_TYPE:
                edge["grid-type"] = ph.GRID_TYPE[constraint["grid-type"]]
            if constraint.get("adjustment-granularity") in ph.GRANULARITY:
                edge["adjustment-granularity"] = ph.GRANULARITY[constraint["adjustment-granularity"]]
            if edge:
                request.edge_constraint = edge
    members.take("local-id")
    members.take("name")
    members.done("the twin sets a media channel's spectrum")
    return request


def _end_point_channel(ep: dict[str, Any], path: str) -> _Request:
    request = _Request()
    for spec, member, many in (
        (OTSI_SPEC, "otsi-config", False), (OTSIA_SPEC, "otsi-config", True),
        (MC_SPEC, "mc-config", False), (MCA_SPEC, "mc-config", True),
    ):
        body = ep.get(spec)
        if body is None:
            continue
        spec_path = f"{path}/{spec}"
        spec_members = _Members(body, spec_path)
        configs = spec_members.take(member)
        if many:
            count_member = "number-of-otsi" if spec == OTSIA_SPEC else "number-of-mc"
            count = spec_members.take(count_member)
            entries = configs or []
            if (count is not None and int(count) != 1) or len(entries) > 1:
                raise unsupported(
                    "a lightpath is one OTSi in one media channel: number-of-otsi, number-of-mc "
                    "and the otsi-config and mc-config lists describe one",
                    f"{spec_path}/{member}",
                )
        else:
            entries = [configs] if configs is not None else []
        spec_members.done()
        for cfg in entries:
            key = cfg.get("local-id")
            cfg_path = f"{spec_path}/{member}" + (f"[local-id='{key}']" if many and key else "")
            parsed = _otsi_config(cfg, cfg_path) if member == "otsi-config" else _mc_config(cfg, cfg_path)
            request.merge(parsed, cfg_path)
    return request


@dataclass
class _EndPoint:
    local_id: str
    sip: str
    names: list[dict[str, str]]
    direction: str | None


def _end_point(ep: dict[str, Any], path: str) -> tuple[_EndPoint, _Request]:
    members = _Members(ep, path)
    local_id = str(members.take("local-id"))
    names = members.take("name") or []
    sip = (members.take("service-interface-point") or {}).get("service-interface-point-uuid")
    if not isinstance(sip, str):
        raise RestconfError(
            400, "missing-element",
            "an end point names its service-interface-point (service-interface-point-uuid)",
            path=path, info={"bad-element": "service-interface-point"},
        )
    layer = members.take("layer-protocol-name")
    if layer is not None and layer != ph.PHOTONIC_MEDIA:
        raise unsupported(f"the twin provisions PHOTONIC_MEDIA, not {layer}", f"{path}/layer-protocol-name")
    qualifier = members.take("layer-protocol-qualifier")
    if qualifier is not None and qualifier not in ph.SERVICE_QUALIFIERS:
        raise unsupported(
            f"a lightpath is not a {qualifier}; one of: {', '.join(ph.SERVICE_QUALIFIERS)}",
            f"{path}/layer-protocol-qualifier",
        )
    direction = members.take("direction")
    if direction == "UNIDENTIFIED_OR_UNKNOWN":
        direction = None
    channel = _end_point_channel(ep, path)
    for spec in (OTSI_SPEC, OTSIA_SPEC, MC_SPEC, MCA_SPEC):
        members.take(spec)
    members.done()
    return _EndPoint(local_id, sip, list(names), direction), channel


def _requested_rate(capacity: dict[str, Any], path: str) -> tuple[int | None, int | None]:
    """``(bit rate b/s, width MHz)`` a requested-capacity asks for."""
    members = _Members(capacity, path)
    total = members.take("total-size")
    members.done("a lightpath's capacity is its total size")
    if total is None:
        return None, None
    value, unit = total.get("value"), total.get("unit")
    if value is None or unit is None:
        raise _invalid(f"{path}/total-size", "a total-size needs both its value and its unit")
    if unit in _RATE_UNITS:
        return int(value) * _RATE_UNITS[unit], None
    if unit in _SPECTRAL_UNITS:
        if int(value) == 0:
            raise _invalid(f"{path}/total-size/value", "a media channel has a width: 0 is none")
        return None, int(value) * _SPECTRAL_UNITS[unit]
    raise _invalid(
        f"{path}/total-size/unit",
        f"{unit} is a size; a lightpath's capacity is a rate (TBPS, GBPS, MBPS, KBPS) "
        "or a width (GHz, MHz)",
    )


def requested_width_mhz(config: dict[str, Any], uuid: str) -> int | None:
    """The width a service's requested-capacity asks of its media channel."""
    capacity = config.get("requested-capacity")
    return _requested_rate(capacity, f"{SERVICE_PATH}[uuid='{uuid}']/requested-capacity")[1] if capacity else None


def check_width(
    config: dict[str, Any], uuid: str, lightpaths: list[dict[str, Any]], widths: dict[str, int] | None,
) -> None:
    """Refuse a service whose requested-capacity is wider than the media
    channel the twin would give it (TR-547 v1.1 §6.2.12, use case 2c).

    ``lightpaths`` are :func:`to_twin`'s for ``config``. ``widths`` is the
    media channel of each of the twin's formats, in Hz, or None when the twin
    does not report it (``TwinClient.media_channel_widths``). Without a
    modulation in the request the twin chooses the format, so each one it may
    choose must be wide enough.
    """
    asked = requested_width_mhz(config, uuid)
    if asked is None:
        return
    path = f"{SERVICE_PATH}[uuid='{uuid}']/requested-capacity"
    modulation = channel_of(lightpaths[0]).modulation
    if widths is not None and modulation is not None:
        widths = {m: w for m, w in widths.items() if m == modulation}
    if not widths:
        raise unsupported(
            "a requested-capacity in GHz or MHz lets the twin choose the media channel, but this "
            "twin does not report how wide its media channels are; name the channel itself, in an "
            "end point's mc-config/spectrum",
            path,
        )
    if min(widths.values()) < int(ph.mhz_to_hz(asked)):
        by_format = {ph.MT_TO_FORMAT.get(m, m): f"{ph.hz_to_mhz(w)} MHz" for m, w in widths.items()}
        available = (
            by_format.popitem()[1] if len(set(by_format.values())) == 1
            else ", ".join(f"{w} with {fmt}" for fmt, w in by_format.items())
        )
        raise _invalid(
            path,
            f"requested-capacity is {asked} MHz wide, but a media channel of the twin is {available} wide",
        )


def _format_for_rate(rate: int, modulation: str | None, path: str) -> str:
    """The twin identity of the least dense format that carries ``rate``,
    or the requested one if it does."""
    if modulation is not None:
        fmt = ph.MT_TO_FORMAT[modulation]
        if FORMAT_RATES[fmt] < rate:
            raise _invalid(
                path,
                f"{fmt} carries {FORMAT_RATES[fmt] // 10**9} Gb/s, less than the "
                f"{rate / 1e9:g} Gb/s requested",
            )
        return modulation
    for fmt, carries in sorted(FORMAT_RATES.items(), key=lambda item: item[1]):
        if carries >= rate:
            return ph.FORMAT_TO_MT[fmt]
    densest = max(FORMAT_RATES.values())
    raise _invalid(
        path,
        f"no format of the twin carries {rate / 1e9:g} Gb/s on one lightpath "
        f"(the densest carries {densest // 10**9} Gb/s)",
    )


def _link_ref(builder: Builder, link: str) -> dict[str, str]:
    topology = builder.topology_of_link(link) or builder.default_topology or ""
    return {"topology-uuid": topology, "link-uuid": link}


def _node_ref(builder: Builder, node: str) -> dict[str, str]:
    topology = builder.topology_of_node(node) or builder.default_topology or ""
    return {"topology-uuid": topology, "node-uuid": node}


def _reverse_link(builder: Builder, link: str) -> str:
    """The link the other way over the same pair of node edge points."""
    for topo in builder.topologies:
        links = [lk for lk in topo.get("link") or [] if isinstance(lk, dict)]
        found = next((lk for lk in links if lk.get("uuid") == link), None)
        if found is None:
            continue
        ends = {e.get("node-edge-point-uuid") for e in found.get("node-edge-point") or []}
        for other in links:
            if other is not found and {
                e.get("node-edge-point-uuid") for e in other.get("node-edge-point") or []
            } == ends:
                return str(other["uuid"])
    return link


def _constraints(members: _Members, path: str) -> tuple[dict[str, Any], dict[str, list[str]]]:
    """``(routing-constraint, {include-link: [...], ...})`` of a service or
    path computation request's constraint members."""
    routing: dict[str, Any] = {}
    objective = members.take("route-objective-function")
    if objective is not None:
        if objective != _LATENCY:
            raise unsupported(
                f"route-objective-function {objective}: the twin ranks routes by length, which "
                f"is {_LATENCY} (latency is fibre length over a constant group velocity)",
                f"{path}/route-objective-function",
            )
        routing["route-objective-function"] = _LATENCY
    exclusive = members.take("is-exclusive")
    if exclusive is not None:
        if exclusive is not True:
            raise unsupported(
                "is-exclusive false: the twin allocates spectrum exclusively", f"{path}/is-exclusive",
            )
        routing["is-exclusive"] = True
    topology: dict[str, list[str]] = {}
    for member in ("include-link", "exclude-link", "include-node", "exclude-node"):
        values = members.take(member)
        if values:
            topology[member] = list(values)
    return routing, topology


def _topology_constraint(
    topology: dict[str, list[str]], builder: Builder, *, reverse: bool,
) -> list[dict[str, Any]]:
    if not topology:
        return []
    entry: dict[str, Any] = {"local-id": "1"}
    for member, values in topology.items():
        if member.endswith("-link"):
            links = [_reverse_link(builder, v) for v in values] if reverse else values
            if reverse and member.startswith("include"):
                links = list(reversed(links))
            entry[member] = [_link_ref(builder, v) for v in links]
        else:
            nodes = list(reversed(values)) if reverse and member.startswith("include") else values
            entry[member] = [_node_ref(builder, v) for v in nodes]
    return [entry]


def _twin_end_point(
    ep: _EndPoint, direction: str, channel: _Request | None,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "local-id": ep.local_id,
        "service-interface-point": {"service-interface-point-uuid": ep.sip},
        "layer-protocol-name": ph.PHOTONIC_MEDIA,
        "direction": direction,
    }
    if ep.names:
        out["name"] = ep.names
    if channel is None:
        return out
    lpc: dict[str, Any] = {"local-id": "otsi", "layer-protocol-name": ph.PHOTONIC_MEDIA}
    otsi: dict[str, Any] = {}
    if channel.central_frequency_hz is not None:
        otsi["central-frequency"] = channel.central_frequency_hz
    if channel.power_dbm is not None:
        otsi["channel-output-power"] = ph.dbm_to_centi_dbm(channel.power_dbm)
    if channel.modulation is not None:
        otsi["modulation"] = {"standard-modulation-technique": channel.modulation}
    if otsi:
        lpc[TWIN_OTSIA_SPEC] = {"otsi-config": [{"local-id": "1", **otsi}], "number-of-otsi": "1"}
    if channel.spectrum_mhz is not None:
        pac: dict[str, Any] = {
            "local-id": "1",
            "spectrum": {
                "lower-frequency": ph.mhz_to_hz(channel.spectrum_mhz[0]),
                "upper-frequency": ph.mhz_to_hz(channel.spectrum_mhz[1]),
            },
        }
        if channel.edge_constraint:
            pac["edge-frequency-constraint"] = dict(channel.edge_constraint)
        lpc[TWIN_MCG_SPEC] = {"number-of-mc": "1", "mc-spectrum-config-pac": [pac]}
    if len(lpc) > 2:
        out["layer-protocol-constraint"] = [lpc]
    return out


def to_twin(
    config: dict[str, Any], uuid: str, names: list[dict[str, str]], builder: Builder,
) -> list[dict[str, Any]]:
    """The twin's lightpath entries (v2.6.0) for a v2.1.3 connectivity-service
    configuration (canonical RFC 7951, without ``uuid`` and ``name``).

    A width without a spectrum is not in them: the twin has no such request,
    and :func:`check_width` compares it with the channel the twin gives.

    Raises:
        RestconfError: 501 for a member the twin does not implement, 400 for
            a value no lightpath can have.
    """
    path = f"{SERVICE_PATH}[uuid='{uuid}']"
    members = _Members(config, path)
    layer = members.take("service-layer")
    if layer is not None and layer != ph.PHOTONIC_MEDIA:
        raise unsupported(f"the twin provisions PHOTONIC_MEDIA services, not {layer}", f"{path}/service-layer")
    kind = members.take("service-type")
    if kind is not None and kind != "POINT_TO_POINT_CONNECTIVITY":
        raise unsupported(f"the twin provisions point-to-point lightpaths, not {kind}", f"{path}/service-type")
    direction = members.take("connectivity-direction") or "UNIDIRECTIONAL"
    if direction not in _DIRECTIONS:
        raise _invalid(f"{path}/connectivity-direction", "a lightpath service is UNIDIRECTIONAL or BIDIRECTIONAL")
    admin = members.take("administrative-state")
    capacity = members.take("requested-capacity")
    routing, topology = _constraints(members, path)
    raw_end_points = members.take("end-point") or []
    members.done()

    if len(raw_end_points) != 2:
        raise unsupported(
            f"a lightpath has two end points, not {len(raw_end_points)}", f"{path}/end-point",
        )
    parsed = []
    channel = _Request()
    for raw in raw_end_points:
        ep_path = f"{path}/end-point[local-id='{raw.get('local-id')}']"
        ep, ep_channel = _end_point(raw, ep_path)
        channel.merge(ep_channel, ep_path)
        parsed.append(ep)
    source, sink = _order(parsed, direction, path)

    rate, width = _requested_rate(capacity, f"{path}/requested-capacity") if capacity else (None, None)
    if rate is not None:
        channel.modulation = _format_for_rate(rate, channel.modulation, f"{path}/requested-capacity")
    if width is not None and channel.spectrum_mhz is not None:
        asked = channel.spectrum_mhz[1] - channel.spectrum_mhz[0]
        if asked != width:
            raise _invalid(
                f"{path}/requested-capacity",
                f"requested-capacity is {width} MHz wide but the media channel requested in "
                f"mc-config/spectrum is {asked} MHz",
            )

    def lightpath(uuid_: str, src: _EndPoint, dst: _EndPoint, role: str, *, reverse: bool) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "uuid": uuid_,
            "name": [*(names if not reverse else []),
                     encode_stash(role, uuid, None if reverse else config)],
            "layer-protocol-name": ph.PHOTONIC_MEDIA,
            "direction": "UNIDIRECTIONAL",
            "end-point": [
                _twin_end_point(src, "SOURCE", channel),
                _twin_end_point(dst, "SINK", None),
            ],
        }
        if admin is not None:
            entry["administrative-state"] = admin
        if routing:
            entry["routing-constraint"] = dict(routing)
        tc = _topology_constraint(topology, builder, reverse=reverse)
        if tc:
            entry["topology-constraint"] = tc
        return entry

    if direction == "UNIDIRECTIONAL":
        return [lightpath(uuid, source, sink, "single", reverse=False)]
    return [
        lightpath(uuid, source, sink, "forward", reverse=False),
        lightpath(reverse_uuid(uuid), sink, source, "reverse", reverse=True),
    ]


def _order(end_points: list[_EndPoint], direction: str, path: str) -> tuple[_EndPoint, _EndPoint]:
    a, b = end_points
    if direction == "BIDIRECTIONAL":
        for ep in end_points:
            if ep.direction not in (None, "BIDIRECTIONAL"):
                raise _invalid(
                    f"{path}/end-point[local-id='{ep.local_id}']/direction",
                    f"an end point of a BIDIRECTIONAL service is BIDIRECTIONAL, not {ep.direction}",
                )
        return a, b
    for ep in end_points:
        if ep.direction == "BIDIRECTIONAL":
            raise _invalid(
                f"{path}/end-point[local-id='{ep.local_id}']/direction",
                "an end point of a UNIDIRECTIONAL service is its INPUT or its OUTPUT",
            )
    if a.direction == b.direction and a.direction is not None:
        raise _invalid(
            f"{path}/end-point", f"both end points are {a.direction}; one is INPUT, the other OUTPUT",
        )
    if a.direction == "OUTPUT" or b.direction == "INPUT":
        return b, a
    return a, b


# -- path computation services ---------------------------------------------------------


def pcs_to_twin(
    config: dict[str, Any], uuid: str, names: list[dict[str, str]], builder: Builder,
) -> dict[str, Any]:
    """The twin's path-comp-service (v2.6.0) for a v2.1.3 one."""
    path = f"{PCS_PATH}[uuid='{uuid}']"
    members = _Members(config, path)
    raw_end_points = members.take("end-point") or []
    routing_raw = members.take("routing-constraint") or {}
    topology_raw = members.take("topology-constraint") or {}
    objective = members.take("objective-function")
    optimization = members.take("optimization-constraint")
    members.done()
    routing_members = _Members(routing_raw, f"{path}/routing-constraint")
    routing, _ = _constraints(routing_members, f"{path}/routing-constraint")
    routing_members.done()
    topology_members = _Members(topology_raw, f"{path}/topology-constraint")
    _, topology = _constraints(topology_members, f"{path}/topology-constraint")
    topology_members.done()
    if len(raw_end_points) != 2:
        raise unsupported(f"a path has two end points, not {len(raw_end_points)}", f"{path}/end-point")
    parsed = []
    for raw in raw_end_points:
        ep_path = f"{path}/end-point[local-id='{raw.get('local-id')}']"
        ep, channel = _end_point(raw, ep_path)
        if channel != _Request():  # pragma: no cover - v2.1.3 has no photonic pcs augment
            raise unsupported("a path computation takes no channel", ep_path)
        parsed.append(ep)
    source, sink = _order(parsed, "UNIDIRECTIONAL", path)
    entry: dict[str, Any] = {
        "uuid": uuid,
        "name": [*names, encode_stash("pcs", uuid, config)],
        "layer-protocol-name": ph.PHOTONIC_MEDIA,
        "direction": "UNIDIRECTIONAL",
        "end-point": [
            {k: v for k, v in _twin_end_point(ep, "", None).items() if k != "direction"}
            for ep in (source, sink)
        ],
    }
    if routing:
        entry["routing-constraint"] = routing
    tc = _topology_constraint(topology, builder, reverse=False)
    if tc:
        entry["topology-constraint"] = tc
    for member, value in (("objective-function", objective), ("optimization-constraint", optimization)):
        if value is None:
            continue
        sub = _Members(value, f"{path}/{member}")
        kept = {k: sub.take(k) for k in ("local-id", "name") if k in value}
        sub.done(f"the twin's path computation has no {member} of its own")
        if kept:
            entry[member] = kept
    return entry


def view_path_comp_service(pcs: dict[str, Any], builder: Builder) -> dict[str, Any]:
    """The v2.1.3 path-comp-service entry of the twin's."""
    out: dict[str, Any] = {"uuid": pcs["uuid"]}
    names = visible_names(pcs)
    if names:
        out["name"] = names
    stash = decode_stash(pcs)
    config = stash.get("config") if stash and stash.get("role") == "pcs" and stash.get("service") == pcs["uuid"] else None
    if isinstance(config, dict):
        try:
            expected = pcs_to_twin(config, pcs["uuid"], names, builder)
        except RestconfError:
            expected = None
        if expected is not None and _matches(expected, pcs):
            out.update(json.loads(json.dumps(config)))
        else:
            config = None
    if not isinstance(config, dict):
        end_points = []
        for index, ep in enumerate(_objects(pcs.get("end-point"))):
            item: dict[str, Any] = {"local-id": str(ep.get("local-id", index + 1))}
            ep_names = visible_names(ep)
            if ep_names:
                item["name"] = ep_names
            sip = (ep.get("service-interface-point") or {}).get("service-interface-point-uuid")
            if isinstance(sip, str):
                item["service-interface-point"] = {"service-interface-point-uuid": sip}
            if ep.get("layer-protocol-name") == ph.PHOTONIC_MEDIA:
                item["layer-protocol-name"] = ph.PHOTONIC_MEDIA
            item["direction"] = "INPUT" if index == 0 else "OUTPUT"
            end_points.append(item)
        if end_points:
            out["end-point"] = end_points
        routing = pcs.get("routing-constraint") or {}
        rc: dict[str, Any] = {}
        if routing.get("route-objective-function") == _LATENCY:
            rc["route-objective-function"] = _LATENCY
        if routing.get("is-exclusive") is True:
            rc["is-exclusive"] = True
        if rc:
            out["routing-constraint"] = rc
        tc: dict[str, list[str]] = {}
        for entry in _objects(pcs.get("topology-constraint")):
            for member, key in (
                ("include-link", "link-uuid"), ("exclude-link", "link-uuid"),
                ("include-node", "node-uuid"), ("exclude-node", "node-uuid"),
            ):
                refs = [r[key] for r in _objects(entry.get(member)) if key in r]
                if refs:
                    tc.setdefault(member, []).extend(refs)
        if tc:
            out["topology-constraint"] = tc
        for member in ("objective-function", "optimization-constraint"):
            value = pcs.get(member)
            if isinstance(value, dict):
                kept = {}
                if isinstance(value.get("local-id"), str):
                    kept["local-id"] = value["local-id"]
                member_names = visible_names(value)
                if member_names:
                    kept["name"] = member_names
                if kept:
                    out[member] = kept
    paths = [
        {"path-uuid": p["path-uuid"]} for p in _objects(pcs.get("path")) if isinstance(p.get("path-uuid"), str)
    ]
    if paths:
        out["path"] = paths
    return out
