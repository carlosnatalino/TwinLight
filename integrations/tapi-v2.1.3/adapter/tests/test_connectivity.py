"""Connectivity services through the adapter, provisioned in a real twin.

Each test drives the adapter with standard v2.1.3 requests and checks both
sides: what a v2.1.3 client reads back, and the lightpaths the twin was
asked for in its own v2.6.0 terms.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from support213 import (
    CC,
    CONTEXT,
    HEADERS,
    MC_SPEC,
    OTSI_SPEC,
    QUALIFIER_MC,
    QUALIFIER_OTSI,
    YANG_JSON,
    Bridge,
    adapter_client,
    assert_valid,
    band,
    end_point,
    error,
    mc_spec,
    services_body,
    twin_services,
    unidirectional,
)
from tapi213 import yang
from tapi213.schema import Schema

S1 = "aaaaaaaa-0000-4000-8000-000000000001"
S2 = "aaaaaaaa-0000-4000-8000-000000000002"
TWIN_OTSIA = "tapi-photonic-media:otsia-connectivity-service-end-point-spec"
TWIN_MCG = "tapi-photonic-media:mcg-connectivity-service-end-point-spec"


def service_path(uuid: str) -> str:
    return f"{CC}/connectivity-service={uuid}"


def create(adapter: Any, entry: dict[str, Any]) -> Any:
    response = adapter.post(CC, content=services_body(entry), headers=HEADERS)
    assert response.status_code == 201, response.text
    return response


def read(adapter: Any, uuid: str, content: str = "all") -> dict[str, Any]:
    response = adapter.get(f"{service_path(uuid)}?content={content}")
    assert response.status_code == 200, response.text
    (entry,) = response.json()["tapi-connectivity:connectivity-service"]
    return dict(entry)


def lpc(twin_service: dict[str, Any]) -> dict[str, Any]:
    """The photonic constraints of a twin lightpath's source end point."""
    source = next(ep for ep in twin_service["end-point"] if ep.get("direction") == "SOURCE")
    (constraint,) = source["layer-protocol-constraint"]
    return dict(constraint)


def same_config(s: Schema, sent: dict[str, Any], read_back: dict[str, Any]) -> bool:
    node = s.node(
        "tapi-common:context", "tapi-connectivity:connectivity-context",
        "tapi-connectivity:connectivity-service",
    )
    canonical = yang.check(s, node, [sent], "edit", "/")
    return bool(yang.normalize(node, canonical) == yang.normalize(node, [read_back]))


