"""The compiled T-API v2.1.3 schema the adapter validates against.

``tapi213/schema/tapi-v2.1.3.json`` is generated from ONF's published YANG
by ``tools/gen_schema.py`` (pyang). These tests pin the facts of v2.1.3 the
adapter relies on, so a regenerated schema that lost one fails here rather
than in a client.
"""

from __future__ import annotations

from tapi213.schema import CONTEXT, Schema

IMPLEMENTED = {
    "tapi-common": "2020-04-23",
    "tapi-connectivity": "2020-06-16",
    "tapi-topology": "2020-04-23",
    "tapi-path-computation": "2020-04-23",
    "tapi-notification": "2020-06-16",
    "tapi-photonic-media": "2020-06-16",
}


def test_release_and_modules(s: Schema) -> None:
    assert s.release == "v2.1.3"
    for module, revision in IMPLEMENTED.items():
        assert s.modules[module]["revision"] == revision, module
        assert s.implemented(module)


def test_the_context_is_the_one_top_level_data_node(s: Schema) -> None:
    assert list(s.root.children) == [CONTEXT]
    context = s.context
    assert context.kind == "container"
    assert context.presence


def test_twenty_five_rpcs(s: Schema) -> None:
    names = set(s.rpc_names)
    assert len(names) == 25
    assert {
        "tapi-connectivity:create-connectivity-service",
        "tapi-path-computation:compute-p-2-p-path",
        # v2.1.3's own spelling of the optimisation RPC
        "tapi-path-computation:optimize-p-2-ppath",
        "tapi-notification:get-notification-list",
        "tapi-common:update-service-interface-point",
    } <= names


def test_connectivity_service_shape(s: Schema) -> None:
    service = s.node(
        CONTEXT, "tapi-connectivity:connectivity-context", "tapi-connectivity:connectivity-service",
    )
    assert service.kind == "list"
    assert service.keys == ["uuid"]
    # The constraints are flat members of the entry, not containers (they are
    # containers only in the RPCs' input).
    for member in (
        "connectivity-direction", "requested-capacity", "service-layer", "service-type",
        "route-objective-function", "include-link", "coroute-inclusion",
    ):
        assert service.child(member) is not None, member
    assert service.child("connectivity-constraint") is None
    assert service.child("layer-protocol-name") is None
    end_point = service.child("end-point")
    assert end_point is not None
    assert end_point.min_elements == 2
    assert end_point.keys == ["local-id"]
    assert end_point.child("direction") is not None


def test_photonic_augments_are_where_v213_puts_them(s: Schema) -> None:
    sip = s.node(CONTEXT, "tapi-common:service-interface-point")
    assert sip.child("tapi-photonic-media:media-channel-service-interface-point-spec") is not None
    assert sip.child("tapi-photonic-media:otsi-service-interface-point-spec") is not None
    end_point = s.node(
        CONTEXT, "tapi-connectivity:connectivity-context", "tapi-connectivity:connectivity-service",
        "tapi-connectivity:end-point",
    )
    for spec in ("otsi", "otsia", "media-channel", "mca"):
        assert end_point.child(f"tapi-photonic-media:{spec}-connectivity-service-end-point-spec"), spec


def test_frequencies_are_uint64_and_power_decimal64(s: Schema) -> None:
    spectrum = s.node(
        CONTEXT, "tapi-connectivity:connectivity-context", "tapi-connectivity:connectivity-service",
        "tapi-connectivity:end-point",
        "tapi-photonic-media:media-channel-connectivity-service-end-point-spec",
        "tapi-photonic-media:mc-config", "tapi-photonic-media:spectrum",
    )
    lower = spectrum.child("lower-frequency")
    assert lower is not None
    assert lower.type["b"] == "uint64"
    otsi = s.node(
        CONTEXT, "tapi-connectivity:connectivity-context", "tapi-connectivity:connectivity-service",
        "tapi-connectivity:end-point",
        "tapi-photonic-media:otsi-connectivity-service-end-point-spec",
        "tapi-photonic-media:otsi-config", "tapi-photonic-media:transmit-power",
        "tapi-photonic-media:total-power",
    )
    assert otsi.type["b"] == "decimal64"
    assert int(otsi.type["fd"]) == 7


def test_identities(s: Schema) -> None:
    qualifiers = s.derived("tapi-common:LAYER_PROTOCOL_QUALIFIER")
    assert "tapi-photonic-media:PHOTONIC_LAYER_QUALIFIER_MC" in qualifiers
    assert "tapi-photonic-media:PHOTONIC_LAYER_QUALIFIER_OTSi" in qualifiers
    assert s.derived_from(
        "tapi-photonic-media:PHOTONIC_LAYER_QUALIFIER_NMC", "tapi-common:LAYER_PROTOCOL_QUALIFIER",
    )


def test_member_names_qualify_where_the_module_changes(s: Schema) -> None:
    context = s.context
    cc = context.child("tapi-connectivity:connectivity-context")
    assert cc is not None
    assert context.member(cc) == "tapi-connectivity:connectivity-context"
    service = cc.child("connectivity-service")
    assert service is not None
    assert cc.member(service) == "connectivity-service"
    # the same module: the simple name, only
    assert cc.child("tapi-connectivity:connectivity-service") is service
    assert s.root.member(context) == CONTEXT
