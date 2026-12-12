"""ETSI TeraFlowSDN's T-API requests, against the strict v2.1.3 adapter.

TeraFlowSDN's ``transport_api`` device driver (``develop``, at
``src/device/service/drivers/transport_api/``, Apache-2.0) builds
connectivity services three ways:

* ``TapiRequestBuilder.create_tapi_request`` fills ``templates/lsp.json``;
* ``Tools.build_tapi_connectivity`` builds one per optical-slice rule;
* ``Tools.create_connectivity_service``, the older builder.

The request shapes are reproduced below as data. None of the three is valid
v2.1.3, and the adapter implements the standard, so each is refused. These
tests pin every deviation separately, with the error a TFS operator will see,
and check that the standard request carrying the same intent is provisioned.
COMPLIANCE.md § TeraFlowSDN lists the same deviations, with the fix for each.
ETSI merge request !524 makes TFS send the standard form; what its service
handler asks for by default, a width without a band, is in ``test_width.py``.

TFS's discovery, on the other hand, reads standard data and works as is
(``test_tfs_reads_the_sips``).
"""

from __future__ import annotations

import copy
import json
import operator
from typing import Any

import pytest
from support213 import CC, CONTEXT, HEADERS, QUALIFIER_MC, band, error, twin_services

SERVICE = "11111111-2222-4333-8444-555555555555"


def post(adapter: Any, body: dict[str, Any], content_type: str = "application/yang-data+json") -> Any:
    return adapter.post(CC, content=json.dumps(body), headers={**HEADERS, "Content-Type": content_type})


# -- TapiRequestBuilder.create_tapi_request: templates/lsp.json, filled ------------------------


def lsp_request(sip_in: str, sip_out: str, lower: str, upper: str, width_ghz: str) -> dict[str, Any]:
    """``templates/lsp.json`` as ``create_tapi_request`` fills it for a
    unidirectional MC request (its ``resource_data`` keys in comments)."""
    return {"tapi-connectivity:connectivity-service": [{
        "connectivity-direction": "UNIDIRECTIONAL",                       # direction
        "end-point": [
            {
                "direction": "UNIDIRECTIONAL",                            # direction, again
                "layer-protocol-name": "PHOTONIC_MEDIA",                  # layer_protocol_name
                "layer-protocol-qualifier": QUALIFIER_MC,                 # layer_protocol_qualifier
                "local-id": sip_in,                                       # input_sip
                "service-interface-point": {"service-interface-point-uuid": sip_in},
                "tapi-photonic-media:media-channel-connectivity-service-end-point-spec": {
                    "mc-config": {"spectrum": {
                        "lower-frequency": lower,                         # lower_frequency_mhz
                        "upper-frequency": upper,                         # upper_frequency_mhz
                        "frequency-constraint": {
                            "adjustment-granularity": "G_6_25GHZ",        # granularity
                            "grid-type": "FLEX",                          # grid_type
                        },
                    }},
                },
            },
            {
                "direction": "UNIDIRECTIONAL",
                "layer-protocol-name": "PHOTONIC_MEDIA",
                "layer-protocol-qualifier": QUALIFIER_MC,
                "local-id": sip_out,                                      # output_sip
                "service-interface-point": {"service-interface-point-uuid": sip_out},
            },
        ],
        "layer-protocol-name": "PHOTONIC_MEDIA",
        "layer-protocol-qualifier": QUALIFIER_MC,
        "requested-capacity": {"total-size": {"unit": "GHz", "value": width_ghz}},  # bw
        "include-link": [],                                               # link_uuid_path
        "route-objective-function": "10000",                              # the template's
        "uuid": SERVICE,                                                  # uuid
    }]}


def lsp_standard(request: dict[str, Any]) -> dict[str, Any]:
    """The same intent in standard v2.1.3: what the template would need."""
    body = copy.deepcopy(request)
    entry = body["tapi-connectivity:connectivity-service"][0]
    # v2.1.3 names the service's layer service-layer; the qualifier is the end points'.
    entry["service-layer"] = entry.pop("layer-protocol-name")
    entry.pop("layer-protocol-qualifier")
    # route-objective-function is an enumeration; leave it out for none.
    entry.pop("route-objective-function")
    # An end point's direction is a port direction: INPUT, OUTPUT or BIDIRECTIONAL.
    entry["end-point"][0]["direction"] = "INPUT"
    entry["end-point"][1]["direction"] = "OUTPUT"
    # A requested-capacity value is a uint64: a whole number of the unit.
    total = entry["requested-capacity"]["total-size"]
    total["unit"], total["value"] = "MHz", str(int(float(total["value"]) * 1000))
    return body