class TestCreate:
    def test_a_media_channel(self, adapter: Any, twin: Any, sips: dict[str, str], s: Schema) -> None:
        lower, upper = band(102, 9)  # 56.25 GHz: the twin's DP-QPSK channel and a guard slot
        entry = unidirectional(
            S1, sips["A"], sips["C"],
            name=[{"value-name": "service-name", "value": "A to C"}],
            **{"requested-capacity": {"total-size": {"value": "100", "unit": "GBPS"}},
               "route-objective-function": "MIN_WORK_ROUTE_LATENCY"},
        )
        entry["end-point"][0].update({
            "layer-protocol-name": "PHOTONIC_MEDIA", "layer-protocol-qualifier": QUALIFIER_MC,
            **mc_spec(lower, upper),
        })
        response = create(adapter, entry)
        assert response.headers["location"].endswith(f"/restconf/data/{service_path(S1).split('/data/')[1]}")

        # The client reads back what it configured, as it configured it.
        assert same_config(s, entry, read(adapter, S1, "config"))
        # ... with the service's state.
        full = read(adapter, S1)
        assert_valid(s, service_path(S1), {"tapi-connectivity:connectivity-service": [full]})
        assert full["operational-state"] == "ENABLED"
        assert len(full["connection"]) == 1
        for ep in full["end-point"]:
            assert len(ep["connection-end-point"]) == 1

        # The twin got one lightpath with that media channel, in Hz.
        (lightpath,) = twin_services(twin)
        assert lightpath["uuid"] == S1
        constraint = lpc(lightpath)
        (pac,) = constraint[TWIN_MCG]["mc-spectrum-config-pac"]
        assert pac["spectrum"] == {
            "lower-frequency": f"{lower}000000", "upper-frequency": f"{upper}000000",
        }
        otsi = constraint[TWIN_OTSIA]["otsi-config"][0]
        assert otsi["modulation"]["standard-modulation-technique"] == "MT_DP-QPSK"  # 100G
        assert {"value-name": "service-name", "value": "A to C"} in lightpath["name"]

    def test_an_otsi(self, adapter: Any, twin: Any, sips: dict[str, str], s: Schema) -> None:
        entry = unidirectional(S1, sips["A"], sips["B"])
        entry["end-point"][0].update({
            "layer-protocol-qualifier": QUALIFIER_OTSI,
            OTSI_SPEC: {"otsi-config": {
                "central-frequency": {
                    "central-frequency": "193100000",
                    "frequency-constraint": {"adjustment-granularity": "G_50GHZ", "grid-type": "DWDM"},
                },
                "modulation": "16QAM",
                "transmit-power": {"total-power": "-1.5"},
            }},
        })
        create(adapter, entry)
        assert same_config(s, entry, read(adapter, S1, "config"))
        otsi = lpc(twin_services(twin)[0])[TWIN_OTSIA]["otsi-config"][0]
        assert otsi["modulation"]["standard-modulation-technique"] == "MT_DP-QAM16"
        assert otsi["central-frequency"] == "193100000000000"
        assert float(otsi["channel-output-power"]) == -150  # 0.01 dBm
        # The lightpath's channel, as the CEPs report it
        context = adapter.get(CONTEXT).json()["tapi-common:context"]
        ceps = [
            cep for topo in context["tapi-topology:topology-context"]["topology"]
            for node in topo["node"] for nep in node.get("owned-node-edge-point", [])
            for cep in nep.get("tapi-connectivity:cep-list", {}).get("connection-end-point", [])
        ]
        assert ceps
        terminations = [
            c["tapi-photonic-media:otsi-connection-end-point-spec"]["otsi-termination"]
            for c in ceps if "tapi-photonic-media:otsi-connection-end-point-spec" in c
        ]
        assert any(t.get("selected-modulation") == "16QAM" for t in terminations)

    def test_a_rate_picks_the_least_dense_format_that_carries_it(
        self, adapter: Any, twin: Any, sips: dict[str, str],
    ) -> None:
        create(adapter, unidirectional(
            S1, sips["A"], sips["C"], **{"requested-capacity": {"total-size": {"value": "200", "unit": "GBPS"}}},
        ))
        otsi = lpc(twin_services(twin)[0])[TWIN_OTSIA]["otsi-config"][0]
        assert otsi["modulation"]["standard-modulation-technique"] == "MT_DP-QAM16"

    def test_bidirectional(self, adapter: Any, twin: Any, sips: dict[str, str], s: Schema) -> None:
        entry = {
            "uuid": S1, "connectivity-direction": "BIDIRECTIONAL",
            "end-point": [
                end_point("b", sips["B"], "BIDIRECTIONAL"),
                end_point("c", sips["C"], "BIDIRECTIONAL"),
            ],
        }
        create(adapter, entry)
        lightpaths = twin_services(twin)
        assert len(lightpaths) == 2
        ends = {
            (next(e for e in lp["end-point"] if e["direction"] == "SOURCE")
             ["service-interface-point"]["service-interface-point-uuid"])
            for lp in lightpaths
        }
        assert ends == {sips["B"], sips["C"]}
        # One v2.1.3 service, carried by both lightpaths.
        services = adapter.get(CC).json()["tapi-connectivity:connectivity-context"]["connectivity-service"]
        assert [x["uuid"] for x in services] == [S1]
        full = read(adapter, S1)
        assert full["connectivity-direction"] == "BIDIRECTIONAL"
        assert len(full["connection"]) == 2
        for ep in full["end-point"]:
            assert len(ep["connection-end-point"]) == 2  # one per direction
        assert same_config(s, entry, read(adapter, S1, "config"))

    def test_put_creates(self, adapter: Any, sips: dict[str, str]) -> None:
        entry = unidirectional(S1, sips["A"], sips["C"])
        response = adapter.put(service_path(S1), content=services_body(entry), headers=HEADERS)
        assert response.status_code == 201
        again = adapter.put(service_path(S1), content=services_body(entry), headers=HEADERS)
        assert again.status_code == 204

    def test_the_whole_context_is_valid_with_services(
        self, adapter: Any, sips: dict[str, str], s: Schema,
    ) -> None:
        create(adapter, unidirectional(S1, sips["A"], sips["C"]))
        create(adapter, {
            "uuid": S2, "connectivity-direction": "BIDIRECTIONAL",
            "end-point": [end_point("a", sips["A"], "BIDIRECTIONAL"), end_point("b", sips["B"], "BIDIRECTIONAL")],
        })
        response = adapter.get(CONTEXT)
        assert_valid(s, CONTEXT, response.json())
        cc = response.json()["tapi-common:context"]["tapi-connectivity:connectivity-context"]
        connections = {c["uuid"]: c for c in cc["connection"]}
        for svc in cc["connectivity-service"]:
            for ref in svc["connection"]:
                top = connections[ref["connection-uuid"]]
                # a lightpath's connection holds one cross-connection per node
                assert top["route"][0]["connection-end-point"]
                for lower in top.get("lower-connection", []):
                    assert lower["connection-uuid"] in connections


