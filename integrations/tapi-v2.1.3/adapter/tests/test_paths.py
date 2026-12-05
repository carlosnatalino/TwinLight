"""RESTCONF resource identifiers (RFC 8040 §3.5.3) and the data they name."""

from __future__ import annotations

from typing import Any

import pytest
from tapi213 import paths
from tapi213.errors import RestconfError
from tapi213.schema import CONTEXT, Schema

CC_PATH = "tapi-common:context/tapi-connectivity:connectivity-context"


def refused(s: Schema, api_path: str) -> RestconfError:
    with pytest.raises(RestconfError) as info:
        paths.parse(s, api_path)
    return info.value


class TestParse:
    def test_the_datastore(self, s: Schema) -> None:
        assert paths.parse(s, "").is_datastore
        assert paths.parse(s, "/").is_datastore

    def test_a_list_entry(self, s: Schema) -> None:
        target = paths.parse(s, f"{CC_PATH}/connectivity-service=abc")
        node = target.node
        assert node is not None and node.name == "connectivity-service"
        assert target.steps[-1].keys == ("abc",)
        assert not target.whole_list
        assert target.member() == "tapi-connectivity:connectivity-service"
        assert target.instance_identifier() == (
            f"/{CC_PATH}/connectivity-service[uuid='abc']"
        )

    def test_a_whole_list(self, s: Schema) -> None:
        target = paths.parse(s, f"{CC_PATH}/connectivity-service")
        assert target.whole_list

    def test_a_key_is_percent_decoded_after_splitting(self, s: Schema) -> None:
        # %2C is a comma of the value and %2F a slash of it, not separators.
        target = paths.parse(s, f"{CC_PATH}/connectivity-service=a%2Cb%2Fc")
        assert target.steps[-1].keys == ("a,b/c",)

    def test_a_list_with_two_keys(self, s: Schema) -> None:
        api_path = (
            f"{CC_PATH}/connectivity-service=s1/end-point=e1/connection-end-point=t,n,p,c"
        )
        target = paths.parse(s, api_path)
        assert target.steps[-1].keys == ("t", "n", "p", "c")

    def test_the_wrong_number_of_keys(self, s: Schema) -> None:
        err = refused(s, f"{CC_PATH}/connectivity-service=s1/end-point=e1/connection-end-point=t,n")
        assert (err.status, err.tag) == (400, "invalid-value")

    def test_a_list_step_without_keys_has_no_children(self, s: Schema) -> None:
        err = refused(s, f"{CC_PATH}/connectivity-service/uuid")
        assert err.tag == "invalid-value"

    def test_keys_on_a_container(self, s: Schema) -> None:
        err = refused(s, f"{CC_PATH}=x")
        assert err.tag == "invalid-value"

    @pytest.mark.parametrize(("api_path", "meant"), [
        ("context", "tapi-common:context"),  # the top level is qualified
        ("tapi-common:context/connectivity-context", "tapi-connectivity:connectivity-context"),
    ])
    def test_a_simple_name_means_the_parents_module(
        self, s: Schema, api_path: str, meant: str,
    ) -> None:
        err = refused(s, api_path)
        assert (err.status, err.tag) == (400, "unknown-element")
        assert repr(meant) in err.message  # the hint

    def test_a_qualified_name_where_the_module_does_not_change(self, s: Schema) -> None:
        err = refused(s, f"{CC_PATH}/tapi-connectivity:connectivity-service=x")
        assert (err.status, err.tag) == (400, "invalid-value")
        assert "'connectivity-service'" in err.message

    def test_unknown_node(self, s: Schema) -> None:
        err = refused(s, "tapi-common:context/tapi-connectivity:frobnicator")
        assert err.tag == "unknown-element"

    def test_a_module_the_server_does_not_implement(self, s: Schema) -> None:
        assert refused(s, "tapi-common:context/tapi-oam:oam-context").tag == "unknown-namespace"
        assert refused(s, "acme:thing").tag == "unknown-namespace"

    def test_a_typed_key_is_checked(self, s: Schema) -> None:
        # A leaf-list entry: its value is checked against the leaf-list's type.
        target = paths.parse(s, f"{CC_PATH}/connectivity-service=s1/include-link=l1")
        assert target.steps[-1].keys == ("l1",)
        err = refused(s, f"{CC_PATH}/connectivity-service=s1/connectivity-direction=x")
        assert err.tag == "invalid-value"

    def test_an_empty_step(self, s: Schema) -> None:
        assert refused(s, "tapi-common:context//x").tag == "invalid-value"


def test_location_round_trips(s: Schema) -> None:
    api_path = f"{CC_PATH}/connectivity-service=a%2Cb"
    target = paths.parse(s, api_path)
    assert paths.location("/restconf", target) == f"/restconf/data/{api_path}"
    assert paths.parse(s, paths.location("/restconf", target).removeprefix("/restconf/data/")) == target


class TestFind:
    def tree(self) -> dict[str, Any]:
        return {CONTEXT: {
            "uuid": "ctx",
            "tapi-connectivity:connectivity-context": {
                "connectivity-service": [{"uuid": "s1", "name": [{"value-name": "n", "value": "v"}]}],
            },
        }}

    def test_an_entry_and_a_leaf(self, s: Schema) -> None:
        tree = self.tree()
        entry = paths.find(tree, paths.parse(s, f"{CC_PATH}/connectivity-service=s1"))
        assert entry["uuid"] == "s1"
        name = paths.find(tree, paths.parse(s, f"{CC_PATH}/connectivity-service=s1/name=n/value"))
        assert name == "v"

    def test_a_missing_entry(self, s: Schema) -> None:
        with pytest.raises(RestconfError) as info:
            paths.find(self.tree(), paths.parse(s, f"{CC_PATH}/connectivity-service=s2"))
        assert (info.value.status, info.value.tag) == (404, "invalid-value")
        assert info.value.path == f"/{CC_PATH}/connectivity-service[uuid='s2']"

    def test_a_non_presence_container_exists_with_its_parent(self, s: Schema) -> None:
        tree = {CONTEXT: {"uuid": "ctx"}}
        assert paths.find(tree, paths.parse(s, CC_PATH)) == {}
        # ... but what it would hold does not
        with pytest.raises(RestconfError) as info:
            paths.find(tree, paths.parse(s, f"{CC_PATH}/connectivity-service=s1"))
        assert "connectivity-service[uuid='s1']" in info.value.message

    def test_a_presence_container_does_not(self, s: Schema) -> None:
        with pytest.raises(RestconfError):
            paths.find({}, paths.parse(s, CC_PATH))