class TestLspTemplate:
    @pytest.fixture
    def request_(self, sips: dict[str, str]) -> dict[str, Any]:
        lower, upper = band(102, 9)
        return lsp_request(sips["A"], sips["C"], lower, upper, "56.25")

    def test_as_tfs_sends_it(self, adapter: Any, twin: Any, request_: dict[str, Any]) -> None:
        response = post(adapter, request_)
        assert response.status_code == 400
        assert twin_services(twin) == []

    def test_the_standard_equivalent(self, adapter: Any, twin: Any, request_: dict[str, Any]) -> None:
        response = post(adapter, lsp_standard(request_))
        assert response.status_code == 201, response.text
        (lightpath,) = twin_services(twin)
        assert lightpath["uuid"] == SERVICE

    @pytest.mark.parametrize(("deviation", "tag", "bad"), [
        ("service-layer-protocol-name", "unknown-element", "layer-protocol-name"),
        ("service-layer-protocol-qualifier", "unknown-element", "layer-protocol-qualifier"),
        ("end-point-direction", "invalid-value", None),
        ("route-objective-function", "invalid-value", None),
        ("fractional-capacity", "invalid-value", None),
        ("numeric-frequency", "bad-element", "lower-frequency"),
        ("simple-qualifier", "invalid-value", None),
    ])
    def test_each_deviation(
        self, adapter: Any, request_: dict[str, Any], deviation: str, tag: str, bad: str | None,
    ) -> None:
        body = lsp_standard(request_)
        entry = body["tapi-connectivity:connectivity-service"][0]
        spectrum = entry["end-point"][0][
            "tapi-photonic-media:media-channel-connectivity-service-end-point-spec"]["mc-config"]["spectrum"]
        if deviation == "service-layer-protocol-name":
            entry["layer-protocol-name"] = "PHOTONIC_MEDIA"
        elif deviation == "service-layer-protocol-qualifier":
            entry["layer-protocol-qualifier"] = QUALIFIER_MC
        elif deviation == "end-point-direction":
            entry["end-point"][0]["direction"] = "UNIDIRECTIONAL"
        elif deviation == "route-objective-function":
            entry["route-objective-function"] = "10000"
        elif deviation == "fractional-capacity":
            entry["requested-capacity"]["total-size"] = {"unit": "GHz", "value": "56.25"}
        elif deviation == "numeric-frequency":
            spectrum["lower-frequency"] = int(spectrum["lower-frequency"])
        elif deviation == "simple-qualifier":
            entry["end-point"][0]["layer-protocol-qualifier"] = "PHOTONIC_LAYER_QUALIFIER_MC"
        response = post(adapter, body)
        assert response.status_code == 400, response.text
        err = error(response)
        assert err["error-tag"] == tag, err
        if bad is not None:
            assert err["error-info"]["bad-element"] == bad


# -- Tools.build_tapi_connectivity: an optical-slice rule ---------------------------------------