class TestChange:
    def test_patch(self, adapter: Any, twin: Any, sips: dict[str, str]) -> None:
        create(adapter, unidirectional(S1, sips["A"], sips["C"]))
        patch = {"tapi-connectivity:connectivity-service": [{
            "uuid": S1, "administrative-state": "LOCKED",
            "name": [{"value-name": "service-name", "value": "renamed"}],
        }]}
        response = adapter.patch(service_path(S1), content=json.dumps(patch), headers=HEADERS)
        assert response.status_code == 204, response.text
        entry = read(adapter, S1)
        assert entry["administrative-state"] == "LOCKED"
        assert entry["name"] == [{"value-name": "service-name", "value": "renamed"}]
        (lightpath,) = twin_services(twin)
        assert lightpath["administrative-state"] == "LOCKED"

    def test_a_leaf(self, adapter: Any, sips: dict[str, str]) -> None:
        create(adapter, unidirectional(S1, sips["A"], sips["C"]))
        leaf = f"{service_path(S1)}/administrative-state"
        locked = json.dumps({"tapi-connectivity:administrative-state": "LOCKED"})
        # A plain patch merges into what exists, and creates nothing (RFC 8040
        # §4.6.1): the leaf was not configured.
        assert adapter.patch(leaf, content=locked, headers=HEADERS).status_code == 404
        assert adapter.put(leaf, content=locked, headers=HEADERS).status_code == 201
        assert read(adapter, S1)["administrative-state"] == "LOCKED"
        unlocked = json.dumps({"tapi-connectivity:administrative-state": "UNLOCKED"})
        assert adapter.patch(leaf, content=unlocked, headers=HEADERS).status_code == 204
        assert read(adapter, S1)["administrative-state"] == "UNLOCKED"
        assert adapter.delete(leaf).status_code == 204
        assert "administrative-state" not in read(adapter, S1, "config")

    def test_put_replaces(self, adapter: Any, twin: Any, sips: dict[str, str], s: Schema) -> None:
        create(adapter, unidirectional(S1, sips["A"], sips["C"]))
        replacement = unidirectional(
            S1, sips["A"], sips["C"], **{"requested-capacity": {"total-size": {"value": "200", "unit": "GBPS"}}},
        )
        response = adapter.put(service_path(S1), content=services_body(replacement), headers=HEADERS)
        assert response.status_code == 204, response.text
        assert same_config(s, replacement, read(adapter, S1, "config"))
        otsi = lpc(twin_services(twin)[0])[TWIN_OTSIA]["otsi-config"][0]
        assert otsi["modulation"]["standard-modulation-technique"] == "MT_DP-QAM16"

    def test_a_patch_of_a_missing_service(self, adapter: Any) -> None:
        response = adapter.patch(
            service_path(S1), content=json.dumps({"tapi-connectivity:connectivity-service": [{"uuid": S1}]}),
            headers=HEADERS,
        )
        assert response.status_code == 404


class TestDelete:
    def test_delete(self, adapter: Any, twin: Any, sips: dict[str, str]) -> None:
        create(adapter, unidirectional(S1, sips["A"], sips["C"]))
        assert adapter.delete(service_path(S1)).status_code == 204
        assert twin_services(twin) == []
        assert adapter.get(service_path(S1)).status_code == 404
        assert adapter.delete(service_path(S1)).status_code == 404

    def test_a_bidirectional_service_takes_both_lightpaths(
        self, adapter: Any, twin: Any, sips: dict[str, str],
    ) -> None:
        create(adapter, {
            "uuid": S1, "connectivity-direction": "BIDIRECTIONAL",
            "end-point": [end_point("a", sips["A"], "BIDIRECTIONAL"), end_point("c", sips["C"], "BIDIRECTIONAL")],
        })
        assert len(twin_services(twin)) == 2
        assert adapter.delete(service_path(S1)).status_code == 204
        assert twin_services(twin) == []

    def test_delete_the_connectivity_context(self, adapter: Any, twin: Any, sips: dict[str, str]) -> None:
        create(adapter, unidirectional(S1, sips["A"], sips["C"]))
        create(adapter, unidirectional(S2, sips["C"], sips["A"]))
        assert adapter.delete(CC).status_code == 204
        assert twin_services(twin) == []


