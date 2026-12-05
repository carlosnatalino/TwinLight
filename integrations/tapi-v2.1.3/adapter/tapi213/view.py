"""The T-API v2.1.3 context, built from one read of the twin.

Every body the adapter serves is cut from the tree :func:`build` returns,
which is RFC 7951 JSON of ``tapi-common:context`` as v2.1.3 defines it.
What comes from where:

``service-interface-point``
    the twin's SIPs. v2.6.0's ``photonic-media-service-interface-point-spec/
    spectrum-capability-pac`` is v2.1.3's ``media-channel-service-interface-
    point-spec/mc-pool`` (in MHz); the formats the twin can name in v2.1.3 are
    ``otsi-service-interface-point-spec/otsi-capability/supportable-modulation``.
``topology-context``
    the twin's topology, node for node and link for link. Each node edge
    point lists the connection end points the lightpaths through it hold
    (``cep-list``).
``connectivity-context``
    the twin's lightpaths. A v2.1.3 service the adapter admitted reports the
    configuration its client sent (``services.decode_stash``); one admitted
    by another client of the twin reports the twin's. A bidirectional
    service is two lightpaths, one each way, reported as one service with
    two connections. Each lightpath with a route is a connection: its end
    points, its route through every node edge point it crosses, and one
    lower connection per ROADM it crosses, from the route the twin admitted
    it on (``/internal/services/{uuid}``, the one read beyond T-API).
``path-computation-context``
    the twin's path computation services and their paths.
``notification-context``
    the adapter's own subscriptions and the notifications it raised.

Identifiers the twin does not have (CEPs, connections, the topology
service) are name-based UUIDs (RFC 9562 §5.5) of the twin's, so the same
lightpath has the same connection whenever it is read.
"""

from __future__ import annotations

from typing import Any

from tapi213 import photonic as ph
from tapi213 import services
from tapi213.ids import derived_uuid
from tapi213.twin import Snapshot

NOTIFICATION_CONTEXT = "tapi-notification:notification-context"

#: v2.6.0 port-direction → v2.1.3. v2.6.0 renamed INPUT and OUTPUT to
#: SOURCE and SINK; a v2.1.3 service's INPUT end point is where its signal
#: enters, the twin's SOURCE.
PORT_DIRECTION = {
    "BIDIRECTIONAL": "BIDIRECTIONAL",
    "SOURCE": "INPUT",
    "SINK": "OUTPUT",
    "INPUT": "INPUT",
    "OUTPUT": "OUTPUT",
    "UNDEFINED_OR_UNKNOWN": "UNIDENTIFIED_OR_UNKNOWN",
    "UNIDENTIFIED_OR_UNKNOWN": "UNIDENTIFIED_OR_UNKNOWN",
}
_STATES = ("administrative-state", "operational-state", "lifecycle-state")
_FORWARDING = ("BIDIRECTIONAL", "UNIDIRECTIONAL", "UNDEFINED_OR_UNKNOWN")


def _names(entries: Any) -> list[dict[str, str]]:
    out = []
    for entry in entries or []:
        if isinstance(entry, dict) and "value-name" in entry:
            item = {"value-name": str(entry["value-name"])}
            if entry.get("value") is not None:
                item["value"] = str(entry["value"])
            out.append(item)
    return out


def _states(source: dict[str, Any], *which: str) -> dict[str, str]:
    return {k: source[k] for k in which or _STATES if isinstance(source.get(k), str)}


def _first_name(entity: dict[str, Any], value_name: str) -> str | None:
    for entry in entity.get("name") or []:
        if isinstance(entry, dict) and entry.get("value-name") == value_name:
            return str(entry.get("value"))
    return None


def spectrum_band(entry: dict[str, Any]) -> dict[str, Any] | None:
    """A v2.6.0 spectrum band (Hz) as v2.1.3 ``spectrum-band`` (MHz)."""
    try:
        band: dict[str, Any] = {
            "upper-frequency": ph.hz_to_mhz(entry["upper-frequency"]),
            "lower-frequency": ph.hz_to_mhz(entry["lower-frequency"]),
        }
    except (KeyError, TypeError, ValueError):
        return None
    constraint = ph.frequency_constraint(entry.get("frequency-constraint"))
    if constraint:
        band["frequency-constraint"] = constraint
    return band


