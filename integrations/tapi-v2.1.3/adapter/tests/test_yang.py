"""The YANG codec: RFC 7951 JSON values checked against the v2.1.3 schema.

Every error is the RFC 8040 §7 error a client gets in the response body, so
the tag, the status and the error-path are asserted, not just "it raised".
"""

from __future__ import annotations

from typing import Any

import pytest
from tapi213 import yang
from tapi213.errors import RestconfError
from tapi213.schema import CONTEXT, Node, Schema

SERVICE = (CONTEXT, "tapi-connectivity:connectivity-context", "tapi-connectivity:connectivity-service")
END_POINT = (*SERVICE, "tapi-connectivity:end-point")
SPECTRUM = (
    *END_POINT, "tapi-photonic-media:media-channel-connectivity-service-end-point-spec",
    "tapi-photonic-media:mc-config", "tapi-photonic-media:spectrum",
)
POWER = (
    *END_POINT, "tapi-photonic-media:otsi-connectivity-service-end-point-spec",
    "tapi-photonic-media:otsi-config", "tapi-photonic-media:transmit-power",
    "tapi-photonic-media:total-power",
)


def leaf(s: Schema, *path: str) -> Node:
    return s.node(*path)


def value(s: Schema, node: Node, v: Any) -> Any:
    return yang.leaf_value(s, node.type, v, node.module, "/x")


def refused(fn: Any, *args: Any, **kwargs: Any) -> RestconfError:
    with pytest.raises(RestconfError) as info:
        fn(*args, **kwargs)
    return info.value


# -- leaves ------------------------------------------------------------------------------


class TestUint64:
    def test_is_a_string_in_canonical_form(self, s: Schema) -> None:
        lower = leaf(s, *SPECTRUM, "tapi-photonic-media:lower-frequency")
        assert value(s, lower, "193000000") == "193000000"
        assert value(s, lower, "+0193000000") == "193000000"

    def test_a_json_number_is_the_wrong_encoding(self, s: Schema) -> None:
        lower = leaf(s, *SPECTRUM, "tapi-photonic-media:lower-frequency")
        err = refused(value, s, lower, 193000000)
        assert (err.status, err.tag) == (400, "bad-element")
        assert "RFC 7951" in err.message

    @pytest.mark.parametrize("text", ["-1", "18446744073709551616", "1.5", "abc", ""])
    def test_out_of_range_or_not_a_number(self, s: Schema, text: str) -> None:
        lower = leaf(s, *SPECTRUM, "tapi-photonic-media:lower-frequency")
        err = refused(value, s, lower, text)
        assert (err.status, err.tag) == (400, "invalid-value")


class TestDecimal64:
    def test_canonical_form(self, s: Schema) -> None:
        power = leaf(s, *POWER)
        assert value(s, power, "1.50") == "1.5"
        assert value(s, power, "1") == "1.0"
        assert value(s, power, "-0.0") == "0.0"
        assert value(s, power, "-2.1234567") == "-2.1234567"

    def test_more_fraction_digits_than_the_type(self, s: Schema) -> None:
        err = refused(value, s, leaf(s, *POWER), "1.12345678")
        assert err.tag == "invalid-value"

    def test_a_json_number_is_the_wrong_encoding(self, s: Schema) -> None:
        err = refused(value, s, leaf(s, *POWER), 1.5)
        assert err.tag == "bad-element"


class TestEnumerationAndBoolean:
    def test_enumeration(self, s: Schema) -> None:
        direction = leaf(s, *SERVICE, "tapi-connectivity:connectivity-direction")
        assert value(s, direction, "BIDIRECTIONAL") == "BIDIRECTIONAL"
        assert refused(value, s, direction, "SIDEWAYS").tag == "invalid-value"
        assert refused(value, s, direction, 1).tag == "bad-element"

    def test_boolean_is_a_json_literal(self, s: Schema) -> None:
        exclusive = leaf(s, *SERVICE, "tapi-connectivity:is-exclusive")
        assert value(s, exclusive, True) is True
        assert refused(value, s, exclusive, "true").tag == "bad-element"