def slice_request(
    sip_in: str, sip_out: str, direction: str, spectrum: tuple[str, str] | None,
) -> dict[str, Any]:
    """``build_tapi_connectivity`` for one rule of a ``rule_set``."""
    layer, qualifier = "PHOTONIC_MEDIA", QUALIFIER_MC
    service: dict[str, Any] = {
        "uuid": SERVICE,
        "connectivity-direction": direction,
        "layer-protocol-name": layer,
        "layer-protocol-qualifier": qualifier,
        "end-point": [],
    }
    if direction == "UNIDIRECTIONAL":
        service["end-point"] = [
            {"layer-protocol-name": layer, "layer-protocol-qualifier": qualifier,
             "service-interface-point": {"service-interface-point-uuid": sip_in},
             "direction:": "INPUT", "local-id": sip_in},
            {"layer-protocol-name": layer, "layer-protocol-qualifier": qualifier,
             "service-interface-point": {"service-interface-point-uuid": sip_out},
             "direction:": "OUTPUT", "local-id": sip_out},
        ]
    else:
        for point in (sip_in, sip_out):
            ep: dict[str, Any] = {
                "layer-protocol-name": layer, "layer-protocol-qualifier": qualifier,
                "service-interface-point": {"service-interface-point-uuid": point},
                "direction:": "BIDIRECTIONAL", "local-id": point,
            }
            if spectrum is not None:
                ep["tapi-photonic-media:media-channel-connectivity-service-end-point-spec"] = {
                    "mc-config": {"spectrum": {
                        "frequency-constraint": {"adjustment-granularity": "G_6_25GHZ", "grid-type": "FLEX"},
                        "lower-frequency": spectrum[0], "upper-frequency": spectrum[1],
                    }},
                }
            service["end-point"].append(ep)
    service["route-objective-function"] = "UNSPECIFIED"  # the rule's default
    return {"tapi-connectivity:connectivity-service": [service]}


def slice_standard(request: dict[str, Any]) -> dict[str, Any]:
    body = copy.deepcopy(request)
    entry = body["tapi-connectivity:connectivity-service"][0]
    entry["service-layer"] = entry.pop("layer-protocol-name")
    entry.pop("layer-protocol-qualifier")
    entry.pop("route-objective-function")  # v2.1.3 has no UNSPECIFIED
    for ep in entry["end-point"]:
        ep["direction"] = ep.pop("direction:")  # the member is named direction
    return body


class TestOpticalSliceRule:
    @pytest.mark.parametrize("direction", ["UNIDIRECTIONAL", "BIDIRECTIONAL"])
    def test_as_tfs_sends_it(self, adapter: Any, sips: dict[str, str], direction: str) -> None:
        response = post(adapter, slice_request(sips["A"], sips["C"], direction, band(102, 9)))
        assert response.status_code == 400
        err = error(response)
        assert err["error-tag"] == "unknown-element"

    def test_the_member_direction_colon(self, adapter: Any, sips: dict[str, str]) -> None:
        body = slice_standard(slice_request(sips["A"], sips["C"], "UNIDIRECTIONAL", None))
        ep = body["tapi-connectivity:connectivity-service"][0]["end-point"][0]
        ep["direction:"] = ep.pop("direction")
        err = error(post(adapter, body))
        assert (err["error-tag"], err["error-info"]["bad-element"]) == ("unknown-element", "direction:")

    def test_unspecified_is_not_a_route_objective(self, adapter: Any, sips: dict[str, str]) -> None:
        body = slice_standard(slice_request(sips["A"], sips["C"], "UNIDIRECTIONAL", None))
        body["tapi-connectivity:connectivity-service"][0]["route-objective-function"] = "UNSPECIFIED"
        assert error(post(adapter, body))["error-tag"] == "invalid-value"

    @pytest.mark.parametrize("direction", ["UNIDIRECTIONAL", "BIDIRECTIONAL"])
    def test_the_standard_equivalent(
        self, adapter: Any, twin: Any, sips: dict[str, str], direction: str,
    ) -> None:
        spectrum = band(102, 9) if direction == "BIDIRECTIONAL" else None
        response = post(adapter, slice_standard(slice_request(sips["A"], sips["C"], direction, spectrum)),
                        content_type="application/json")  # TFS's Content-Type, accepted
        assert response.status_code == 201, response.text
        assert len(twin_services(twin)) == (2 if direction == "BIDIRECTIONAL" else 1)


# -- Tools.create_connectivity_service -------------------------------------------------------------


def legacy_request(sip_in: str, sip_out: str) -> dict[str, Any]:
    return {"tapi-connectivity:connectivity-service": [{
        "uuid": SERVICE,
        "connectivity-constraint": {
            "requested-capacity": {"total-size": {"value": "100", "unit": "GBPS"}},
            "connectivity-direction": "UNIDIRECTIONAL",
        },
        "end-point": [
            {"service-interface-point": {"service-interface-point-uuid": sip_in},
             "layer-protocol-name": "PHOTONIC_MEDIA", "layer-protocol-qualifier": QUALIFIER_MC,
             "local-id": sip_in},
            {"service-interface-point": {"service-interface-point-uuid": sip_out},
             "layer-protocol-name": "PHOTONIC_MEDIA", "layer-protocol-qualifier": QUALIFIER_MC,
             "local-id": sip_out},
        ],
    }]}


