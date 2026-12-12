"""The adapter's RESTCONF datastore: reads cut from the v2.1.3 view, edits
turned into one write to the twin.

An edit (RFC 8040 §4.4 to §4.7) is applied to the datastore's configuration
as v2.1.3 sees it, the result is validated (the schema's constraints), and
the difference is committed object by object: connectivity services and
path computation services to the twin, in one ``PUT`` of its context
(``twin.TwinClient.put_context``), notification subscriptions to the
adapter's own store once the twin has taken its part. Everything else in the
configuration is the twin's and fixed: the context's ``uuid`` and ``name``
and the service interface points, which the twin derives from its topology.
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import time
from dataclasses import dataclass, field
from typing import Any

from tapi213 import services, yang
from tapi213.errors import RestconfError, not_found
from tapi213.notifications import NotificationStore
from tapi213.paths import Target, entry_matches, find
from tapi213.schema import CONTEXT, Node, Schema
from tapi213.twin import (
    Snapshot,
    TwinClient,
    TwinConflictError,
    TwinRefusedError,
)
from tapi213.view import Builder

CC = "tapi-connectivity:connectivity-context"
PCC = "tapi-path-computation:path-computation-context"
NC = "tapi-notification:notification-context"
TC = "tapi-topology:topology-context"

#: Attempts at a write that races another client of the twin (412).
WRITE_ATTEMPTS = 4


@dataclass
class Validator:
    """An entity-tag and the time the adapter first saw it."""

    tag: str
    modified: float


@dataclass
class View:
    """One read: the v2.1.3 context, its configuration, its validators."""

    tree: dict[str, Any]
    config: dict[str, Any]
    builder: Builder
    full: Validator
    config_validator: Validator
    snapshot: Snapshot


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:32]


@dataclass
class _Plan:
    """What an edit changes: twin services to drop and to add (a
    replacement is both), and the subscriptions afterwards."""

    drop_services: set[str] = field(default_factory=set)
    add_services: list[dict[str, Any]] = field(default_factory=list)
    new_services: set[str] = field(default_factory=set)
    drop_pcs: set[str] = field(default_factory=set)
    add_pcs: list[dict[str, Any]] = field(default_factory=list)
    new_pcs: set[str] = field(default_factory=set)
    subscriptions: list[dict[str, Any]] | None = None
    #: Services that ask for a media channel's width and not for its band:
    #: their configuration, UUID and lightpaths, for ``services.check_width``.
    widths: list[tuple[dict[str, Any], str, list[dict[str, Any]]]] = field(default_factory=list)

    @property
    def touches_twin(self) -> bool:
        return bool(self.drop_services or self.add_services or self.drop_pcs or self.add_pcs)


class Datastore:
    def __init__(self, schema: Schema, twin: TwinClient, notifications: NotificationStore) -> None:
        self.schema = schema
        self.twin = twin
        self.notifications = notifications
        self.write_lock = asyncio.Lock()
        self._validators: dict[str, Validator] = {}

    # -- reads ---------------------------------------------------------------------

    async def view(self, *, fresh: bool = False) -> View:
        if fresh:
            self.twin.invalidate()
        snapshot = await self.twin.snapshot()
        builder = Builder(snapshot, self.notifications.view())
        tree = builder.build()
        config = yang.filter_content(self.schema.root, tree, "config") or {}
        return View(
            tree, config, builder,
            self._validator("full", tree), self._validator("config", config), snapshot,
        )

    def _validator(self, kind: str, value: Any) -> Validator:
        tag = _digest(value)
        current = self._validators.get(kind)
        if current is None or current.tag != tag:
            current = Validator(tag, time.time())
            self._validators[kind] = current
        return current

    # -- edits ----------------------------------------------------------------------

    async def edit(
        self,
        method: str,
        target: Target,
        body: Any,
        check: Any = None,
    ) -> bool:
        """Apply an edit; True when it created its target (POST, or a PUT
        that created), for the 201.

        ``check(view, exists)`` evaluates the request's preconditions against
        the datastore the edit is applied to, and raises to refuse it.
        """
        async with self.write_lock:
            for attempt in range(WRITE_ATTEMPTS):
                current = await self.view(fresh=True)
                exists = self._exists(current.config, current.tree, target, method)
                if check is not None:
                    check(current, exists)
                new_config, created = apply(self.schema, current.config, method, target, body)
                plan = self.plan(current, new_config)
                if plan.widths:
                    available = await self.twin.media_channel_widths()
                    for config, uuid, lightpaths in plan.widths:
                        services.check_width(config, uuid, lightpaths, available)
                try:
                    await self.commit(current, plan)
                except TwinConflictError:
                    if attempt == WRITE_ATTEMPTS - 1:
                        raise RestconfError(
                            409, "in-use",
                            "the twin's datastore kept changing under this edit; try again",
                        ) from None
                    continue
                return created
        raise AssertionError("unreachable")  # pragma: no cover

    def _exists(self, config: dict[str, Any], tree: dict[str, Any], target: Target, method: str) -> bool:
        try:
            find(config if method != "GET" else tree, target)
        except RestconfError:
            return False
        return True

    def plan(self, current: View, new_config: dict[str, Any]) -> _Plan:
        """The changes from ``current``'s configuration to ``new_config``,
        validated."""
        context_node = self.schema.context
        new_ctx = new_config.get(CONTEXT)
        if new_ctx is None:
            raise RestconfError(
                403, "access-denied",
                "tapi-common:context is the twin's: it cannot be deleted", path=f"/{CONTEXT}",
            )
        yang.constraints(context_node, new_ctx, f"/{CONTEXT}", config_only=True)
        old_ctx = current.config.get(CONTEXT, {})
        self._check_fixed(old_ctx, new_ctx)
        plan = _Plan()
        service_node = context_node.descend(CC, "tapi-connectivity:connectivity-service")
        pcs_node = context_node.descend(PCC, "tapi-path-computation:path-comp-service")
        groups = {g.uuid: g for g in services.group(_twin_services(current.snapshot), current.builder)}
        old_services = _entries(old_ctx, CC, "connectivity-service")
        new_services = _entries(new_ctx, CC, "connectivity-service")
        for uuid in old_services.keys() - new_services.keys():
            plan.drop_services.update(lp["uuid"] for lp in groups[uuid].lightpaths)
        for uuid, entry in new_services.items():
            old = old_services.get(uuid)
            if old is not None and _same(service_node, old, entry):
                continue
            config = {k: v for k, v in entry.items() if k not in ("uuid", "name")}
            lightpaths = services.to_twin(config, uuid, entry.get("name", []), current.builder)
            self._check_uuids_free(current, lightpaths, groups.get(uuid))
            if (
                services.requested_width_mhz(config, uuid) is not None
                and services.channel_of(lightpaths[0]).spectrum_hz is None
            ):
                plan.widths.append((config, uuid, lightpaths))
            if old is not None:
                plan.drop_services.update(lp["uuid"] for lp in groups[uuid].lightpaths)
            else:
                plan.new_services.update(lp["uuid"] for lp in lightpaths)
            plan.add_services.extend(lightpaths)
        old_pcs = _entries(old_ctx, PCC, "path-comp-service")
        new_pcs = _entries(new_ctx, PCC, "path-comp-service")
        plan.drop_pcs.update(old_pcs.keys() - new_pcs.keys())
        for uuid, entry in new_pcs.items():
            old = old_pcs.get(uuid)
            if old is not None and _same(pcs_node, old, entry):
                continue
            config = {k: v for k, v in entry.items() if k not in ("uuid", "name")}
            plan.add_pcs.append(services.pcs_to_twin(config, uuid, entry.get("name", []), current.builder))
            if old is not None:
                plan.drop_pcs.add(uuid)
            else:
                plan.new_pcs.add(uuid)
        old_subs = _entries(old_ctx, NC, "notif-subscription")
        new_subs = _entries(new_ctx, NC, "notif-subscription")
        sub_node = context_node.descend(NC, f"{NC.split(':')[0]}:notif-subscription")
        if old_subs.keys() != new_subs.keys() or not all(
            _same(sub_node, old_subs[u], new_subs[u]) for u in new_subs
        ):
            plan.subscriptions = list(new_subs.values())
        return plan

    def _check_fixed(self, old: dict[str, Any], new: dict[str, Any]) -> None:
        """The configuration the twin owns must come back as it is."""
        for member in ("uuid", "name"):
            if old.get(member) != new.get(member):
                raise RestconfError(
                    403, "access-denied",
                    f"the context's {member} is the twin's, and a write must leave it as it is",
                    path=f"/{CONTEXT}/{member}",
                )
        old_sips = {s["uuid"]: s for s in old.get("service-interface-point", [])}
        new_sips = {s["uuid"]: s for s in new.get("service-interface-point", [])}
        for uuid in old_sips.keys() ^ new_sips.keys():
            verb = "created" if uuid in new_sips else "deleted"
            raise RestconfError(
                403, "access-denied",
                f"service interface points are the twin's, from its topology: one cannot be {verb}",
                path=f"/{CONTEXT}/service-interface-point[uuid={yang.quote(uuid)}]",
            )
        for uuid, sip in new_sips.items():
            if sip != old_sips[uuid]:
                member = next(
                    k for k in sorted(sip.keys() | old_sips[uuid].keys())
                    if sip.get(k) != old_sips[uuid].get(k)
                )
                raise RestconfError(
                    501, "operation-not-supported",
                    f"the twin does not implement a change of a service interface point's {member}",
                    path=f"/{CONTEXT}/service-interface-point[uuid={yang.quote(uuid)}]/{member}",
                )
        for member in (TC,):
            # A non-presence container: absent and empty are the same data.
            if (old.get(member) or {}) != (new.get(member) or {}):  # pragma: no cover - no configuration below
                raise RestconfError(403, "access-denied", f"{member} is the twin's", path=f"/{CONTEXT}/{member}")

    def _check_uuids_free(
        self, current: View, lightpaths: list[dict[str, Any]], group: services.Group | None,
    ) -> None:
        """A new service's lightpaths may not take the UUID of one of the
        twin's that is not part of it (the reverse lightpath's derived UUID)."""
        mine = {lp["uuid"] for lp in group.lightpaths} if group else set()
        taken = {s["uuid"] for s in _twin_services(current.snapshot)} - mine
        for lp in lightpaths:
            if lp["uuid"] in taken:
                raise RestconfError(
                    409, "resource-denied",
                    f"the twin already has a lightpath {lp['uuid']}, which this service's reverse "
                    "direction would replace",
                    path=f"{services.SERVICE_PATH}[uuid={yang.quote(lp['uuid'])}]",
                )

    async def commit(self, current: View, plan: _Plan) -> None:
        if plan.touches_twin:
            twin_ctx, etag = await self.twin.get_context(config_only=True)
            body = copy.deepcopy(twin_ctx)
            cc = body.setdefault(CC, {})
            twin_services = [s for s in cc.get("connectivity-service", []) if isinstance(s, dict)]
            present = {s.get("uuid") for s in twin_services}
            if not plan.drop_services <= present or plan.new_services & present:
                raise TwinConflictError("the twin's lightpaths changed since the read")
            kept = [s for s in twin_services if s.get("uuid") not in plan.drop_services]
            cc["connectivity-service"] = kept + plan.add_services
            pcc = body.setdefault(PCC, {})
            twin_pcs = [p for p in pcc.get("path-comp-service", []) if isinstance(p, dict)]
            present_pcs = {p.get("uuid") for p in twin_pcs}
            if not plan.drop_pcs <= present_pcs or plan.new_pcs & present_pcs:
                raise TwinConflictError("the twin's path computation services changed since the read")
            pcc["path-comp-service"] = [p for p in twin_pcs if p.get("uuid") not in plan.drop_pcs] + plan.add_pcs
            try:
                await self.twin.put_context(body, etag)
            except TwinRefusedError as exc:
                raise _relay(exc) from exc
        if plan.subscriptions is not None:
            self.notifications.replace(plan.subscriptions)


def _twin_services(snapshot: Snapshot) -> list[dict[str, Any]]:
    return [
        s for s in (snapshot.context.get(CC) or {}).get("connectivity-service", [])
        if isinstance(s, dict) and "uuid" in s
    ]


def _same(node: Node, a: Any, b: Any) -> bool:
    """Whether two configurations of ``node`` are the same data: the order of
    a list's entries and of a leaf-list's values is the server's to choose
    (``ordered-by system``, RFC 7950 §7.7.7), so it does not count."""
    return bool(yang.normalize(node, a) == yang.normalize(node, b))


def _entries(ctx: dict[str, Any], container: str, member: str) -> dict[str, dict[str, Any]]:
    return {e["uuid"]: e for e in (ctx.get(container) or {}).get(member, [])}


def _relay(exc: TwinRefusedError) -> RestconfError:
    """The twin's refusal, as this adapter's error: its tag and message,
    without its error-path, which names a v2.6.0 node."""
    status = exc.status if 400 <= exc.status < 500 else 409
    tag = exc.tag
    if status == 404:
        status, tag = 409, "data-missing"
    return RestconfError(status, tag, f"the twin refused the change: {exc}", app_tag=exc.app_tag)


# -- applying an edit to an RFC 7951 tree ----------------------------------------------


def apply(
    schema: Schema, config: dict[str, Any], method: str, target: Target, body: Any,
) -> tuple[dict[str, Any], bool]:
    """``config`` with the edit applied, and whether the edit created its target."""
    new = copy.deepcopy(config)
    if target.is_datastore:
        return _apply_datastore(schema, new, method, body)
    node = target.node
    assert node is not None
    if method == "DELETE":
        _remove(new, target)
        return new, False
    if method == "POST":
        return _post(schema, new, target, body)
    value = _target_body(schema, target, body)
    if method == "PUT":
        created = not _present(new, target)
        _put(new, target, value)
        return new, created
    if method == "PATCH":
        if not _present(new, target):
            raise not_found(
                f"no such resource: {target.instance_identifier()} (a plain patch merges into an "
                "existing resource, RFC 8040 §4.6.1)",
                target.instance_identifier(),
            )
        _merge_at(new, target, value)
        return new, False
    raise AssertionError(method)  # pragma: no cover


#: Top-level members of the datastore that are the IETF modules' state:
#: a body read with GET may carry them back; an edit ignores state.
IETF_STATE = (
    "ietf-yang-library:yang-library",
    "ietf-yang-library:modules-state",
    "ietf-restconf-monitoring:restconf-state",
)


def _apply_datastore(
    schema: Schema, config: dict[str, Any], method: str, body: Any,
) -> tuple[dict[str, Any], bool]:
    if method == "POST":
        value = _one_member(body)
        member = next(iter(value))
        decoded = yang.members(schema, schema.root, value, "edit", "", top=True)
        if member in config:
            raise RestconfError(
                409, "resource-denied", f"{member} exists; POST creates a resource (RFC 8040 §4.4.1)",
                path=f"/{member}",
            )
        config.update(decoded)
        return config, True
    if not isinstance(body, dict) or set(body) != {"ietf-restconf:data"} or not isinstance(
        body["ietf-restconf:data"], dict,
    ):
        raise RestconfError(
            400, "invalid-value",
            "the body of a PUT or PATCH of the datastore is its representation, "
            '{"ietf-restconf:data": {…}} (RFC 8040 §3.4, §4.5)',
        )
    members = {k: v for k, v in body["ietf-restconf:data"].items() if k not in IETF_STATE}
    decoded = yang.members(schema, schema.root, members, "edit", "", top=True)
    if method == "PUT":
        return decoded, False
    _merge(schema.root, config, decoded)
    return config, False


def _one_member(body: Any) -> dict[str, Any]:
    if not isinstance(body, dict) or len(body) != 1:
        raise RestconfError(
            400, "invalid-value",
            "the body must hold exactly one instance of the resource (RFC 8040 §4.4.1, §4.5, "
            f"§4.6.1); it has {len(body) if isinstance(body, dict) else 'no'} member(s)",
        )
    return body


def _target_body(schema: Schema, target: Target, body: Any) -> Any:
    """The new value of a PUT's or PATCH's target, from its body: the target
    itself, named with its module, as its GET returns it."""
    node = target.node
    assert node is not None
    _one_member(body)
    member = next(iter(body))
    if member != target.member():
        raise RestconfError(
            400, "invalid-value",
            f"the body must be the target resource, {target.member()!r}, not {member!r} "
            "(RFC 8040 §4.5)",
        )
    if node.config is False:
        raise _read_only(node, target)
    value = yang.check(schema, node, body[member], "edit", target.node_path())
    if target.whole_list:
        raise RestconfError(
            405, "operation-not-supported",
            f"{node.name} is a list: write one of its entries, by its keys",
        )
    if node.kind in ("list", "leaf-list"):
        if not isinstance(value, list) or len(value) != 1:
            raise RestconfError(
                400, "invalid-value",
                f"the body holds one entry of {node.name}, the target (RFC 8040 §4.5)",
            )
        keys = target.steps[-1].keys
        assert keys is not None
        if not entry_matches(node, value[0], keys):
            raise RestconfError(
                400, "invalid-value",
                "the entry's key values differ from those in the resource path (RFC 8040 §4.5)",
                path=target.instance_identifier(),
            )
        return value[0]
    return value


def _read_only(node: Node, target: Target) -> RestconfError:
    return RestconfError(
        405, "operation-not-supported",
        f"{node.name} is config false: state the server reports, which no client writes",
        path=target.instance_identifier(),
        headers={"Allow": "GET, HEAD, OPTIONS"},
    )


def _post(schema: Schema, config: dict[str, Any], target: Target, body: Any) -> tuple[dict[str, Any], bool]:
    parent = target.node
    assert parent is not None
    if parent.config is False:
        raise _read_only(parent, target)
    if target.whole_list or parent.kind in ("leaf", "leaf-list"):
        raise RestconfError(
            405, "operation-not-supported",
            "POST creates a child of a container or a list entry (RFC 8040 §4.4.1)",
        )
    _one_member(body)
    member = next(iter(body))
    child = yang.resolve_member(schema, parent, member, target.instance_identifier(), top=True)
    if child.config is False:
        raise RestconfError(
            400, "invalid-value",
            f"{child.name} is config false: state the server reports, which no client creates",
            path=target.instance_identifier(),
        )
    decoded = yang.members(schema, parent, body, "edit", target.instance_identifier(), top=True)
    value = decoded[member]
    holder = _holder(config, target, create=True)
    local = parent.member(child)
    if child.kind in ("list", "leaf-list"):
        if len(value) != 1:
            raise RestconfError(
                400, "invalid-value",
                f"POST creates one entry of {child.name}; the body has {len(value)} (RFC 8040 §4.4.1)",
            )
        entry = value[0]
        existing = holder.setdefault(local, [])
        keys = tuple(entry[k] for k in child.keys) if child.kind == "list" else (entry,)
        if any(entry_matches(child, e, keys) for e in existing):
            raise RestconfError(
                409, "resource-denied",
                f"{child.name} {'/'.join(map(str, keys))} exists; POST creates a resource "
                "(RFC 8040 §4.4.1)",
            )
        existing.append(entry)
    else:
        if local in holder:
            raise RestconfError(
                409, "resource-denied", f"{child.name} exists; POST creates a resource (RFC 8040 §4.4.1)",
            )
        holder[local] = value
    return config, True


def _holder(config: dict[str, Any], target: Target, *, create: bool) -> dict[str, Any]:
    """The JSON object that holds the target's children (the target's own
    object), created along the way for containers when ``create``."""
    current: Any = config
    parent: Node | None = None
    for step in target.steps:
        node = step.node
        member = node.qname if parent is None or node.module != parent.module else node.name
        if member not in current:
            if not create or node.kind != "container":
                raise not_found(f"no such resource: {target.instance_identifier()}", target.instance_identifier())
            current[member] = {}
        current = current[member]
        if step.keys is not None:
            match = next((e for e in current if entry_matches(node, e, step.keys)), None)
            if match is None:
                raise not_found(f"no such resource: {target.instance_identifier()}", target.instance_identifier())
            current = match
        parent = node
    holder: dict[str, Any] = current
    return holder


def _present(config: dict[str, Any], target: Target) -> bool:
    try:
        find(config, target)
    except RestconfError:
        return False
    return True


def _put(config: dict[str, Any], target: Target, value: Any) -> None:
    parent_target = target.parent()
    holder = _holder(config, parent_target, create=True) if parent_target.steps else config
    node = target.node
    assert node is not None
    parent_node = parent_target.node
    member = node.qname if parent_node is None or parent_node.module != node.module else node.name
    keys = target.steps[-1].keys
    if keys is None:
        holder[member] = value
        return
    entries = holder.setdefault(member, [])
    for index, entry in enumerate(entries):
        if entry_matches(node, entry, keys):
            entries[index] = value
            return
    entries.append(value)


def _remove(config: dict[str, Any], target: Target) -> None:
    if target.whole_list:
        raise RestconfError(
            405, "operation-not-supported", f"{target.node.name} is a list: delete its entries by their keys",  # type: ignore[union-attr]
        )
    if target.node is not None and target.node.config is False:
        raise _read_only(target.node, target)
    find(config, target)  # 404 if absent
    parent_target = target.parent()
    holder = _holder(config, parent_target, create=True) if parent_target.steps else config
    node = target.node
    assert node is not None
    parent_node = parent_target.node
    member = node.qname if parent_node is None or parent_node.module != node.module else node.name
    keys = target.steps[-1].keys
    if keys is None:
        holder.pop(member, None)  # an empty non-presence container: nothing to remove
        return
    holder[member] = [e for e in holder[member] if not entry_matches(node, e, keys)]
    if not holder[member]:
        del holder[member]


def _merge_at(config: dict[str, Any], target: Target, value: Any) -> None:
    node = target.node
    assert node is not None
    if node.kind in ("container", "list"):
        _merge(node, _holder(config, target, create=True), value)
    else:
        _put(config, target, value)


def _merge(node: Node, current: dict[str, Any], new: dict[str, Any]) -> None:
    """RFC 7950 merge (NETCOF ``merge``, RFC 8040 §4.6.1's plain patch)."""
    for member, value in new.items():
        child = node.child(member)
        assert child is not None
        if member not in current or child.kind in ("leaf",):
            current[member] = value
        elif child.kind == "container":
            _merge(child, current[member], value)
        elif child.kind == "leaf-list":
            current[member] = current[member] + [v for v in value if v not in current[member]]
        else:  # list
            for entry in value:
                keys = tuple(entry[k] for k in child.keys)
                match = next((e for e in current[member] if entry_matches(child, e, keys)), None)
                if match is None:
                    current[member].append(entry)
                else:
                    _merge(child, match, entry)
