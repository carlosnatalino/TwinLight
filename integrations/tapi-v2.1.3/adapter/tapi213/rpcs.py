"""The RPCs of the implemented T-API v2.1.3 modules (RFC 8040 §3.6).

Each is a view of the datastore or an edit of it: ``create-connectivity-
service`` is a POST of a connectivity-service built from its input, the
``get-…`` RPCs read what a GET of the datastore would, so an RPC and the
datastore never disagree. An RPC's input is validated against its YANG input
like any body, and its output is cut to its YANG output
(:func:`project`), whose groupings are the data nodes' less a few members.

``…-id-or-name`` inputs match an object's ``uuid`` or the ``value`` of any of
its names.
"""

from __future__ import annotations

import uuid as uuidlib
from collections.abc import Awaitable, Callable
from typing import Any

from tapi213 import notifications as nt
from tapi213 import paths as pth
from tapi213.datastore import CC, NC, PCC, TC, Datastore
from tapi213.errors import RestconfError, unsupported
from tapi213.schema import CONTEXT, Node, Schema

Handler = Callable[["Rpcs", dict[str, Any]], Awaitable[dict[str, Any] | None]]
_HANDLERS: dict[str, Handler] = {}


def rpc(name: str) -> Callable[[Handler], Handler]:
    def register(fn: Handler) -> Handler:
        _HANDLERS[name] = fn
        return fn
    return register


def project(node: Node, value: Any) -> Any:
    """``value`` with only the members ``node`` defines, recursively: a
    data node's view, as an RPC output's grouping holds it."""
    if node.kind in ("leaf", "leaf-list"):
        return value
    if node.kind == "list":
        return [_project_object(node, e) for e in value if isinstance(e, dict)]
    return _project_object(node, value)


def _project_object(node: Node, obj: dict[str, Any]) -> dict[str, Any]:
    out = {}
    for member, item in obj.items():
        child = node.child(member)
        if child is None or node.member(child) != member:
            continue
        projected = project(child, item)
        # A list without entries, or a non-presence container without
        # members, is no data: RFC 7951 has no encoding for it.
        if projected == [] and child.kind in ("list", "leaf-list"):
            continue
        if projected == {} and child.kind == "container" and not child.presence:
            continue
        out[member] = projected
    return out


def _matches(obj: dict[str, Any], id_or_name: str) -> bool:
    if obj.get("uuid") == id_or_name:
        return True
    return any(
        isinstance(n, dict) and n.get("value") == id_or_name for n in obj.get("name", [])
    )


def _one(objects: list[dict[str, Any]], id_or_name: str | None, what: str, member: str) -> dict[str, Any]:
    if id_or_name is None:
        raise RestconfError(
            400, "missing-element", f"the input names no {what} ({member})", info={"bad-element": member},
        )
    found = [o for o in objects if _matches(o, id_or_name)]
    if not found:
        raise RestconfError(
            400, "invalid-value", f"no {what} has the uuid or name {id_or_name!r}",
            info={"bad-element": member},
        )
    if len(found) > 1:
        raise RestconfError(
            400, "invalid-value",
            f"{len(found)} {what}s have the name {id_or_name!r}; name one by its uuid",
            info={"bad-element": member},
        )
    return found[0]


