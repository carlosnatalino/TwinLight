"""Helpers shared by the adapter's tests (fixtures are in ``conftest.py``).

A module of its own, with a name no other test tree uses, so a test file can
import it whichever directory pytest was started from.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

REPO = Path(__file__).resolve().parents[4]
MESH = REPO / "tests" / "fixtures" / "mesh_network.json"

from tapi213 import paths, yang
from tapi213.schema import Schema

YANG_JSON = "application/yang-data+json"
HEADERS = {"Content-Type": YANG_JSON, "Accept": YANG_JSON}
CONTEXT = "/restconf/data/tapi-common:context"
CC = f"{CONTEXT}/tapi-connectivity:connectivity-context"
PCC = f"{CONTEXT}/tapi-path-computation:path-computation-context"
NC = f"{CONTEXT}/tapi-notification:notification-context"
OPS = "/restconf/operations"
QUALIFIER_MC = "tapi-photonic-media:PHOTONIC_LAYER_QUALIFIER_MC"
QUALIFIER_OTSI = "tapi-photonic-media:PHOTONIC_LAYER_QUALIFIER_OTSi"
MC_SPEC = "tapi-photonic-media:media-channel-connectivity-service-end-point-spec"
OTSI_SPEC = "tapi-photonic-media:otsi-connectivity-service-end-point-spec"

#: The twin's flexible grid: slot edges at 190.696875 THz + n x 6.25 GHz, in MHz.
GRID_ORIGIN_MHZ = 190_696_875
SLOT_MHZ = 6_250


def band(first_slot: int, slots: int) -> tuple[str, str]:
    """A media channel's edges on the twin's grid, in MHz (uint64 strings)."""
    lower = GRID_ORIGIN_MHZ + first_slot * SLOT_MHZ
    return str(lower), str(lower + slots * SLOT_MHZ)


# -- an in-process twin ------------------------------------------------------------------


class Bridge(httpx.AsyncBaseTransport):
    """Carries the adapter's requests to a twin's ``TestClient``.

    The adapter's ``httpx.AsyncClient`` and the twin's app run on different
    event loops; each request crosses over on a worker thread, as it would
    cross a socket. ``before(request)``, if set, runs first, on that thread.
    """

    def __init__(self, client: Any, *, before: Any = None) -> None:
        self.client = client
        self.before = before
        self.requests: list[tuple[str, str]] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        body = await request.aread()
        self.requests.append((request.method, request.url.path))
        if self.before is not None:
            await asyncio.to_thread(self.before, request)
        forwarded = httpx.Request(request.method, request.url, headers=request.headers, content=body)
        response = await asyncio.to_thread(self.client._transport.handle_request, forwarded)
        content = await asyncio.to_thread(response.read)
        return httpx.Response(response.status_code, headers=response.headers, content=content)


def twin_config(tmp_path: Path, backend: str = "gnpy", **sections: Any) -> Any:
    """A TwinConfig over the routing tests' five-ROADM mesh (transceivers at
    A, B and C, routes both ways), with other ``sections`` of it as given;
    skips without the twin or GNPy's data."""
    pytest.importorskip("twinlight.app", reason="the contract tests run against a real twin")
    from twinlight.config import GnpyConfig, TwinConfig
    from twinlight.example_data import find_example_file

    equipment = find_example_file("eqpt_config.json")
    if equipment is None:
        pytest.skip("gnpy is not installed with its example-data equipment library")
    return TwinConfig(
        gnpy=GnpyConfig(topology=MESH, equipment=equipment),
        physics={"backend": backend},
        simulation={"snapshot_dir": str(tmp_path / "snapshots")},
        **sections,
    )


def adapter_client(twin: Any, *, bridge: Bridge | None = None, **settings: Any) -> Any:
    """A TestClient of the adapter, in front of ``twin``."""
    from fastapi.testclient import TestClient
    from tapi213.app import Settings, create_app
    from tapi213.twin import TwinClient

    client = TwinClient("http://testserver", transport=bridge or Bridge(twin), cache_seconds=0)
    return TestClient(create_app(Settings(**{"poll_seconds": 0.05, **settings}), twin=client))


# -- request bodies ---------------------------------------------------------------------------


def end_point(local_id: str, sip: str, direction: str, **extra: Any) -> dict[str, Any]:
    return {
        "local-id": local_id,
        "direction": direction,
        "service-interface-point": {"service-interface-point-uuid": sip},
        **extra,
    }


def mc_spec(lower: str, upper: str) -> dict[str, Any]:
    return {MC_SPEC: {"mc-config": {"spectrum": {
        "lower-frequency": lower, "upper-frequency": upper,
        "frequency-constraint": {"adjustment-granularity": "G_6_25GHZ", "grid-type": "FLEX"},
    }}}}


def unidirectional(uuid: str, src: str, dst: str, **extra: Any) -> dict[str, Any]:
    """A standard v2.1.3 unidirectional connectivity-service entry."""
    return {
        "uuid": uuid,
        "connectivity-direction": "UNIDIRECTIONAL",
        "end-point": [end_point("src", src, "INPUT"), end_point("dst", dst, "OUTPUT")],
        **extra,
    }


def services_body(*entries: dict[str, Any]) -> str:
    return json.dumps({"tapi-connectivity:connectivity-service": list(entries)})


def rpc_input(module: str, value: dict[str, Any]) -> str:
    return json.dumps({f"{module}:input": value})


def twin_services(twin: Any) -> list[dict[str, Any]]:
    """The twin's own (v2.6.0) connectivity services."""
    response = twin.get(
        "/restconf/data/tapi-common:context/tapi-connectivity:connectivity-context",
        headers={"Accept": YANG_JSON},
    )
    assert response.status_code == 200, response.text
    body = response.json()["tapi-connectivity:connectivity-context"]
    return list(body.get("connectivity-service", []))


# -- checks --------------------------------------------------------------------------------------


def assert_valid(s: Schema, path: str, body: dict[str, Any]) -> None:
    """``body``, the answer to a GET of ``path``, conforms to the v2.1.3 YANG:
    every member defined, every value of its type, in RFC 7951's encoding."""
    api_path = path.split("?", 1)[0].removeprefix("/restconf/data").lstrip("/")
    target = paths.parse(s, api_path)
    if target.is_datastore:
        members = {k: v for k, v in body["ietf-restconf:data"].items() if k.startswith("tapi-")}
        yang.members(s, s.root, members, "data", "", top=True)
        return
    assert list(body) == [target.member()], body.keys()
    node = target.node
    assert node is not None
    yang.check(s, node, body[target.member()], "data", target.instance_identifier())


def assert_output_valid(s: Schema, rpc: str, body: dict[str, Any]) -> None:
    """``body``, an RPC's 200 answer, is ``{"<module>:output": …}`` and its
    output conforms to the RPC's YANG output."""
    module = rpc.split(":", 1)[0]
    assert list(body) == [f"{module}:output"], body.keys()
    _input, output = s.rpc(rpc)
    assert output is not None
    yang.check(s, output, body[f"{module}:output"], "data", f"/{rpc}/output")


def error(response: Any) -> dict[str, Any]:
    """The single error of an RFC 8040 §7.1 error body."""
    assert response.headers["content-type"].startswith(YANG_JSON), response.text
    errors = response.json()["ietf-restconf:errors"]["error"]
    assert len(errors) == 1, errors
    return dict(errors[0])
