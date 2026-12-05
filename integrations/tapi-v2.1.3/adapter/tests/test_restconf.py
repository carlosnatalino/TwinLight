"""RFC 8040 behaviour of the adapter, in front of a real twin.

The resources, methods, media types, query parameters, entity-tags and error
bodies a RESTCONF client relies on. Every 2xx body is checked against the
v2.1.3 YANG.
"""

from __future__ import annotations

import base64
import json
from typing import Any

import httpx
import pytest
from support213 import (
    CC,
    CONTEXT,
    HEADERS,
    OPS,
    YANG_JSON,
    Bridge,
    adapter_client,
    assert_valid,
    error,
    services_body,
    unidirectional,
)
from tapi213.schema import Schema


class TestDiscovery:
    def test_host_meta(self, adapter: Any) -> None:
        response = adapter.get("/.well-known/host-meta")
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("application/xrd+xml")
        assert '<Link rel="restconf" href="/restconf"/>' in response.text

    def test_the_api_resource(self, adapter: Any) -> None:
        response = adapter.get("/restconf", headers={"Accept": YANG_JSON})
        assert response.status_code == 200
        assert response.json() == {"ietf-restconf:restconf": {
            "data": {}, "operations": {}, "yang-library-version": "2019-01-04",
        }}
        version = adapter.get("/restconf/yang-library-version")
        assert version.json() == {"ietf-restconf:yang-library-version": "2019-01-04"}

    def test_operations(self, adapter: Any, s: Schema) -> None:
        body = adapter.get(OPS).json()["ietf-restconf:operations"]
        assert set(body) == set(s.rpc_names)
        assert all(v == [None] for v in body.values())

    def test_the_yang_library(self, adapter: Any, s: Schema) -> None:
        library = adapter.get("/restconf/data/ietf-yang-library:yang-library").json()
        (module_set,) = library["ietf-yang-library:yang-library"]["module-set"]
        implemented = {m["name"]: m["revision"] for m in module_set["module"]}
        for name, info in s.modules.items():
            if info["implemented"]:
                assert implemented[name] == info["revision"]
        legacy = adapter.get("/restconf/data/ietf-yang-library:modules-state").json()
        assert legacy["ietf-yang-library:modules-state"]["module-set-id"] == (
            library["ietf-yang-library:yang-library"]["content-id"]
        )

    def test_restconf_state_names_the_defaults_mode(self, adapter: Any) -> None:
        state = adapter.get("/restconf/data/ietf-restconf-monitoring:restconf-state").json()
        capabilities = state["ietf-restconf-monitoring:restconf-state"]["capabilities"]["capability"]
        assert "urn:ietf:params:restconf:capability:defaults:1.0?basic-mode=explicit" in capabilities

    def test_health(self, adapter: Any) -> None:
        body = adapter.get("/health").json()
        assert body["status"] == "ok"
        assert body["twin-reachable"] is True


class TestReads:
    def test_the_datastore(self, adapter: Any, s: Schema) -> None:
        response = adapter.get("/restconf/data")
        assert response.status_code == 200
        body = response.json()
        assert {"tapi-common:context", "ietf-yang-library:yang-library"} <= set(body["ietf-restconf:data"])
        assert_valid(s, "/restconf/data", body)

    def test_the_context(self, adapter: Any, s: Schema) -> None:
        response = adapter.get(CONTEXT)
        assert response.status_code == 200
        assert response.headers["content-type"] == YANG_JSON
        assert_valid(s, CONTEXT, response.json())
        context = response.json()["tapi-common:context"]
        assert context["service-interface-point"]
        topology = context["tapi-topology:topology-context"]["topology"]
        assert topology and topology[0]["node"] and topology[0]["link"]

    def test_content_config_has_no_state(self, adapter: Any, s: Schema) -> None:
        response = adapter.get(f"{CONTEXT}?content=config")
        assert response.status_code == 200
        assert_valid(s, CONTEXT, response.json())
        text = response.text
        assert "operational-state" not in text
        assert "tapi-topology:topology-context" not in text  # config false, all of it

    def test_content_nonconfig_keeps_the_keys(self, adapter: Any) -> None:
        body = adapter.get(f"{CONTEXT}?content=nonconfig").json()["tapi-common:context"]
        sip = body["service-interface-point"][0]
        assert "uuid" in sip and "operational-state" in sip
        assert "name" not in sip  # configuration

    def test_an_empty_non_presence_container(self, adapter: Any) -> None:
        response = adapter.get(CC)
        assert response.status_code == 200
        assert response.json() == {"tapi-connectivity:connectivity-context": {}}

    def test_a_missing_entry(self, adapter: Any) -> None:
        response = adapter.get(f"{CC}/connectivity-service=nope")
        assert response.status_code == 404
        err = error(response)
        assert (err["error-tag"], err["error-type"]) == ("invalid-value", "application")
        assert err["error-path"] == (
            "/tapi-common:context/tapi-connectivity:connectivity-context/connectivity-service[uuid='nope']"
        )

    def test_a_list_without_entries(self, adapter: Any) -> None:
        response = adapter.get(f"{CC}/connectivity-service")
        assert response.status_code == 404
        assert "no entries" in error(response)["error-message"]

    def test_a_leaf(self, adapter: Any, s: Schema) -> None:
        sip = adapter.get(CONTEXT).json()["tapi-common:context"]["service-interface-point"][0]
        path = f"{CONTEXT}/service-interface-point={sip['uuid']}/operational-state"
        response = adapter.get(path)
        assert response.json() == {"tapi-common:operational-state": sip["operational-state"]}
        assert_valid(s, path, response.json())

    def test_head(self, adapter: Any) -> None:
        get = adapter.get(CONTEXT)
        head = adapter.head(CONTEXT)
        assert head.status_code == 200
        assert head.content == b""
        assert head.headers["etag"] == get.headers["etag"]
        assert int(head.headers["content-length"]) == len(get.content)