class Rpcs:
    def __init__(self, schema: Schema, datastore: Datastore) -> None:
        self.schema = schema
        self.datastore = datastore

    @property
    def names(self) -> list[str]:
        return [n for n in self.schema.rpc_names if n in _HANDLERS]

    async def invoke(self, name: str, value: dict[str, Any]) -> dict[str, Any] | None:
        """The output of RPC ``name`` (the content of its ``output`` member),
        or None for an RPC without output."""
        out = await _HANDLERS[name](self, value)
        _input, output_node = self.schema.rpc(name)
        if output_node is None:
            return None
        projected: dict[str, Any] = project(output_node, out or {})
        # No output data: 204 No Content (RFC 8040 §4.4.2).
        return projected or None

    # -- helpers -----------------------------------------------------------------------

    async def context(self) -> dict[str, Any]:
        context: dict[str, Any] = (await self.datastore.view()).tree[CONTEXT]
        return context

    def target(self, *steps: tuple[str, tuple[Any, ...] | None]) -> pth.Target:
        node = self.schema.root
        out = []
        for qname, keys in steps:
            node = node.children[qname]
            out.append(pth.Step(node, keys))
        return pth.Target(tuple(out))

    def services(self, ctx: dict[str, Any]) -> list[dict[str, Any]]:
        return list((ctx.get(CC) or {}).get("connectivity-service", []))

    def topologies(self, ctx: dict[str, Any]) -> list[dict[str, Any]]:
        return list((ctx.get(TC) or {}).get("topology", []))


_CONTEXT = ("tapi-common:context", None)
_CC = (CC, None)
_PCC = (PCC, None)
_NC = (NC, None)


# -- tapi-common ------------------------------------------------------------------------


@rpc("tapi-common:get-service-interface-point-details")
async def _sip_details(self: Rpcs, value: dict[str, Any]) -> dict[str, Any]:
    ctx = await self.context()
    sip = _one(ctx.get("service-interface-point", []), value.get("sip-id-or-name"),
               "service interface point", "sip-id-or-name")
    return {"sip": sip}


@rpc("tapi-common:get-service-interface-point-list")
async def _sip_list(self: Rpcs, value: dict[str, Any]) -> dict[str, Any]:
    ctx = await self.context()
    return {"sip": ctx.get("service-interface-point", [])}


@rpc("tapi-common:update-service-interface-point")
async def _sip_update(self: Rpcs, value: dict[str, Any]) -> None:
    ctx = await self.context()
    sip = _one(ctx.get("service-interface-point", []), value.get("sip-id-or-name"),
               "service interface point", "sip-id-or-name")
    state = value.get("state")
    if state is not None and state != sip.get("administrative-state"):
        raise unsupported(
            "the twin's service interface points are UNLOCKED; it does not implement locking one",
        )


# -- tapi-connectivity ---------------------------------------------------------------------

_CONSTRAINTS = ("connectivity-constraint", "routing-constraint", "topology-constraint", "resilience-constraint")


def _service_entry(value: dict[str, Any]) -> dict[str, Any]:
    """The connectivity-service an RPC's input describes: its constraint
    containers are the service's own members, in the data tree."""
    entry: dict[str, Any] = {}
    for container in _CONSTRAINTS:
        entry.update(value.get(container) or {})
    if "end-point" in value:
        entry["end-point"] = value["end-point"]
    state = value.get("state")
    if state is not None:
        if state not in ("LOCKED", "UNLOCKED"):
            raise RestconfError(
                400, "invalid-value",
                f"state {state!r}: a service's administrative-state is LOCKED or UNLOCKED",
                info={"bad-element": "state"},
            )
        entry["administrative-state"] = state
    return entry


@rpc("tapi-connectivity:create-connectivity-service")
async def _create_service(self: Rpcs, value: dict[str, Any]) -> dict[str, Any]:
    uuid = str(uuidlib.uuid4())
    entry = {"uuid": uuid, **_service_entry(value)}
    await self.datastore.edit(
        "POST", self.target(_CONTEXT, _CC), {"tapi-connectivity:connectivity-service": [entry]},
    )
    ctx = await self.context()
    return {"service": _one(self.services(ctx), uuid, "connectivity service", "uuid")}


@rpc("tapi-connectivity:update-connectivity-service")
async def _update_service(self: Rpcs, value: dict[str, Any]) -> dict[str, Any]:
    ctx = await self.context()
    current = _one(self.services(ctx), value.get("service-id-or-name"), "connectivity service",
                   "service-id-or-name")
    uuid = current["uuid"]
    patch = {"uuid": uuid, **_service_entry(value)}
    target = self.target(_CONTEXT, _CC, ("tapi-connectivity:connectivity-service", (uuid,)))
    await self.datastore.edit("PATCH", target, {"tapi-connectivity:connectivity-service": [patch]})
    ctx = await self.context()
    return {"service": _one(self.services(ctx), uuid, "connectivity service", "uuid")}


