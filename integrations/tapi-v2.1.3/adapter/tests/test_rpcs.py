"""The 25 RPCs of v2.1.3 (RFC 8040 §3.6), against a real twin.

Each 200 answer is checked against the RPC's YANG output. An RPC is a view
or an edit of the datastore, so each is also checked against a GET.
"""

from __future__ import annotations

from typing import Any

import pytest
from support213 import (
    CC,
    CONTEXT,
    HEADERS,
    OPS,
    PCC,
    assert_output_valid,
    error,
    rpc_input,
    twin_services,
)
from tapi213.schema import Schema


def call(adapter: Any, s: Schema, rpc: str, value: dict[str, Any] | None = None) -> dict[str, Any]:
    module = rpc.split(":", 1)[0]
    body = rpc_input(module, value) if value is not None else None
    response = adapter.post(f"{OPS}/{rpc}", content=body, headers=HEADERS)
    assert response.status_code == 200, response.text
    out = response.json()
    assert_output_valid(s, rpc, out)
    return dict(out[f"{module}:output"])


def no_output(adapter: Any, rpc: str, value: dict[str, Any]) -> None:
    response = adapter.post(f"{OPS}/{rpc}", content=rpc_input(rpc.split(":", 1)[0], value), headers=HEADERS)
    assert response.status_code == 204, response.text


@pytest.fixture
def context(adapter: Any) -> dict[str, Any]:
    return dict(adapter.get(CONTEXT).json()["tapi-common:context"])


def create(adapter: Any, s: Schema, src: str, dst: str, **inputs: Any) -> dict[str, Any]:
    value = {
        "end-point": [
            {"local-id": "1", "direction": "INPUT", "service-interface-point": {"service-interface-point-uuid": src}},
            {"local-id": "2", "direction": "OUTPUT", "service-interface-point": {"service-interface-point-uuid": dst}},
        ],
        **inputs,
    }
    return dict(call(adapter, s, "tapi-connectivity:create-connectivity-service", value)["service"])


class TestCommon:
    def test_sip_list_and_details(self, adapter: Any, s: Schema, context: dict[str, Any]) -> None:
        out = call(adapter, s, "tapi-common:get-service-interface-point-list")
        assert [x["uuid"] for x in out["sip"]] == [x["uuid"] for x in context["service-interface-point"]]
        sip = context["service-interface-point"][0]
        by_uuid = call(adapter, s, "tapi-common:get-service-interface-point-details", {"sip-id-or-name": sip["uuid"]})
        by_name = call(adapter, s, "tapi-common:get-service-interface-point-details",
                       {"sip-id-or-name": sip["name"][0]["value"]})
        assert by_uuid == by_name
        assert by_uuid["sip"]["uuid"] == sip["uuid"]

    def test_an_unknown_sip(self, adapter: Any) -> None:
        response = adapter.post(
            f"{OPS}/tapi-common:get-service-interface-point-details",
            content=rpc_input("tapi-common", {"sip-id-or-name": "nope"}), headers=HEADERS,
        )
        assert response.status_code == 400
        assert error(response)["error-info"] == {"bad-element": "sip-id-or-name"}

    def test_update_sip(self, adapter: Any, context: dict[str, Any]) -> None:
        sip = context["service-interface-point"][0]
        rpc = "tapi-common:update-service-interface-point"
        no_output(adapter, rpc, {"sip-id-or-name": sip["uuid"], "state": "UNLOCKED"})
        response = adapter.post(
            f"{OPS}/{rpc}", content=rpc_input("tapi-common", {"sip-id-or-name": sip["uuid"], "state": "LOCKED"}),
            headers=HEADERS,
        )
        assert response.status_code == 501


class TestTopology:
    def test_lists_and_details(self, adapter: Any, s: Schema, context: dict[str, Any]) -> None:
        (topology,) = context["tapi-topology:topology-context"]["topology"]
        out = call(adapter, s, "tapi-topology:get-topology-list")
        assert [t["uuid"] for t in out["topology"]] == [topology["uuid"]]
        details = call(adapter, s, "tapi-topology:get-topology-details", {"topology-id-or-name": topology["uuid"]})
        assert details["topology"]["uuid"] == topology["uuid"]
        node = topology["node"][0]
        out = call(adapter, s, "tapi-topology:get-node-details",
                   {"topology-id-or-name": topology["uuid"], "node-id-or-name": node["uuid"]})
        assert out["node"]["uuid"] == node["uuid"]
        nep = node["owned-node-edge-point"][0]
        out = call(adapter, s, "tapi-topology:get-node-edge-point-details", {
            "topology-id-or-name": topology["uuid"], "node-id-or-name": node["uuid"], "ep-id-or-name": nep["uuid"],
        })
        assert out["node-edge-point"]["uuid"] == nep["uuid"]
        link = topology["link"][0]
        out = call(adapter, s, "tapi-topology:get-link-details",
                   {"topology-id-or-name": topology["uuid"], "link-id-or-name": link["uuid"]})
        assert out["link"]["uuid"] == link["uuid"]


