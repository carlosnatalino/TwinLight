"""tapi-notification, by polling the twin.

The twin publishes no change notifications, so the adapter raises them: it
reads the twin every ``poll_seconds`` while a subscription is ACTIVE, builds
the v2.1.3 context, and compares each object with the last read. An object
that appears is an OBJECT_CREATION, one that disappears an OBJECT_DELETION,
and a top-level leaf that changes value (an ``operational-state`` when a
fibre is cut, say) an ATTRIBUTE_VALUE_CHANGE. The twin has no alarms and no
performance thresholds, so ALARM_EVENT and THRESHOLD_CROSSING_ALERT are not
supported (``SUPPORTED_TYPES``). A change that comes and goes between two
reads is not seen.

Notifications reach a subscriber three ways: the subscription's
``notification`` list in the datastore, the ``get-notification-list`` RPC,
and the subscription's ``notification-channel/stream-address``, an RFC 8040
§6 event stream (``text/event-stream``, one ``ietf-restconf:notification``
per event). Subscriptions are the adapter's own: they live as long as the
adapter process does.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections import deque
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from tapi213.ids import derived_uuid

log = logging.getLogger("tapi213.notifications")

NM = "tapi-notification"
SUPPORTED_TYPES = ("OBJECT_CREATION", "OBJECT_DELETION", "ATTRIBUTE_VALUE_CHANGE")
SUPPORTED_OBJECTS = (
    "TOPOLOGY", "NODE", "LINK", "NODE_EDGE_POINT", "SERVICE_INTERFACE_POINT",
    "CONNECTIVITY_SERVICE", "CONNECTION", "CONNECTION_END_POINT",
    "PATH_COMPUTATION_SERVICE", "PATH",
)
#: Notifications kept per subscription and in the context's list.
HISTORY = 1000

_STATE_LEAVES = frozenset({"operational-state", "lifecycle-state", "administrative-state"})


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


@dataclass
class Subscription:
    uuid: str
    config: dict[str, Any]  # canonical: name, subscription-filter, subscription-state
    notifications: deque[dict[str, Any]] = field(default_factory=lambda: deque(maxlen=HISTORY))
    listeners: set[asyncio.Queue[dict[str, Any]]] = field(default_factory=set)

    @property
    def active(self) -> bool:
        return bool(self.config.get("subscription-state", "ACTIVE") == "ACTIVE")

    def wants(self, event: dict[str, Any]) -> bool:
        filt = self.config.get("subscription-filter") or {}
        for member, value in (
            ("requested-notification-types", event["notification-type"]),
            ("requested-object-types", event["target-object-type"]),
            ("requested-layer-protocols", event.get("layer-protocol-name")),
            ("requested-object-identifier", event["target-object-identifier"]),
        ):
            wanted = filt.get(member)
            if wanted and value not in wanted:
                return False
        return True

    def content(self, event: dict[str, Any]) -> dict[str, Any]:
        """The event as this subscription publishes it: without its content
        when ``include-content`` is false (the subscriber reads it by uuid)."""
        if (self.config.get("subscription-filter") or {}).get("include-content", True):
            return event
        keep = (
            "uuid", "notification-type", "target-object-type", "target-object-identifier",
            "event-time-stamp", "sequence-number",
        )
        return {k: event[k] for k in keep if k in event}


def objects(context: dict[str, Any]) -> dict[tuple[str, str], tuple[dict[str, Any], dict[str, Any]]]:
    """Every object a notification can be about, in a v2.1.3 context:
    ``(object type, uuid) → (top-level leaves, the object)``."""
    out: dict[tuple[str, str], tuple[dict[str, Any], dict[str, Any]]] = {}

    def add(kind: str, obj: dict[str, Any]) -> None:
        if isinstance(obj, dict) and isinstance(obj.get("uuid"), str):
            leaves = {k: v for k, v in obj.items() if not isinstance(v, (dict, list))}
            out[(kind, obj["uuid"])] = (leaves, obj)

    for sip in context.get("service-interface-point", []):
        add("SERVICE_INTERFACE_POINT", sip)
    for topo in (context.get("tapi-topology:topology-context") or {}).get("topology", []):
        add("TOPOLOGY", topo)
        for node in topo.get("node", []):
            add("NODE", node)
            for nep in node.get("owned-node-edge-point", []):
                add("NODE_EDGE_POINT", nep)
                for cep in (nep.get("tapi-connectivity:cep-list") or {}).get("connection-end-point", []):
                    add("CONNECTION_END_POINT", cep)
        for link in topo.get("link", []):
            add("LINK", link)
    cc = context.get("tapi-connectivity:connectivity-context") or {}
    for svc in cc.get("connectivity-service", []):
        add("CONNECTIVITY_SERVICE", svc)
    for conn in cc.get("connection", []):
        add("CONNECTION", conn)
    pcc = context.get("tapi-path-computation:path-computation-context") or {}
    for pcs in pcc.get("path-comp-service", []):
        add("PATH_COMPUTATION_SERVICE", pcs)
    for path in pcc.get("path", []):
        add("PATH", path)
    return out


class NotificationStore:
    """The adapter's subscriptions and the notifications raised for them."""

    def __init__(self, stream_root: str = "/streams") -> None:
        self.subscriptions: dict[str, Subscription] = {}
        self.context_notifications: deque[dict[str, Any]] = deque(maxlen=HISTORY)
        self.sequence = 0
        self.stream_root = stream_root
        self._baseline: dict[tuple[str, str], tuple[dict[str, Any], dict[str, Any]]] | None = None

    # -- configuration ------------------------------------------------------------

    def config_entries(self) -> list[dict[str, Any]]:
        return [{"uuid": s.uuid, **s.config} for s in self.subscriptions.values()]

    def replace(self, entries: list[dict[str, Any]]) -> None:
        """Make the subscriptions those of ``entries`` (canonical config):
        new ones start, missing ones end, changed ones take their new filter."""
        wanted = {e["uuid"]: {k: v for k, v in e.items() if k != "uuid"} for e in entries}
        for uuid in list(self.subscriptions):
            if uuid not in wanted:
                self._close(self.subscriptions.pop(uuid))
        for uuid, config in wanted.items():
            if uuid in self.subscriptions:
                self.subscriptions[uuid].config = config
            else:
                self.subscriptions[uuid] = Subscription(uuid, config)
        if not self.active:
            self._baseline = None

    @property
    def active(self) -> bool:
        return any(s.active for s in self.subscriptions.values())

    def stream_name(self, uuid: str) -> str:
        return f"tapi-notification-{uuid}"

    def stream_address(self, uuid: str) -> str:
        return f"{self.stream_root}/{self.stream_name(uuid)}"

    # -- the datastore's view ------------------------------------------------------

    def view(self) -> dict[str, Any]:
        """``tapi-notification:notification-context``, config and state."""
        subs = []
        for sub in self.subscriptions.values():
            entry: dict[str, Any] = {"uuid": sub.uuid, **json.loads(json.dumps(sub.config))}
            if sub.notifications:
                entry["notification"] = [sub.content(n) for n in sub.notifications]
            entry["notification-channel"] = {
                "stream-address": self.stream_address(sub.uuid),
                "next-sequence-no": str(self.sequence + 1),
            }
            entry["supported-notification-types"] = list(SUPPORTED_TYPES)
            entry["supported-object-types"] = list(SUPPORTED_OBJECTS)
            subs.append(entry)
        out: dict[str, Any] = {}
        if subs:
            out["notif-subscription"] = subs
        if self.context_notifications:
            out["notification"] = list(self.context_notifications)
        return out

    # -- raising notifications -------------------------------------------------------

    def observe(self, context: dict[str, Any]) -> list[dict[str, Any]]:
        """Compare a v2.1.3 context with the last one observed; raise and
        deliver a notification for each difference. The first observation
        only sets the baseline."""
        current = objects(context)
        previous, self._baseline = self._baseline, current
        if previous is None:
            return []
        stamp = now()
        events = []
        for key in sorted(previous.keys() - current.keys()):
            events.append(self._event("OBJECT_DELETION", key, previous[key][1], stamp))
        for key in sorted(current.keys() - previous.keys()):
            events.append(self._event("OBJECT_CREATION", key, current[key][1], stamp))
        for key in sorted(current.keys() & previous.keys()):
            old, new = previous[key][0], current[key][0]
            changed = [
                {"value-name": name, **({"old-value": _text(old[name])} if name in old else {}),
                 **({"new-value": _text(new[name])} if name in new else {})}
                for name in sorted(old.keys() | new.keys())
                if old.get(name) != new.get(name)
            ]
            if changed:
                event = self._event("ATTRIBUTE_VALUE_CHANGE", key, current[key][1], stamp)
                event["changed-attributes"] = changed
                if all(c["value-name"] in _STATE_LEAVES for c in changed):
                    event["source-indicator"] = "RESOURCE_OPERATION"
                events.append(event)
        for event in events:
            self.context_notifications.append(event)
            for sub in self.subscriptions.values():
                if sub.active and sub.wants(event):
                    sub.notifications.append(event)
                    published = sub.content(event)
                    for queue in list(sub.listeners):
                        queue.put_nowait(published)
        return events

    def _event(self, kind: str, key: tuple[str, str], obj: dict[str, Any], stamp: str) -> dict[str, Any]:
        self.sequence += 1
        object_type, uuid = key
        event: dict[str, Any] = {
            "uuid": derived_uuid("notification", str(self.sequence), stamp),
            "notification-type": kind,
            "target-object-type": object_type,
            "target-object-identifier": uuid,
            "event-time-stamp": stamp,
            "sequence-number": str(self.sequence),
            "source-indicator": "UNKNOWN",
        }
        names = [n for n in obj.get("name", []) if isinstance(n, dict) and "value-name" in n]
        if names:
            event["target-object-name"] = names
        layer = obj.get("layer-protocol-name")
        if isinstance(layer, list):
            layer = layer[0] if len(layer) == 1 else None
        if isinstance(layer, str):
            event["layer-protocol-name"] = layer
        return event

    # -- event streams ------------------------------------------------------------------

    def listen(self, uuid: str) -> asyncio.Queue[dict[str, Any]]:
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self.subscriptions[uuid].listeners.add(queue)
        return queue

    def unlisten(self, uuid: str, queue: asyncio.Queue[dict[str, Any]]) -> None:
        sub = self.subscriptions.get(uuid)
        if sub is not None:
            sub.listeners.discard(queue)

    def _close(self, sub: Subscription) -> None:
        for queue in list(sub.listeners):
            queue.put_nowait({})  # ends the stream


def _text(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)