@rpc("tapi-connectivity:delete-connectivity-service")
async def _delete_service(self: Rpcs, value: dict[str, Any]) -> None:
    ctx = await self.context()
    current = _one(self.services(ctx), value.get("service-id-or-name"), "connectivity service",
                   "service-id-or-name")
    target = self.target(_CONTEXT, _CC, ("tapi-connectivity:connectivity-service", (current["uuid"],)))
    await self.datastore.edit("DELETE", target, None)


@rpc("tapi-connectivity:get-connectivity-service-list")
async def _service_list(self: Rpcs, value: dict[str, Any]) -> dict[str, Any]:
    return {"service": self.services(await self.context())}


@rpc("tapi-connectivity:get-connectivity-service-details")
async def _service_details(self: Rpcs, value: dict[str, Any]) -> dict[str, Any]:
    ctx = await self.context()
    return {"service": _one(self.services(ctx), value.get("service-id-or-name"), "connectivity service",
                            "service-id-or-name")}


@rpc("tapi-connectivity:get-connection-details")
async def _connection_details(self: Rpcs, value: dict[str, Any]) -> dict[str, Any]:
    ctx = await self.context()
    connections = (ctx.get(CC) or {}).get("connection", [])
    return {"connection": _one(connections, value.get("connection-id-or-name"), "connection",
                               "connection-id-or-name")}


@rpc("tapi-connectivity:get-connection-end-point-details")
async def _cep_details(self: Rpcs, value: dict[str, Any]) -> dict[str, Any]:
    ctx = await self.context()
    topology = _one(self.topologies(ctx), value.get("topology-id-or-name"), "topology", "topology-id-or-name")
    node = _one(topology.get("node", []), value.get("node-id-or-name"), "node", "node-id-or-name")
    nep = _one(node.get("owned-node-edge-point", []), value.get("nep-id-or-name"), "node edge point",
               "nep-id-or-name")
    ceps = (nep.get("tapi-connectivity:cep-list") or {}).get("connection-end-point", [])
    return {"connection-end-point": _one(ceps, value.get("cep-id-or-name"), "connection end point",
                                         "cep-id-or-name")}


# -- tapi-topology ---------------------------------------------------------------------------


@rpc("tapi-topology:get-topology-list")
async def _topology_list(self: Rpcs, value: dict[str, Any]) -> dict[str, Any]:
    return {"topology": self.topologies(await self.context())}


@rpc("tapi-topology:get-topology-details")
async def _topology_details(self: Rpcs, value: dict[str, Any]) -> dict[str, Any]:
    ctx = await self.context()
    return {"topology": _one(self.topologies(ctx), value.get("topology-id-or-name"), "topology",
                             "topology-id-or-name")}


@rpc("tapi-topology:get-node-details")
async def _node_details(self: Rpcs, value: dict[str, Any]) -> dict[str, Any]:
    ctx = await self.context()
    topology = _one(self.topologies(ctx), value.get("topology-id-or-name"), "topology", "topology-id-or-name")
    return {"node": _one(topology.get("node", []), value.get("node-id-or-name"), "node", "node-id-or-name")}


@rpc("tapi-topology:get-node-edge-point-details")
async def _nep_details(self: Rpcs, value: dict[str, Any]) -> dict[str, Any]:
    ctx = await self.context()
    topology = _one(self.topologies(ctx), value.get("topology-id-or-name"), "topology", "topology-id-or-name")
    node = _one(topology.get("node", []), value.get("node-id-or-name"), "node", "node-id-or-name")
    return {"node-edge-point": _one(node.get("owned-node-edge-point", []), value.get("ep-id-or-name"),
                                    "node edge point", "ep-id-or-name")}