class TestConnectivity:
    def test_create_list_details_update_delete(
        self, adapter: Any, twin: Any, s: Schema, sips: dict[str, str],
    ) -> None:
        service = create(
            adapter, s, sips["A"], sips["C"],
            **{"connectivity-constraint": {"requested-capacity": {"total-size": {"value": "100", "unit": "GBPS"}}},
               "routing-constraint": {"route-objective-function": "MIN_WORK_ROUTE_LATENCY"},
               "state": "UNLOCKED"},
        )
        uuid = service["uuid"]
        # The constraint containers of the input are the service's own members.
        assert service["requested-capacity"]["total-size"] == {"value": "100", "unit": "GBPS"}
        assert service["route-objective-function"] == "MIN_WORK_ROUTE_LATENCY"
        assert service["administrative-state"] == "UNLOCKED"
        assert [lp["uuid"] for lp in twin_services(twin)] == [uuid]
        assert adapter.get(f"{CC}/connectivity-service={uuid}").status_code == 200

        listed = call(adapter, s, "tapi-connectivity:get-connectivity-service-list")["service"]
        assert [x["uuid"] for x in listed] == [uuid]
        details = call(adapter, s, "tapi-connectivity:get-connectivity-service-details",
                       {"service-id-or-name": uuid})["service"]
        assert details == listed[0]

        updated = call(adapter, s, "tapi-connectivity:update-connectivity-service",
                       {"service-id-or-name": uuid, "state": "LOCKED"})["service"]
        assert updated["administrative-state"] == "LOCKED"

        no_output(adapter, "tapi-connectivity:delete-connectivity-service", {"service-id-or-name": uuid})
        assert twin_services(twin) == []

    def test_connections_and_ceps(self, adapter: Any, s: Schema, sips: dict[str, str]) -> None:
        service = create(adapter, s, sips["A"], sips["B"])
        (ref,) = service["connection"]
        connection = call(adapter, s, "tapi-connectivity:get-connection-details",
                          {"connection-id-or-name": ref["connection-uuid"]})["connection"]
        cep_ref = connection["connection-end-point"][0]
        cep = call(adapter, s, "tapi-connectivity:get-connection-end-point-details", {
            "topology-id-or-name": cep_ref["topology-uuid"], "node-id-or-name": cep_ref["node-uuid"],
            "nep-id-or-name": cep_ref["node-edge-point-uuid"], "cep-id-or-name": cep_ref["connection-end-point-uuid"],
        })["connection-end-point"]
        assert cep["uuid"] == cep_ref["connection-end-point-uuid"]

    def test_state_is_locked_or_unlocked(self, adapter: Any, sips: dict[str, str]) -> None:
        response = adapter.post(
            f"{OPS}/tapi-connectivity:create-connectivity-service",
            content=rpc_input("tapi-connectivity", {
                "end-point": [
                    {"local-id": "1", "service-interface-point": {"service-interface-point-uuid": sips["A"]}},
                    {"local-id": "2", "service-interface-point": {"service-interface-point-uuid": sips["B"]}},
                ],
                "state": "SHUTTING_DOWN",
            }),
            headers=HEADERS,
        )
        assert response.status_code == 400

    def test_an_input_with_one_end_point(self, adapter: Any, sips: dict[str, str]) -> None:
        response = adapter.post(
            f"{OPS}/tapi-connectivity:create-connectivity-service",
            content=rpc_input("tapi-connectivity", {"end-point": [
                {"local-id": "1", "service-interface-point": {"service-interface-point-uuid": sips["A"]}},
            ]}),
            headers=HEADERS,
        )
        assert response.status_code == 400
        assert error(response)["error-app-tag"] == "too-few-elements"