class TestLegacyBuilder:
    def test_connectivity_constraint_is_an_rpc_container(self, adapter: Any, sips: dict[str, str]) -> None:
        err = error(post(adapter, legacy_request(sips["A"], sips["C"]), "application/json"))
        assert (err["error-tag"], err["error-info"]["bad-element"]) == (
            "unknown-element", "connectivity-constraint",
        )

    def test_flattened_it_is_standard(self, adapter: Any, twin: Any, sips: dict[str, str]) -> None:
        body = legacy_request(sips["A"], sips["C"])
        entry = body["tapi-connectivity:connectivity-service"][0]
        entry.update(entry.pop("connectivity-constraint"))
        response = post(adapter, body, "application/json")
        assert response.status_code == 201, response.text
        assert len(twin_services(twin)) == 1

    def test_or_sent_as_the_rpc(self, adapter: Any, twin: Any, sips: dict[str, str]) -> None:
        entry = legacy_request(sips["A"], sips["C"])["tapi-connectivity:connectivity-service"][0]
        value = {"end-point": entry["end-point"], "connectivity-constraint": entry["connectivity-constraint"]}
        response = adapter.post(
            "/restconf/operations/tapi-connectivity:create-connectivity-service",
            content=json.dumps({"tapi-connectivity:input": value}), headers=HEADERS,
        )
        assert response.status_code == 200, response.text
        assert len(twin_services(twin)) == 1

    def test_delete_by_tfs_url(self, adapter: Any, twin: Any, sips: dict[str, str]) -> None:
        body = legacy_request(sips["A"], sips["C"])
        entry = body["tapi-connectivity:connectivity-service"][0]
        entry.update(entry.pop("connectivity-constraint"))
        assert post(adapter, body).status_code == 201
        # Tools.delete_connectivity_service's URL
        response = adapter.delete(f"{CC}/connectivity-service={SERVICE}")
        assert response.status_code == 204
        assert twin_services(twin) == []


# -- discovery ---------------------------------------------------------------------------------------


def test_tfs_reads_the_sips(adapter: Any) -> None:
    """``Tools.config_getter`` for RESOURCE_ENDPOINTS, as TFS runs it on
    ``GET {root}/restconf/data/tapi-common:context``."""
    context = adapter.get(CONTEXT).json()
    if "tapi-common:context" in context:
        context = context["tapi-common:context"]
    endpoints = []
    for sip in context["service-interface-point"]:
        layer_protocol_name = sip.get("layer-protocol-name", "?")
        supportable = sip.get("tapi-photonic-media:media-channel-service-interface-point-spec", {})
        supportable = supportable.get("mc-pool", {}).get("supportable-spectrum", [])
        supportable = supportable[0] if len(supportable) == 1 else {}
        grid_type = supportable.get("frequency-constraint", {}).get("grid-type")
        granularity = supportable.get("frequency-constraint", {}).get("adjustment-granularity")
        direction = sip.get("direction", "?")
        endpoint_type = [layer_protocol_name, grid_type, granularity, direction]
        endpoints.append(":".join(filter(lambda i: operator.is_not(i, None), endpoint_type)))
    assert endpoints
    assert set(endpoints) == {"PHOTONIC_MEDIA:FLEX:G_6_25GHZ:BIDIRECTIONAL"}


def test_tfs_basic_auth_with_tokens(twin: Any, sips: dict[str, str]) -> None:
    """TFS's driver authenticates with HTTP Basic (username and password from
    its device settings); with ADAPTER_API_TOKENS set, the password is the token."""
    import base64

    from support213 import adapter_client

    with adapter_client(twin, api_tokens=("tfs-secret",)) as client:
        assert client.get(CONTEXT).status_code == 401
        basic = base64.b64encode(b"admin:tfs-secret").decode()
        assert client.get(CONTEXT, headers={"Authorization": f"Basic {basic}"}).status_code == 200