@rpc("tapi-topology:get-link-details")
async def _link_details(self: Rpcs, value: dict[str, Any]) -> dict[str, Any]:
    ctx = await self.context()
    topology = _one(self.topologies(ctx), value.get("topology-id-or-name"), "topology", "topology-id-or-name")
    return {"link": _one(topology.get("link", []), value.get("link-id-or-name"), "link", "link-id-or-name")}


# -- tapi-path-computation ------------------------------------------------------------------


def _pcs_list(ctx: dict[str, Any]) -> list[dict[str, Any]]:
    return list((ctx.get(PCC) or {}).get("path-comp-service", []))


def _pcs_of_path(ctx: dict[str, Any], id_or_name: str | None) -> dict[str, Any]:
    paths = (ctx.get(PCC) or {}).get("path", [])
    path = _one(paths, id_or_name, "path", "path-id-or-name")
    for pcs in _pcs_list(ctx):
        if any(ref.get("path-uuid") == path["uuid"] for ref in pcs.get("path", [])):
            return pcs
    raise RestconfError(  # pragma: no cover - the twin lists every path under its service
        400, "invalid-value", f"no path computation service holds path {path['uuid']}",
    )


@rpc("tapi-path-computation:compute-p-2-p-path")
async def _compute(self: Rpcs, value: dict[str, Any]) -> dict[str, Any]:
    uuid = str(uuidlib.uuid4())
    entry: dict[str, Any] = {"uuid": uuid}
    if "sep" in value:
        entry["end-point"] = value["sep"]
    for member in ("routing-constraint", "topology-constraint", "objective-function"):
        if member in value:
            entry[member] = value[member]
    await self.datastore.edit(
        "POST", self.target(_CONTEXT, _PCC), {"tapi-path-computation:path-comp-service": [entry]},
    )
    ctx = await self.context()
    return {"service": _one(_pcs_list(ctx), uuid, "path computation service", "uuid")}


@rpc("tapi-path-computation:optimize-p-2-ppath")
async def _optimize(self: Rpcs, value: dict[str, Any]) -> dict[str, Any]:
    ctx = await self.context()
    pcs = _pcs_of_path(ctx, value.get("path-id-or-name"))
    patch: dict[str, Any] = {"uuid": pcs["uuid"]}
    for member in ("routing-constraint", "optimization-constraint", "objective-function"):
        if member in value:
            patch[member] = value[member]
    target = self.target(_CONTEXT, _PCC, ("tapi-path-computation:path-comp-service", (pcs["uuid"],)))
    await self.datastore.edit("PATCH", target, {"tapi-path-computation:path-comp-service": [patch]})
    ctx = await self.context()
    return {"service": _one(_pcs_list(ctx), pcs["uuid"], "path computation service", "uuid")}


@rpc("tapi-path-computation:delete-p-2-p-path")
async def _delete_path(self: Rpcs, value: dict[str, Any]) -> dict[str, Any]:
    ctx = await self.context()
    pcs = _pcs_of_path(ctx, value.get("path-id-or-name"))
    target = self.target(_CONTEXT, _PCC, ("tapi-path-computation:path-comp-service", (pcs["uuid"],)))
    await self.datastore.edit("DELETE", target, None)
    return {"service": pcs}


# -- tapi-notification -------------------------------------------------------------------------


def _subscriptions(ctx: dict[str, Any]) -> list[dict[str, Any]]:
    return list((ctx.get(NC) or {}).get("notif-subscription", []))


@rpc("tapi-notification:get-supported-notification-types")
async def _supported(self: Rpcs, value: dict[str, Any]) -> dict[str, Any]:
    return {
        "supported-notification-types": list(nt.SUPPORTED_TYPES),
        "supported-object-types": list(nt.SUPPORTED_OBJECTS),
    }