class TestRequestChecks:
    @pytest.mark.parametrize("query", ["depth=1", "fields=uuid", "filter=x", "with-defaults=report-all"])
    def test_query_parameters_this_server_does_not_support(self, adapter: Any, query: str) -> None:
        response = adapter.get(f"{CONTEXT}?{query}")
        assert response.status_code == 400
        err = error(response)
        assert (err["error-type"], err["error-tag"]) == ("protocol", "invalid-value")

    def test_a_bad_content_value(self, adapter: Any) -> None:
        assert adapter.get(f"{CONTEXT}?content=everything").status_code == 400
        assert adapter.get(f"{CONTEXT}?content=config&content=all").status_code == 400

    def test_content_is_for_reads(self, adapter: Any, sips: dict[str, str]) -> None:
        body = services_body(unidirectional("s1", sips["A"], sips["C"]))
        response = adapter.post(f"{CC}?content=config", content=body, headers=HEADERS)
        assert response.status_code == 400

    def test_not_acceptable(self, adapter: Any) -> None:
        response = adapter.get(CONTEXT, headers={"Accept": "application/yang-data+xml"})
        assert response.status_code == 406
        assert adapter.get(CONTEXT, headers={"Accept": "application/json"}).status_code == 200
        assert adapter.get(CONTEXT, headers={"Accept": "*/*"}).status_code == 200

    def test_unsupported_media_type(self, adapter: Any) -> None:
        response = adapter.post(CC, content="{}", headers={"Content-Type": "text/plain"})
        assert response.status_code == 415
        patch = adapter.patch(CC, content="{}", headers={"Content-Type": "application/yang-patch+json"})
        assert patch.status_code == 415
        assert "RFC 8072" in error(patch)["error-message"]

    def test_a_body_that_is_not_json(self, adapter: Any) -> None:
        response = adapter.post(CC, content="{", headers=HEADERS)
        assert response.status_code == 400
        err = error(response)
        assert (err["error-type"], err["error-tag"]) == ("rpc", "malformed-message")

    def test_a_member_twice(self, adapter: Any) -> None:
        body = '{"tapi-connectivity:connectivity-service": [], "tapi-connectivity:connectivity-service": []}'
        response = adapter.post(CC, content=body, headers=HEADERS)
        assert error(response)["error-tag"] == "malformed-message"

    def test_a_write_without_a_body(self, adapter: Any) -> None:
        assert adapter.post(CC, headers=HEADERS).status_code == 400

    def test_an_unknown_node(self, adapter: Any) -> None:
        response = adapter.get(f"{CONTEXT}/tapi-connectivity:frobnicator")
        assert response.status_code == 400
        assert error(response)["error-tag"] == "unknown-element"