class TestRefusals:
    def test_an_existing_uuid(self, adapter: Any, sips: dict[str, str]) -> None:
        create(adapter, unidirectional(S1, sips["A"], sips["C"]))
        response = adapter.post(CC, content=services_body(unidirectional(S1, sips["A"], sips["B"])), headers=HEADERS)
        assert response.status_code == 409
        assert error(response)["error-tag"] == "resource-denied"

    def test_the_twin_refuses_an_off_grid_channel(self, adapter: Any, sips: dict[str, str]) -> None:
        entry = unidirectional(S1, sips["A"], sips["C"])
        entry["end-point"][0].update(mc_spec("193000000", "193050000"))
        response = adapter.post(CC, content=services_body(entry), headers=HEADERS)
        assert response.status_code == 400
        err = error(response)
        assert err["error-tag"] == "invalid-value"
        assert "6.25 GHz grid" in err["error-message"]  # the twin's own words

    def test_the_twin_refuses_an_occupied_channel(self, adapter: Any, sips: dict[str, str]) -> None:
        lower, upper = band(200, 9)
        first = unidirectional(S1, sips["A"], sips["C"])
        first["end-point"][0].update(mc_spec(lower, upper))
        create(adapter, first)
        second = unidirectional(S2, sips["A"], sips["C"])
        second["end-point"][0].update(mc_spec(lower, upper))
        response = adapter.post(CC, content=services_body(second), headers=HEADERS)
        assert response.status_code == 409
        err = error(response)
        assert err["error-tag"] == "resource-denied"
        assert f"occupied by service {S1}" in err["error-message"]  # the twin's RMSA verdict
        assert adapter.get(service_path(S2)).status_code == 404

    @pytest.mark.parametrize(("member", "value"), [
        ("route-objective-function", "MIN_WORK_ROUTE_HOP"),
        ("is-exclusive", False),
        ("service-layer", "ODU"),
        ("diversity-exclusion", [{"connectivity-service-uuid": "x"}]),
        ("max-allowed-hops", {"value": "3"}),
    ])
    def test_what_the_twin_does_not_implement(
        self, adapter: Any, twin: Any, sips: dict[str, str], member: str, value: Any,
    ) -> None:
        entry = unidirectional(S1, sips["A"], sips["C"], **{member: value})
        response = adapter.post(CC, content=services_body(entry), headers=HEADERS)
        assert response.status_code == 501, response.text
        err = error(response)
        assert err["error-tag"] == "operation-not-supported"
        assert err["error-path"].endswith(member)
        assert twin_services(twin) == []

    def test_one_end_point(self, adapter: Any, sips: dict[str, str]) -> None:
        entry = unidirectional(S1, sips["A"], sips["C"])
        entry["end-point"] = entry["end-point"][:1]
        response = adapter.post(CC, content=services_body(entry), headers=HEADERS)
        assert response.status_code == 400
        assert error(response)["error-app-tag"] == "too-few-elements"

    def test_two_inputs(self, adapter: Any, sips: dict[str, str]) -> None:
        entry = unidirectional(S1, sips["A"], sips["C"])
        entry["end-point"][1]["direction"] = "INPUT"
        response = adapter.post(CC, content=services_body(entry), headers=HEADERS)
        assert response.status_code == 400
        assert error(response)["error-tag"] == "invalid-value"

    def test_a_width_that_is_not_the_channels(self, adapter: Any, sips: dict[str, str]) -> None:
        lower, upper = band(102, 9)  # 56.25 GHz
        entry = unidirectional(S1, sips["A"], sips["C"], **{
            "requested-capacity": {"total-size": {"value": "75", "unit": "GHz"}},
        })
        entry["end-point"][0].update(mc_spec(lower, upper))
        response = adapter.post(CC, content=services_body(entry), headers=HEADERS)
        assert response.status_code == 400
        assert "56250 MHz" in error(response)["error-message"]
        entry["requested-capacity"]["total-size"] = {"value": "56250", "unit": "MHz"}
        assert adapter.post(CC, content=services_body(entry), headers=HEADERS).status_code == 201