def _subscription_entry(value: dict[str, Any]) -> dict[str, Any]:
    entry: dict[str, Any] = {}
    for member in ("subscription-filter", "subscription-state"):
        if member in value:
            entry[member] = value[member]
    return entry


@rpc("tapi-notification:create-notification-subscription-service")
async def _subscribe(self: Rpcs, value: dict[str, Any]) -> dict[str, Any]:
    uuid = str(uuidlib.uuid4())
    entry = {"uuid": uuid, "subscription-state": "ACTIVE", **_subscription_entry(value)}
    await self.datastore.edit(
        "POST", self.target(_CONTEXT, _NC), {"tapi-notification:notif-subscription": [entry]},
    )
    ctx = await self.context()
    return {"subscription-service": _one(_subscriptions(ctx), uuid, "subscription", "uuid")}


@rpc("tapi-notification:update-notification-subscription-service")
async def _update_subscription(self: Rpcs, value: dict[str, Any]) -> dict[str, Any]:
    ctx = await self.context()
    current = _one(_subscriptions(ctx), value.get("subscription-id-or-name"), "subscription",
                   "subscription-id-or-name")
    target = self.target(_CONTEXT, _NC, ("tapi-notification:notif-subscription", (current["uuid"],)))
    entry = {"uuid": current["uuid"], **_subscription_entry(value)}
    if "subscription-filter" in entry:
        # The filter is replaced, not merged: an update names the filter wanted.
        full = {k: v for k, v in current.items() if k in ("uuid", "name", "subscription-state")}
        full.update(entry)
        await self.datastore.edit("PUT", target, {"tapi-notification:notif-subscription": [full]})
    else:
        await self.datastore.edit("PATCH", target, {"tapi-notification:notif-subscription": [entry]})
    ctx = await self.context()
    return {"subscription-service": _one(_subscriptions(ctx), current["uuid"], "subscription", "uuid")}


@rpc("tapi-notification:delete-notification-subscription-service")
async def _unsubscribe(self: Rpcs, value: dict[str, Any]) -> dict[str, Any]:
    ctx = await self.context()
    current = _one(_subscriptions(ctx), value.get("subscription-id-or-name"), "subscription",
                   "subscription-id-or-name")
    target = self.target(_CONTEXT, _NC, ("tapi-notification:notif-subscription", (current["uuid"],)))
    await self.datastore.edit("DELETE", target, None)
    return {"subscription-service": current}


@rpc("tapi-notification:get-notification-subscription-service-details")
async def _subscription_details(self: Rpcs, value: dict[str, Any]) -> dict[str, Any]:
    ctx = await self.context()
    return {"subscription-service": _one(_subscriptions(ctx), value.get("subscription-id-or-name"),
                                         "subscription", "subscription-id-or-name")}


@rpc("tapi-notification:get-notification-subscription-service-list")
async def _subscription_list(self: Rpcs, value: dict[str, Any]) -> dict[str, Any]:
    return {"subscription-service": _subscriptions(await self.context())}


@rpc("tapi-notification:get-notification-list")
async def _notification_list(self: Rpcs, value: dict[str, Any]) -> dict[str, Any]:
    if value.get("time-period"):
        # A string whose YANG description is "none": v2.1.3 gives it no
        # format, so no window can be read from it, and ignoring it would
        # answer a narrower question with everything.
        raise unsupported(
            "time-period: T-API v2.1.3 defines no format for it; ask without it for every "
            f"notification this server keeps (the last {nt.HISTORY}), each with its event-time-stamp",
            "/tapi-notification:get-notification-list/input/time-period",
        )
    ctx = await self.context()
    if value.get("subscription-id-or-name") is None:
        return {"notification": (ctx.get(NC) or {}).get("notification", [])}
    sub = _one(_subscriptions(ctx), value.get("subscription-id-or-name"), "subscription",
               "subscription-id-or-name")
    return {"notification": sub.get("notification", [])}