class TestMethods:
    def test_options(self, adapter: Any) -> None:
        response = adapter.options(CC)
        assert response.status_code == 200
        assert response.headers["allow"] == "GET, HEAD, OPTIONS, POST, PUT, PATCH, DELETE"
        assert response.headers["accept-patch"] == YANG_JSON
        state = adapter.options(f"{CC}/connection")
        assert state.headers["allow"] == "GET, HEAD, OPTIONS"
        assert adapter.options("/restconf/data").headers["allow"] == "GET, HEAD, OPTIONS, POST, PUT, PATCH"

    def test_state_is_read_only(self, adapter: Any) -> None:
        topology = adapter.get(CONTEXT).json()["tapi-common:context"]["tapi-topology:topology-context"]
        uuid = topology["topology"][0]["uuid"]
        path = f"{CONTEXT}/tapi-topology:topology-context/topology={uuid}"
        response = adapter.put(path, content=json.dumps(
            {"tapi-topology:topology": [{"uuid": uuid}]},
        ), headers=HEADERS)
        assert response.status_code == 405
        assert error(response)["error-tag"] == "operation-not-supported"
        assert response.headers["allow"] == "GET, HEAD, OPTIONS"

    def test_a_container_of_state_only_takes_its_state_back(self, adapter: Any) -> None:
        # topology-context is configuration, but all it holds is state: a
        # body with that state is accepted, and the state ignored (it is the
        # server's to report).
        path = f"{CONTEXT}/tapi-topology:topology-context"
        body = adapter.get(path).content
        assert adapter.put(path, content=body, headers=HEADERS).status_code == 204
        assert adapter.put(path, content=b'{"tapi-topology:topology-context": {}}',
                           headers=HEADERS).status_code == 204
        assert adapter.get(path).content == body

    def test_a_whole_list_is_not_replaced(self, adapter: Any) -> None:
        response = adapter.put(f"{CC}/connectivity-service", content=services_body(), headers=HEADERS)
        assert response.status_code == 405

    def test_the_ietf_modules_are_state(self, adapter: Any) -> None:
        response = adapter.delete("/restconf/data/ietf-yang-library:yang-library")
        assert response.status_code == 405

    def test_the_context_cannot_be_deleted(self, adapter: Any) -> None:
        response = adapter.delete(CONTEXT)
        assert response.status_code == 403
        assert error(response)["error-tag"] == "access-denied"

    def test_sips_are_the_twins(self, adapter: Any) -> None:
        sip = adapter.get(CONTEXT).json()["tapi-common:context"]["service-interface-point"][0]
        delete = adapter.delete(f"{CONTEXT}/service-interface-point={sip['uuid']}")
        assert delete.status_code == 403
        new = {"tapi-common:service-interface-point": [{"uuid": "new-sip"}]}
        post = adapter.post(CONTEXT, content=json.dumps(new), headers=HEADERS)
        assert post.status_code == 403

    def test_reading_and_writing_back_changes_nothing(self, adapter: Any, bridge: Bridge) -> None:
        config = adapter.get("/restconf/data?content=config")
        assert config.status_code == 200
        bridge.requests.clear()
        put = adapter.put("/restconf/data", content=config.content, headers=HEADERS)
        assert put.status_code == 204, put.text
        assert ("PUT", "/restconf/data/tapi-common:context") not in bridge.requests


class TestEntityTags:
    def test_a_read_has_validators(self, adapter: Any) -> None:
        response = adapter.get(CONTEXT)
        assert response.headers["etag"].startswith('"')
        assert response.headers["last-modified"].endswith("GMT")
        config = adapter.get(f"{CONTEXT}?content=config")
        assert config.headers["etag"] != response.headers["etag"]

    def test_if_none_match(self, adapter: Any) -> None:
        tag = adapter.get(CONTEXT).headers["etag"]
        response = adapter.get(CONTEXT, headers={"If-None-Match": tag})
        assert response.status_code == 304
        assert response.headers["etag"] == tag
        assert adapter.get(CONTEXT, headers={"If-None-Match": '"other"'}).status_code == 200

    def test_if_modified_since(self, adapter: Any) -> None:
        modified = adapter.get(CONTEXT).headers["last-modified"]
        assert adapter.get(CONTEXT, headers={"If-Modified-Since": modified}).status_code == 304

    def test_a_write_with_a_stale_tag(self, adapter: Any, sips: dict[str, str]) -> None:
        body = services_body(unidirectional("s1", sips["A"], sips["C"]))
        response = adapter.post(CC, content=body, headers={**HEADERS, "If-Match": '"stale"'})
        assert response.status_code == 412
        assert error(response)["error-tag"] == "operation-failed"
        assert adapter.get(f"{CC}/connectivity-service=s1").status_code == 404

    @pytest.mark.parametrize("query", ["", "?content=config"])
    def test_a_write_with_the_current_tag(self, adapter: Any, sips: dict[str, str], query: str) -> None:
        # Either validator names the current datastore (RFC 8040 §3.4.1.1).
        tag = adapter.get(f"{CONTEXT}{query}").headers["etag"]
        body = services_body(unidirectional("s1", sips["A"], sips["C"]))
        response = adapter.post(CC, content=body, headers={**HEADERS, "If-Match": tag})
        assert response.status_code == 201, response.text
        after = adapter.get(f"{CONTEXT}{query}").headers["etag"]
        assert after != tag

    def test_if_none_match_star_on_create(self, adapter: Any, sips: dict[str, str]) -> None:
        path = f"{CC}/connectivity-service=s1"
        body = services_body(unidirectional("s1", sips["A"], sips["C"]))
        assert adapter.put(path, content=body, headers={**HEADERS, "If-None-Match": "*"}).status_code == 201
        again = adapter.put(path, content=body, headers={**HEADERS, "If-None-Match": "*"})
        assert again.status_code == 412