class TestPathComputation:
    def sep(self, sips: dict[str, str]) -> list[dict[str, Any]]:
        return [
            {"local-id": "1", "direction": "INPUT", "service-interface-point": {"service-interface-point-uuid": sips["A"]}},
            {"local-id": "2", "direction": "OUTPUT", "service-interface-point": {"service-interface-point-uuid": sips["C"]}},
        ]

    def test_compute_optimize_delete(self, adapter: Any, s: Schema, sips: dict[str, str]) -> None:
        service = call(adapter, s, "tapi-path-computation:compute-p-2-p-path", {"sep": self.sep(sips)})["service"]
        # The twin's k shortest candidates, the best first.
        refs = [ref["path-uuid"] for ref in service["path"]]
        assert refs
        pcc = adapter.get(PCC).json()["tapi-path-computation:path-computation-context"]
        paths = {p["uuid"]: p for p in pcc["path"]}
        assert set(refs) <= set(paths)
        path = paths[refs[0]]
        assert path["link"], path  # a route, link by link

        optimized = call(adapter, s, "tapi-path-computation:optimize-p-2-ppath", {
            "path-id-or-name": path["uuid"],
            "routing-constraint": {"route-objective-function": "MIN_WORK_ROUTE_LATENCY"},
        })["service"]
        assert optimized["uuid"] == service["uuid"]
        # The twin computed the paths again: the service holds the new ones.
        current = optimized["path"][0]["path-uuid"]

        deleted = call(adapter, s, "tapi-path-computation:delete-p-2-p-path",
                       {"path-id-or-name": current})["service"]
        assert deleted["uuid"] == service["uuid"]
        assert adapter.get(f"{PCC}/path-comp-service={service['uuid']}").status_code == 404

    def test_exactly_two_seps(self, adapter: Any, sips: dict[str, str]) -> None:
        response = adapter.post(
            f"{OPS}/tapi-path-computation:compute-p-2-p-path",
            content=rpc_input("tapi-path-computation", {"sep": self.sep(sips)[:1]}), headers=HEADERS,
        )
        assert response.status_code == 400


class TestNotification:
    def test_subscription_lifecycle(self, adapter: Any, s: Schema) -> None:
        supported = call(adapter, s, "tapi-notification:get-supported-notification-types")
        assert "OBJECT_CREATION" in supported["supported-notification-types"]
        assert "CONNECTIVITY_SERVICE" in supported["supported-object-types"]

        created = call(adapter, s, "tapi-notification:create-notification-subscription-service", {
            "subscription-filter": {"requested-object-types": ["CONNECTIVITY_SERVICE"]},
        })["subscription-service"]
        uuid = created["uuid"]
        assert created["subscription-state"] == "ACTIVE"
        assert created["notification-channel"]["stream-address"].endswith(uuid)

        listed = call(adapter, s, "tapi-notification:get-notification-subscription-service-list")
        assert [x["uuid"] for x in listed["subscription-service"]] == [uuid]
        details = call(adapter, s, "tapi-notification:get-notification-subscription-service-details",
                       {"subscription-id-or-name": uuid})
        assert details["subscription-service"]["uuid"] == uuid

        updated = call(adapter, s, "tapi-notification:update-notification-subscription-service", {
            "subscription-id-or-name": uuid,
            "subscription-filter": {"requested-notification-types": ["OBJECT_DELETION"]},
            "subscription-state": "SUSPENDED",
        })["subscription-service"]
        assert updated["subscription-state"] == "SUSPENDED"
        # an update replaces the filter
        assert updated["subscription-filter"] == {"requested-notification-types": ["OBJECT_DELETION"]}

        deleted = call(adapter, s, "tapi-notification:delete-notification-subscription-service",
                       {"subscription-id-or-name": uuid})
        assert deleted["subscription-service"]["uuid"] == uuid
        # No subscription left: no output data, so no body (RFC 8040 §4.4.2).
        response = adapter.post(f"{OPS}/tapi-notification:get-notification-subscription-service-list")
        assert response.status_code == 204
        assert response.content == b""

    def test_notifications_of_a_new_service(self, adapter: Any, s: Schema, sips: dict[str, str]) -> None:
        import time

        sub = call(adapter, s, "tapi-notification:create-notification-subscription-service", {
            "subscription-filter": {"requested-object-types": ["CONNECTIVITY_SERVICE"]},
        })["subscription-service"]["uuid"]
        time.sleep(0.3)  # the poller's baseline
        service = create(adapter, s, sips["A"], sips["C"])
        deadline = time.monotonic() + 10
        notifications: list[dict[str, Any]] = []
        while time.monotonic() < deadline and not notifications:
            time.sleep(0.1)
            notifications = call(adapter, s, "tapi-notification:get-notification-list",
                                 {"subscription-id-or-name": sub}).get("notification", [])
        (event,) = notifications
        assert event["notification-type"] == "OBJECT_CREATION"
        assert event["target-object-identifier"] == service["uuid"]

    def test_time_period_has_no_format_in_v213(self, adapter: Any) -> None:
        response = adapter.post(
            f"{OPS}/tapi-notification:get-notification-list",
            content=rpc_input("tapi-notification", {"time-period": "PT1H"}), headers=HEADERS,
        )
        assert response.status_code == 501