class TestIdentityref:
    def qualifier(self, s: Schema) -> Node:
        return leaf(s, *END_POINT, "tapi-connectivity:layer-protocol-qualifier")

    def test_an_identity_of_another_module_is_qualified(self, s: Schema) -> None:
        mc = "tapi-photonic-media:PHOTONIC_LAYER_QUALIFIER_MC"
        assert value(s, self.qualifier(s), mc) == mc

    def test_the_simple_form_names_the_leafs_own_module(self, s: Schema) -> None:
        # RFC 7951 §6.8: the leaf is tapi-connectivity's, the identity
        # tapi-photonic-media's, so the simple form names no identity.
        err = refused(value, s, self.qualifier(s), "PHOTONIC_LAYER_QUALIFIER_MC")
        assert (err.status, err.tag) == (400, "invalid-value")
        assert "tapi-photonic-media:PHOTONIC_LAYER_QUALIFIER_MC" in err.message

    def test_unknown_identity(self, s: Schema) -> None:
        err = refused(value, s, self.qualifier(s), "tapi-photonic-media:PHOTONIC_LAYER_QUALIFIER_XYZ")
        assert err.tag == "invalid-value"

    def test_the_base_itself_is_not_derived_from_it(self, s: Schema) -> None:
        err = refused(value, s, self.qualifier(s), "tapi-common:LAYER_PROTOCOL_QUALIFIER")
        assert err.tag == "invalid-value"


# -- trees ---------------------------------------------------------------------------------


def service(**members: Any) -> dict[str, Any]:
    return {
        "uuid": "s1",
        "end-point": [
            {"local-id": "a", "service-interface-point": {"service-interface-point-uuid": "x"}},
            {"local-id": "z", "service-interface-point": {"service-interface-point-uuid": "y"}},
        ],
        **members,
    }


def body(*entries: dict[str, Any]) -> dict[str, Any]:
    return {CONTEXT: {"tapi-connectivity:connectivity-context": {"connectivity-service": list(entries)}}}


def edit(s: Schema, tree: dict[str, Any]) -> dict[str, Any]:
    return yang.members(s, s.root, tree, "edit", "", top=True)


class TestMembers:
    def test_a_valid_body(self, s: Schema) -> None:
        out = edit(s, body(service(**{"connectivity-direction": "UNIDIRECTIONAL"})))
        entry = out[CONTEXT]["tapi-connectivity:connectivity-context"]["connectivity-service"][0]
        assert entry["connectivity-direction"] == "UNIDIRECTIONAL"

    def test_top_level_members_are_qualified(self, s: Schema) -> None:
        cc = s.node(CONTEXT, "tapi-connectivity:connectivity-context")
        err = refused(
            yang.members, s, cc, {"connectivity-service": [service()]}, "edit",
            f"/{CONTEXT}/tapi-connectivity:connectivity-context", top=True,
        )
        assert err.tag == "malformed-message"
        assert "tapi-connectivity:connectivity-service" in err.message

    def test_a_qualified_name_where_the_module_does_not_change(self, s: Schema) -> None:
        tree = body(service())
        entry = tree[CONTEXT]["tapi-connectivity:connectivity-context"]["connectivity-service"][0]
        entry["tapi-connectivity:service-layer"] = "PHOTONIC_MEDIA"
        err = refused(edit, s, tree)
        assert err.tag == "malformed-message"

    def test_unknown_member(self, s: Schema) -> None:
        err = refused(edit, s, body(service(**{"layer-protocol-name": "PHOTONIC_MEDIA"})))
        assert (err.status, err.tag) == (400, "unknown-element")
        assert err.info == {"bad-element": "layer-protocol-name"}
        assert err.path == (
            f"/{CONTEXT}/tapi-connectivity:connectivity-context/connectivity-service[uuid='s1']"
        )

    def test_a_name_that_is_not_a_member_name(self, s: Schema) -> None:
        tree = body(service())
        entry = tree[CONTEXT]["tapi-connectivity:connectivity-context"]["connectivity-service"][0]
        entry["end-point"][0]["direction:"] = "INPUT"
        err = refused(edit, s, tree)
        assert err.tag == "unknown-element"
        assert err.info == {"bad-element": "direction:"}

    def test_unknown_module(self, s: Schema) -> None:
        err = refused(edit, s, {"acme-optics:context": {}})
        assert err.tag == "unknown-namespace"

    def test_an_import_only_module_has_no_data_nodes(self, s: Schema) -> None:
        tree = {CONTEXT: {"tapi-oam:oam-context": {}}}
        err = refused(edit, s, tree)
        assert err.tag == "unknown-namespace"
        assert "only imported" in err.message

    def test_state_is_checked_then_dropped_from_an_edit(self, s: Schema) -> None:
        out = edit(s, body(service(**{"operational-state": "ENABLED"})))
        entry = out[CONTEXT]["tapi-connectivity:connectivity-context"]["connectivity-service"][0]
        assert "operational-state" not in entry
        err = refused(edit, s, body(service(**{"operational-state": "MAYBE"})))
        assert err.tag == "invalid-value"

    def test_a_state_list_in_an_edit_is_checked_then_dropped(self, s: Schema) -> None:
        # The keys of a state list's entries count, though the list is dropped.
        out = edit(s, body(service(connection=[{"connection-uuid": "c1"}, {"connection-uuid": "c2"}])))
        entry = out[CONTEXT]["tapi-connectivity:connectivity-context"]["connectivity-service"][0]
        assert "connection" not in entry
        twice = service(connection=[{"connection-uuid": "c1"}, {"connection-uuid": "c1"}])
        assert refused(edit, s, body(twice)).app_tag == "data-not-unique"

    def test_a_list_entry_needs_its_keys(self, s: Schema) -> None:
        entry = service()
        del entry["uuid"]
        err = refused(edit, s, body(entry))
        assert err.tag == "missing-element"
        assert err.info == {"bad-element": "uuid"}

    def test_keys_are_unique(self, s: Schema) -> None:
        err = refused(edit, s, body(service(), service()))
        assert (err.tag, err.app_tag) == ("invalid-value", "data-not-unique")

    def test_a_configuration_leaf_list_has_unique_values(self, s: Schema) -> None:
        err = refused(edit, s, body(service(**{"include-link": ["l1", "l1"]})))
        assert err.tag == "invalid-value"

    def test_a_list_is_an_array(self, s: Schema) -> None:
        tree = {CONTEXT: {"tapi-connectivity:connectivity-context": {"connectivity-service": service()}}}
        assert refused(edit, s, tree).tag == "bad-element"