class TestErrors:
    def test_the_twin_is_down(self) -> None:
        from fastapi.testclient import TestClient
        from tapi213.app import Settings, create_app
        from tapi213.twin import TwinClient

        def refuse(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("connection refused", request=request)

        twin = TwinClient("http://twin:8080", transport=httpx.MockTransport(refuse), cache_seconds=0)
        with TestClient(create_app(Settings(), twin=twin)) as client:
            response = client.get(CONTEXT)
            assert response.status_code == 502
            err = error(response)
            assert err["error-tag"] == "operation-failed"
            health = client.get("/health").json()
            assert (health["status"], health["twin-reachable"]) == ("degraded", False)

    def test_the_twin_refuses_the_adapters_credentials(self) -> None:
        from fastapi.testclient import TestClient
        from tapi213.app import Settings, create_app
        from tapi213.twin import TwinClient

        def unauthorized(request: httpx.Request) -> httpx.Response:
            return httpx.Response(401, json={"detail": "no"})

        twin = TwinClient("http://twin:8080", "bad-token", transport=httpx.MockTransport(unauthorized))
        with TestClient(create_app(Settings(), twin=twin)) as client:
            response = client.get(CONTEXT)
            assert response.status_code == 502
            assert "bad-token" not in response.text


class TestAuthentication:
    TOKEN = "s3cret-adapter-token"

    @pytest.fixture
    def guarded(self, twin: Any) -> Any:
        with adapter_client(twin, api_tokens=(self.TOKEN,)) as client:
            yield client

    def test_off_by_default(self, adapter: Any) -> None:
        assert adapter.get(CONTEXT).status_code == 200

    def test_a_request_without_credentials(self, guarded: Any) -> None:
        response = guarded.get(CONTEXT)
        assert response.status_code == 401
        assert error(response)["error-tag"] == "access-denied"
        assert "Bearer" in response.headers["www-authenticate"]
        assert guarded.get(CONTEXT, headers={"Authorization": "Bearer wrong"}).status_code == 401

    def test_bearer_and_basic(self, guarded: Any) -> None:
        assert guarded.get(CONTEXT, headers={"Authorization": f"Bearer {self.TOKEN}"}).status_code == 200
        basic = base64.b64encode(f"tfs:{self.TOKEN}".encode()).decode()
        assert guarded.get(CONTEXT, headers={"Authorization": f"Basic {basic}"}).status_code == 200

    def test_health_is_open(self, guarded: Any) -> None:
        assert guarded.get("/health").status_code == 200


class TestOperationResources:
    def test_an_operation_is_invoked_with_post(self, adapter: Any) -> None:
        response = adapter.get(f"{OPS}/tapi-common:get-service-interface-point-list")
        assert response.status_code == 405
        assert response.headers["allow"] == "OPTIONS, POST"

    def test_an_unknown_operation(self, adapter: Any) -> None:
        assert adapter.post(f"{OPS}/tapi-common:frobnicate", headers=HEADERS).status_code == 404

    def test_the_body_is_the_input(self, adapter: Any) -> None:
        response = adapter.post(
            f"{OPS}/tapi-topology:get-topology-details",
            content=json.dumps({"topology-id-or-name": "x"}), headers=HEADERS,
        )
        assert response.status_code == 400
        assert "input" in error(response)["error-message"]

    def test_the_input_is_checked(self, adapter: Any) -> None:
        response = adapter.post(
            f"{OPS}/tapi-topology:get-topology-details",
            content=json.dumps({"tapi-topology:input": {"topology-id": "x"}}), headers=HEADERS,
        )
        assert response.status_code == 400
        err = error(response)
        assert err["error-tag"] == "unknown-element"
        assert err["error-path"] == "/tapi-topology:get-topology-details/input"