class Builder:
    """Builds the v2.1.3 context from a :class:`Snapshot`."""

    def __init__(self, snapshot: Snapshot, notification_context: dict[str, Any] | None) -> None:
        self.snapshot = snapshot
        self.ctx = snapshot.context
        self.notification_context = notification_context
        topologies = (self.ctx.get("tapi-topology:topology-context") or {}).get("topology") or []
        self.topologies = [t for t in topologies if isinstance(t, dict)]
        # node name (the GNPy uid) → (topology uuid, node uuid)
        self.node_by_name: dict[str, tuple[str, str]] = {}
        # (node uuid, neighbour node uuid) → the node's NEP uuid on their link
        self.nep_toward: dict[tuple[str, str], str] = {}
        self.nep_names: dict[str, str] = {}
        for topo in self.topologies:
            for node in topo.get("node") or []:
                name = _first_name(node, "node-name")
                if name is not None:
                    self.node_by_name[name] = (topo["uuid"], node["uuid"])
            for link in topo.get("link") or []:
                ends = [e for e in link.get("node-edge-point") or [] if isinstance(e, dict)]
                if len(ends) != 2:
                    continue
                a, b = ends
                self.nep_toward.setdefault((a["node-uuid"], b["node-uuid"]), a["node-edge-point-uuid"])
                self.nep_toward.setdefault((b["node-uuid"], a["node-uuid"]), b["node-edge-point-uuid"])
        # Filled by the connectivity pass, read by the topology pass.
        self.ceps_by_nep: dict[str, list[dict[str, Any]]] = {}

    # -- the context -------------------------------------------------------------

    def build(self) -> dict[str, Any]:
        connectivity = self.connectivity_context()
        context: dict[str, Any] = {}
        if isinstance(self.ctx.get("uuid"), str):
            context["uuid"] = self.ctx["uuid"]
        names = _names(self.ctx.get("name"))
        if names:
            context["name"] = names
        sips = [self.sip(s) for s in self.ctx.get("service-interface-point") or [] if isinstance(s, dict)]
        if sips:
            context["service-interface-point"] = sips
        context["tapi-topology:topology-context"] = self.topology_context()
        context["tapi-connectivity:connectivity-context"] = connectivity
        context["tapi-path-computation:path-computation-context"] = self.path_computation_context()
        context[NOTIFICATION_CONTEXT] = self.notification_context or {}
        return {"tapi-common:context": _prune(context)}

    # -- service interface points ----------------------------------------------

    def sip(self, sip: dict[str, Any]) -> dict[str, Any]:
        out: dict[str, Any] = {"uuid": sip["uuid"]}
        names = _names(sip.get("name"))
        if names:
            out["name"] = names
        if isinstance(sip.get("layer-protocol-name"), str):
            out["layer-protocol-name"] = sip["layer-protocol-name"]
            if sip["layer-protocol-name"] == ph.PHOTONIC_MEDIA:
                out["supported-layer-protocol-qualifier"] = list(ph.SERVICE_QUALIFIERS)
        direction = PORT_DIRECTION.get(str(sip.get("direction")))
        if direction:
            out["direction"] = direction
        out.update(_states(sip))
        pac = (sip.get("tapi-photonic-media:photonic-media-service-interface-point-spec") or {}).get(
            "spectrum-capability-pac",
        )
        if isinstance(pac, dict):
            pool: dict[str, Any] = {}
            for member in ("supportable-spectrum", "available-spectrum", "occupied-spectrum"):
                # v2.1.3 keys these lists by their edges: a band the twin lists
                # twice (both directions of a bidirectional service hold it at
                # the SIP) is one entry.
                bands: dict[tuple[str, str], dict[str, Any]] = {}
                for entry in pac.get(member) or []:
                    band = spectrum_band(entry)
                    if band:
                        bands.setdefault((band["upper-frequency"], band["lower-frequency"]), band)
                if bands:
                    pool[member] = list(bands.values())
            out["tapi-photonic-media:media-channel-service-interface-point-spec"] = {"mc-pool": pool}
            out["tapi-photonic-media:otsi-service-interface-point-spec"] = {
                "otsi-capability": {"supportable-modulation": list(ph.MODULATION)},
            }
        return out

    # -- topology ------------------------------------------------------------------

    def topology_context(self) -> dict[str, Any]:
        topologies = [self.topology(t) for t in self.topologies]
        out: dict[str, Any] = {}
        if topologies:
            out["topology"] = topologies
            out["nw-topology-service"] = {
                "uuid": derived_uuid("nw-topology-service", self.ctx.get("uuid", "")),
                "name": [{"value-name": "service-name", "value": "network topology service"}],
                "topology": [{"topology-uuid": t["uuid"]} for t in topologies],
            }
        return out

    def topology(self, topo: dict[str, Any]) -> dict[str, Any]:
        out: dict[str, Any] = {"uuid": topo["uuid"]}
        names = _names(topo.get("name"))
        if names:
            out["name"] = names
        layers = _layers(topo.get("layer-protocol-name"))
        if layers:
            out["layer-protocol-name"] = layers
        nodes = [self.node(topo["uuid"], n) for n in topo.get("node") or [] if isinstance(n, dict)]
        if nodes:
            out["node"] = nodes
        links = [self.link(link) for link in topo.get("link") or [] if isinstance(link, dict)]
        if links:
            out["link"] = links
        return out

    def node(self, topology_uuid: str, node: dict[str, Any]) -> dict[str, Any]:
        out: dict[str, Any] = {"uuid": node["uuid"]}
        names = _names(node.get("name"))
        if names:
            out["name"] = names
        layers = _layers(node.get("layer-protocol-name"))
        if layers:
            out["layer-protocol-name"] = layers
        out.update(_states(node))
        neps = [self.nep(n) for n in node.get("owned-node-edge-point") or [] if isinstance(n, dict)]
        if neps:
            out["owned-node-edge-point"] = neps
        return out

    def nep(self, nep: dict[str, Any]) -> dict[str, Any]:
        out: dict[str, Any] = {"uuid": nep["uuid"]}
        names = _names(nep.get("name"))
        if names:
            out["name"] = names
        if isinstance(nep.get("layer-protocol-name"), str):
            out["layer-protocol-name"] = nep["layer-protocol-name"]
            if nep["layer-protocol-name"] == ph.PHOTONIC_MEDIA:
                out["supported-cep-layer-protocol-qualifier"] = [ph.QUALIFIER_OTSI, ph.QUALIFIER_MC]
        sips = [
            {"service-interface-point-uuid": m["service-interface-point-uuid"]}
            for m in nep.get("mapped-service-interface-point") or []
            if isinstance(m, dict) and "service-interface-point-uuid" in m
        ]
        if sips:
            out["mapped-service-interface-point"] = sips
        direction = PORT_DIRECTION.get(str(nep.get("direction") or nep.get("link-port-direction")))
        if direction:
            out["link-port-direction"] = direction
        out.update(_states(nep))
        ceps = self.ceps_by_nep.get(nep["uuid"])
        if ceps:
            out["tapi-connectivity:cep-list"] = {"connection-end-point": ceps}
        return out

    def link(self, link: dict[str, Any]) -> dict[str, Any]:
        out: dict[str, Any] = {"uuid": link["uuid"]}
        names = _names(link.get("name"))
        if names:
            out["name"] = names
        layers = _layers(link.get("layer-protocol-name"))
        if layers:
            out["layer-protocol-name"] = layers
        neps = [
            {k: e[k] for k in ("topology-uuid", "node-uuid", "node-edge-point-uuid")}
            for e in link.get("node-edge-point") or []
            if isinstance(e, dict) and all(k in e for k in ("topology-uuid", "node-uuid", "node-edge-point-uuid"))
        ]
        if neps:
            out["node-edge-point"] = neps
        if link.get("direction") in _FORWARDING:
            out["direction"] = link["direction"]
        out.update(_states(link))
        latency = []
        for entry in link.get("latency-characteristic") or []:
            if not isinstance(entry, dict) or "traffic-property-name" not in entry:
                continue
            item = {"traffic-property-name": str(entry["traffic-property-name"])}
            for src, dst in (
                ("fixed-latency-characteristic", "fixed-latency-characteristic"),
                ("queuing-latency-characteristic", "queing-latency-characteristic"),
                ("jitter-characteristic", "jitter-characteristic"),
                ("wander-characteristic", "wander-characteristic"),
            ):
                if entry.get(src) is not None:
                    item[dst] = str(entry[src])
            latency.append(item)
        if latency:
            out["latency-characteristic"] = latency
        costs = _costs(link.get("cost-characteristic"))
        if costs:
            out["cost-characteristic"] = costs
        return out

    # -- connectivity --------------------------------------------------------------

    def connectivity_context(self) -> dict[str, Any]:
        twin_services = [
            s for s in (self.ctx.get("tapi-connectivity:connectivity-context") or {}).get(
                "connectivity-service", [],
            )
            if isinstance(s, dict) and "uuid" in s
        ]
        groups = services.group(twin_services, self)
        out_services = []
        connections: list[dict[str, Any]] = []
        for group in groups:
            lightpaths = []
            for lightpath in group.lightpaths:
                built = self.lightpath_connections(lightpath)
                connections.extend(built)
                lightpaths.append((lightpath, built[0] if built else None))
            out_services.append(services.view_entry(group, lightpaths, self))
        out: dict[str, Any] = {}
        if out_services:
            out["connectivity-service"] = out_services
        if connections:
            out["connection"] = connections
        return out

    def node_uuid(self, hop_name: str) -> tuple[str, str] | None:
        return self.node_by_name.get(hop_name)

    def lightpath_connections(self, lightpath: dict[str, Any]) -> list[dict[str, Any]]:
        """The connections of one lightpath: its top connection first, then
        one per ROADM it crosses; [] if it has no route."""
        svc = lightpath["uuid"]
        hops = self.snapshot.routes.get(svc)
        if not hops:
            return []
        nodes = [self.node_uuid(str(h.get("uid"))) for h in hops]
        if any(n is None for n in nodes) or len(nodes) < 2:
            return []
        resolved: list[tuple[str, str]] = [n for n in nodes if n is not None]
        # The NEP sequence: each node's NEP toward the previous node, then
        # its NEP toward the next one.
        ports: list[tuple[str, str, str, str]] = []  # (topology, node, nep, role)
        for index, (topo, node) in enumerate(resolved):
            if index > 0:
                nep = self.nep_toward.get((node, resolved[index - 1][1]))
                if nep is None:
                    return []
                ports.append((topo, node, nep, "in"))
            if index < len(resolved) - 1:
                nep = self.nep_toward.get((node, resolved[index + 1][1]))
                if nep is None:
                    return []
                ports.append((topo, node, nep, "out"))
        state = _states(lightpath, "operational-state", "lifecycle-state")
        channel = services.channel_of(lightpath)
        refs = []
        last = len(ports) - 1
        for position, (topo, node, nep, role) in enumerate(ports):
            cep_uuid = derived_uuid("cep", svc, nep)
            terminal = position in (0, last)
            cep: dict[str, Any] = {
                "uuid": cep_uuid,
                "name": [{"value-name": "lightpath", "value": svc}],
                "layer-protocol-name": ph.PHOTONIC_MEDIA,
                "layer-protocol-qualifier": ph.QUALIFIER_OTSI if terminal else ph.QUALIFIER_MC,
                "parent-node-edge-point": {
                    "topology-uuid": topo, "node-uuid": node, "node-edge-point-uuid": nep,
                },
                "connection-port-direction": "OUTPUT" if role == "out" else "INPUT",
                **state,
            }
            if terminal:
                cep["termination-direction"] = "SOURCE" if position == 0 else "SINK"
            cep.update(channel.cep_augments(terminal=terminal, source=position == 0))
            self.ceps_by_nep.setdefault(nep, []).append(cep)
            refs.append({
                "topology-uuid": topo, "node-uuid": node, "node-edge-point-uuid": nep,
                "connection-end-point-uuid": cep_uuid,
            })
        lower = []
        cross_connections = []
        for position in range(1, last, 2):
            ingress, egress = refs[position], refs[position + 1]
            xc_uuid = derived_uuid("connection", svc, ingress["node-uuid"])
            lower.append({"connection-uuid": xc_uuid})
            cross_connections.append({
                "uuid": xc_uuid,
                "connection-end-point": [ingress, egress],
                "route": [{"local-id": "1", "connection-end-point": [ingress, egress]}],
                "direction": "UNIDIRECTIONAL",
                "layer-protocol-name": ph.PHOTONIC_MEDIA,
                **state,
            })
        top: dict[str, Any] = {
            "uuid": derived_uuid("connection", svc),
            "name": [{"value-name": "lightpath", "value": svc}],
            "connection-end-point": [refs[0], refs[last]],
            "route": [{"local-id": "1", "connection-end-point": refs}],
            "direction": "UNIDIRECTIONAL",
            "layer-protocol-name": ph.PHOTONIC_MEDIA,
            **state,
        }
        if lower:
            top["lower-connection"] = lower
        return [top, *cross_connections]

    # -- path computation ----------------------------------------------------------

    def path_computation_context(self) -> dict[str, Any]:
        pcc = self.ctx.get("tapi-path-computation:path-computation-context") or {}
        out: dict[str, Any] = {}
        pcs = [
            services.view_path_comp_service(p, self)
            for p in pcc.get("path-comp-service") or [] if isinstance(p, dict) and "uuid" in p
        ]
        if pcs:
            out["path-comp-service"] = pcs
        paths = [self.path(p) for p in pcc.get("path") or [] if isinstance(p, dict) and "uuid" in p]
        if paths:
            out["path"] = paths
        return out

    def path(self, path: dict[str, Any]) -> dict[str, Any]:
        out: dict[str, Any] = {"uuid": path["uuid"]}
        names = _names(path.get("name"))
        if names:
            out["name"] = names
        links = [
            {"topology-uuid": link["topology-uuid"], "link-uuid": link["link-uuid"]}
            for link in path.get("link") or []
            if isinstance(link, dict) and "topology-uuid" in link and "link-uuid" in link
        ]
        if links:
            out["link"] = links
        costs = _costs((path.get("routing-constraint") or {}).get("cost-characteristic"))
        if costs:
            out["routing-constraint"] = {"cost-characteristic": costs}
        if path.get("direction") in _FORWARDING:
            out["direction"] = path["direction"]
        if isinstance(path.get("layer-protocol-name"), str):
            out["layer-protocol-name"] = path["layer-protocol-name"]
        return out

    def topology_of_link(self, link_uuid: str) -> str | None:
        for topo in self.topologies:
            if any(link.get("uuid") == link_uuid for link in topo.get("link") or []):
                return str(topo["uuid"])
        return None

    def topology_of_node(self, node_uuid: str) -> str | None:
        for topo in self.topologies:
            if any(node.get("uuid") == node_uuid for node in topo.get("node") or []):
                return str(topo["uuid"])
        return None

    @property
    def default_topology(self) -> str | None:
        return str(self.topologies[0]["uuid"]) if self.topologies else None


def _layers(value: Any) -> list[str]:
    if isinstance(value, str):
        value = [value]
    return [v for v in value or [] if isinstance(v, str)]


def _costs(entries: Any) -> list[dict[str, str]]:
    out = []
    for entry in entries or []:
        if isinstance(entry, dict) and "cost-name" in entry:
            item = {"cost-name": str(entry["cost-name"])}
            for k in ("cost-value", "cost-algorithm"):
                if entry.get(k) is not None:
                    item[k] = str(entry[k])
            out.append(item)
    return out


def _prune(value: Any) -> Any:
    """Drop empty containers below the context: a non-presence container
    with nothing in it is not data (RFC 7950 §7.5.1)."""
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            pruned = _prune(v)
            if pruned == {} or pruned == []:
                continue
            out[k] = pruned
        return out
    if isinstance(value, list):
        return [_prune(v) for v in value]
    return value


def build(snapshot: Snapshot, notification_context: dict[str, Any] | None = None) -> dict[str, Any]:
    """The v2.1.3 ``{"tapi-common:context": …}`` of a snapshot."""
    return Builder(snapshot, notification_context).build()