class TestRouting:
    def test_exclude_node(self, adapter: Any, sips: dict[str, str]) -> None:
        context = adapter.get(CONTEXT).json()["tapi-common:context"]
        (topology,) = context["tapi-topology:topology-context"]["topology"]
        roadm_b = next(
            n["uuid"] for n in topology["node"]
            if any(v["value"] == "roadm B" for v in n.get("name", []))
        )
        create(adapter, unidirectional(S1, sips["A"], sips["C"], **{"exclude-node": [roadm_b]}))
        cc = adapter.get(CC).json()["tapi-connectivity:connectivity-context"]
        nodes = {
            cep["node-uuid"] for conn in cc["connection"] for cep in conn["connection-end-point"]
        }
        assert roadm_b not in nodes


class TestTwinNativeServices:
    """A lightpath created in the twin directly (its own API, the UI, a
    scenario) is a v2.1.3 service too, with its configuration derived."""

    def test_derived(self, adapter: Any, twin: Any, sips: dict[str, str], s: Schema) -> None:
        def ep(local_id: str, sip: str) -> dict[str, Any]:
            return {
                "local-id": local_id,
                "service-interface-point": {"service-interface-point-uuid": sip},
                "layer-protocol-constraint": [{"local-id": "otsi", TWIN_OTSIA: {"otsi-config": [
                    {"local-id": "1", "modulation": {"standard-modulation-technique": "MT_DP-QAM64"}},
                ]}}],
            }

        response = twin.post(
            "/restconf/data/tapi-common:context/tapi-connectivity:connectivity-context",
            json={"tapi-connectivity:connectivity-service": {
                "name": [{"value-name": "service-name", "value": "native"}],
                "end-point": [ep("a", sips["A"]), ep("b", sips["B"])],
            }},
        )
        assert response.status_code == 201, response.text
        uuid = response.json()["tapi-connectivity:connectivity-service"][0]["uuid"]
        entry = read(adapter, uuid)
        assert_valid(s, service_path(uuid), {"tapi-connectivity:connectivity-service": [entry]})
        assert entry["connectivity-direction"] == "UNIDIRECTIONAL"
        assert {"value-name": "service-name", "value": "native"} in entry["name"]
        directions = {e["service-interface-point"]["service-interface-point-uuid"]: e["direction"]
                      for e in entry["end-point"]}
        assert directions == {sips["A"]: "INPUT", sips["B"]: "OUTPUT"}
        # v2.1.3 has no 64QAM: the CEPs report UNDEFINED.
        assert "UNDEFINED" in adapter.get(CONTEXT).text

    def test_the_stash_is_not_a_name(self, adapter: Any, twin: Any, sips: dict[str, str]) -> None:
        create(adapter, unidirectional(S1, sips["A"], sips["C"], name=[{"value-name": "n", "value": "v"}]))
        assert read(adapter, S1)["name"] == [{"value-name": "n", "value": "v"}]
        (lightpath,) = twin_services(twin)
        assert any(n["value-name"] == "tapi-v2.1.3-config" for n in lightpath["name"])


class TestConcurrency:
    def test_a_conflicting_write_in_the_twin_is_retried(self, twin: Any, sips: dict[str, str]) -> None:
        """The twin's datastore changes between the adapter's read and its
        write: the twin refuses the write (412), the adapter reads again and
        succeeds, and nothing is lost."""
        done: list[bool] = []

        def meddle(request: Any) -> None:
            if request.method == "PUT" and not done:
                done.append(True)
                response = twin.post(
                    "/restconf/data/tapi-common:context/tapi-connectivity:connectivity-context",
                    json={"tapi-connectivity:connectivity-service": {
                        "uuid": S2,
                        "end-point": [
                            {"local-id": "b", "service-interface-point": {"service-interface-point-uuid": sips["B"]}},
                            {"local-id": "c", "service-interface-point": {"service-interface-point-uuid": sips["C"]}},
                        ],
                    }},
                )
                assert response.status_code == 201, response.text

        with adapter_client(twin, bridge=Bridge(twin, before=meddle)) as client:
            response = client.post(CC, content=services_body(unidirectional(S1, sips["A"], sips["C"])),
                                   headers=HEADERS)
            assert response.status_code == 201, response.text
            assert done
        assert {lp["uuid"] for lp in twin_services(twin)} == {S1, S2}


def test_the_media_type_of_a_service(adapter: Any, sips: dict[str, str]) -> None:
    create(adapter, unidirectional(S1, sips["A"], sips["C"]))
    response = adapter.get(service_path(S1))
    assert response.headers["content-type"] == YANG_JSON
    assert MC_SPEC not in response.text  # nothing configured, nothing invented
