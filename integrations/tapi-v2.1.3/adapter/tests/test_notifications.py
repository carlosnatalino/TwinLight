"""tapi-notification raised by comparing two reads of the context."""

from __future__ import annotations

import asyncio
import copy
from typing import Any

import pytest
from tapi213.notifications import NotificationStore, objects
from tapi213.schema import CONTEXT, Schema
from tapi213.yang import check

SUB = "11111111-1111-4111-8111-111111111111"


def context(*services: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {
        "uuid": "ctx",
        "service-interface-point": [{"uuid": "sip-1", "operational-state": "ENABLED"}],
    }
    if services:
        out["tapi-connectivity:connectivity-context"] = {"connectivity-service": list(services)}
    return out


def service(uuid: str, **leaves: Any) -> dict[str, Any]:
    return {
        "uuid": uuid, "name": [{"value-name": "service-name", "value": uuid}],
        "operational-state": "ENABLED", "end-point": [], **leaves,
    }


def store(**filter_: Any) -> NotificationStore:
    out = NotificationStore("/streams")
    config: dict[str, Any] = {"subscription-state": "ACTIVE"}
    if filter_:
        config["subscription-filter"] = filter_
    out.replace([{"uuid": SUB, **config}])
    return out


def test_the_first_read_is_the_baseline() -> None:
    notes = store()
    assert notes.observe(context(service("s1"))) == []


def test_creation_and_deletion() -> None:
    notes = store()
    notes.observe(context(service("s1")))
    created = notes.observe(context(service("s1"), service("s2")))
    assert [(e["notification-type"], e["target-object-type"], e["target-object-identifier"])
            for e in created] == [("OBJECT_CREATION", "CONNECTIVITY_SERVICE", "s2")]
    assert created[0]["target-object-name"] == [{"value-name": "service-name", "value": "s2"}]
    deleted = notes.observe(context(service("s2")))
    assert [(e["notification-type"], e["target-object-identifier"]) for e in deleted] == [
        ("OBJECT_DELETION", "s1"),
    ]
    sequence = [int(e["sequence-number"]) for e in notes.subscriptions[SUB].notifications]
    assert sequence == [1, 2]


def test_a_state_change_is_a_resource_operation() -> None:
    notes = store()
    notes.observe(context(service("s1")))
    (event,) = notes.observe(context(service("s1", **{"operational-state": "DISABLED"})))
    assert event["notification-type"] == "ATTRIBUTE_VALUE_CHANGE"
    assert event["changed-attributes"] == [
        {"value-name": "operational-state", "old-value": "ENABLED", "new-value": "DISABLED"},
    ]
    assert event["source-indicator"] == "RESOURCE_OPERATION"


def test_a_configuration_change_is_not_attributed() -> None:
    notes = store()
    notes.observe(context(service("s1", **{"service-level": "gold"})))
    (event,) = notes.observe(context(service("s1", **{"service-level": "silver"})))
    assert event["source-indicator"] == "UNKNOWN"


def test_the_filter() -> None:
    notes = store(**{"requested-object-types": ["SERVICE_INTERFACE_POINT"]})
    notes.observe(context())
    with_service = context(service("s1"))
    notes.observe(with_service)
    assert list(notes.subscriptions[SUB].notifications) == []
    changed = copy.deepcopy(with_service)
    changed["service-interface-point"][0]["operational-state"] = "DISABLED"
    notes.observe(changed)
    (event,) = notes.subscriptions[SUB].notifications
    assert event["target-object-identifier"] == "sip-1"
    # the context keeps every notification, filtered or not
    assert len(notes.context_notifications) == 2


def test_without_content() -> None:
    notes = store(**{"include-content": False})
    notes.observe(context())
    notes.observe(context(service("s1")))
    (published,) = (notes.subscriptions[SUB].content(e) for e in notes.subscriptions[SUB].notifications)
    assert "target-object-name" not in published
    assert published["target-object-identifier"] == "s1"


def test_a_suspended_subscription_receives_nothing() -> None:
    notes = NotificationStore("/streams")
    notes.replace([{"uuid": SUB, "subscription-state": "SUSPENDED"}])
    assert not notes.active
    notes.observe(context())
    notes.observe(context(service("s1")))
    assert list(notes.subscriptions[SUB].notifications) == []


def test_the_view_conforms(s: Schema) -> None:
    notes = store(**{"requested-notification-types": ["OBJECT_CREATION"]})
    notes.observe(context())
    notes.observe(context(service("s1")))
    view = notes.view()
    node = s.node(CONTEXT, "tapi-notification:notification-context")
    check(s, node, view, "data", f"/{CONTEXT}/tapi-notification:notification-context")
    (sub,) = view["notif-subscription"]
    assert sub["notification-channel"]["stream-address"] == f"/streams/tapi-notification-{SUB}"
    assert sub["notification"][0]["notification-type"] == "OBJECT_CREATION"


def test_listeners_get_events_and_the_end() -> None:
    async def run() -> list[dict[str, Any]]:
        notes = store()
        queue = notes.listen(SUB)
        notes.observe(context())
        notes.observe(context(service("s1")))
        notes.replace([])  # the subscription is deleted: its streams end
        return [queue.get_nowait() for _ in range(queue.qsize())]

    received = asyncio.run(run())
    assert received[0]["notification-type"] == "OBJECT_CREATION"
    assert received[-1] == {}


@pytest.mark.parametrize("kind", ["NODE", "LINK", "NODE_EDGE_POINT", "CONNECTION_END_POINT", "PATH"])
def test_objects_indexes_every_kind(kind: str) -> None:
    ctx: dict[str, Any] = {
        "uuid": "ctx",
        "tapi-topology:topology-context": {"topology": [{
            "uuid": "t", "link": [{"uuid": "l"}],
            "node": [{"uuid": "n", "owned-node-edge-point": [{
                "uuid": "p", "tapi-connectivity:cep-list": {"connection-end-point": [{"uuid": "c"}]},
            }]}],
        }]},
        "tapi-path-computation:path-computation-context": {"path": [{"uuid": "path"}]},
    }
    kinds = {k for k, _uuid in objects(ctx)}
    assert kind in kinds