class TestConstraints:
    def test_an_end_point_alone_is_too_few(self, s: Schema) -> None:
        entry = service()
        entry["end-point"] = entry["end-point"][:1]
        context = edit(s, body(entry))[CONTEXT]
        with pytest.raises(RestconfError) as info:
            yang.constraints(s.context, context, f"/{CONTEXT}", config_only=True)
        err = info.value
        assert (err.status, err.tag, err.app_tag) == (400, "operation-failed", "too-few-elements")
        assert err.path is not None and err.path.endswith("connectivity-service[uuid='s1']/end-point")

    def test_state_lists_do_not_count_in_config_only_mode(self, s: Schema) -> None:
        context = edit(s, body(service()))[CONTEXT]
        yang.constraints(s.context, context, f"/{CONTEXT}", config_only=True)


class TestContentFilter:
    def test_config_and_nonconfig(self, s: Schema) -> None:
        svc_node = s.node(*SERVICE)
        entry = service(**{"operational-state": "ENABLED", "administrative-state": "UNLOCKED"})
        config = yang.filter_content(svc_node, [entry], "config")
        assert "operational-state" not in config[0]
        assert config[0]["administrative-state"] == "UNLOCKED"
        state = yang.filter_content(svc_node, [entry], "nonconfig")
        # the state with the key that names its entry (RFC 8040 Appendix B.3.1)
        assert state == [{"uuid": "s1", "operational-state": "ENABLED"}]
        assert yang.filter_content(svc_node, [entry], "all") == [entry]


def test_normalize_ignores_system_order(s: Schema) -> None:
    svc_node = s.node(*SERVICE)
    a = service(**{"include-link": ["l1", "l2"]})
    b = service(**{"include-link": ["l2", "l1"]})
    b["end-point"].reverse()
    assert yang.normalize(svc_node, [a]) == yang.normalize(svc_node, [b])
    assert yang.normalize(svc_node, [a]) != yang.normalize(svc_node, [service()])


def test_canonical_decimal() -> None:
    from decimal import Decimal

    assert yang.canonical_decimal(Decimal("10.000"), 2) == "10.0"
    assert yang.canonical_decimal(Decimal("-0.50"), 2) == "-0.5"
    assert yang.canonical_decimal(Decimal(7), 7) == "7.0"
