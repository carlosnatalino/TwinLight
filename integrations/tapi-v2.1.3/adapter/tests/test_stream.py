"""A subscription's event stream (RFC 8040 §6.3/§6.4, ``text/event-stream``).

A stream never ends on its own, and a TestClient waits for the end of a
response, so the adapter is served here by uvicorn on a loopback port; the
twin stays in-process behind it.
"""

from __future__ import annotations

import json
import socket
import threading
import time
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from support213 import CC, HEADERS, OPS, Bridge, rpc_input, services_body, unidirectional

uvicorn = pytest.importorskip("uvicorn")


@pytest.fixture
def served(twin: Any) -> Iterator[str]:
    from tapi213.app import Settings, create_app
    from tapi213.twin import TwinClient

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    client = TwinClient("http://testserver", transport=Bridge(twin), cache_seconds=0)
    app = create_app(Settings(poll_seconds=0.05), twin=client)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        assert time.monotonic() < deadline, "uvicorn did not start"
        time.sleep(0.02)
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=10)


def test_a_new_service_is_streamed(served: str) -> None:
    with httpx.Client(base_url=served, timeout=10) as client:
        context = client.get("/restconf/data/tapi-common:context").json()["tapi-common:context"]
        sips = {
            n["value"].removeprefix("trx "): sip["uuid"]
            for sip in context["service-interface-point"] for n in sip.get("name", [])
        }
        created = client.post(f"{OPS}/tapi-notification:create-notification-subscription-service",
                              content=rpc_input("tapi-notification", {"subscription-filter": {
                                  "requested-object-types": ["CONNECTIVITY_SERVICE"],
                              }}), headers=HEADERS)
        assert created.status_code == 200, created.text
        subscription = created.json()["tapi-notification:output"]["subscription-service"]
        address = subscription["notification-channel"]["stream-address"]

        # The stream is listed where RFC 8040 §9.3 says a client finds it.
        state = client.get("/restconf/data/ietf-restconf-monitoring:restconf-state").json()
        (stream,) = state["ietf-restconf-monitoring:restconf-state"]["streams"]["stream"]
        assert stream["access"][0]["location"] == f"{served}{address}"

        time.sleep(0.3)  # the poller's baseline, before the change
        events: list[dict[str, Any]] = []
        with client.stream("GET", address, headers={"Accept": "text/event-stream"}) as response:
            assert response.status_code == 200
            assert response.headers["content-type"].startswith("text/event-stream")
            posted = client.post(CC, content=services_body(unidirectional("svc-1", sips["A"], sips["C"])),
                                 headers=HEADERS)
            assert posted.status_code == 201, posted.text
            for line in response.iter_lines():
                if line.startswith("data: "):
                    events.append(json.loads(line.removeprefix("data: ")))
                    break
        (message,) = events
        notification = message["ietf-restconf:notification"]
        event = notification["tapi-notification:notification"]
        assert event["notification-type"] == "OBJECT_CREATION"
        assert event["target-object-type"] == "CONNECTIVITY_SERVICE"
        assert event["target-object-identifier"] == "svc-1"
        assert notification["eventTime"] == event["event-time-stamp"]


def test_an_unknown_stream(served: str) -> None:
    response = httpx.get(f"{served}/streams/tapi-notification-nope", timeout=10)
    assert response.status_code == 404


def test_a_stream_is_an_event_stream(served: str) -> None:
    with httpx.Client(base_url=served, timeout=10) as client:
        created = client.post(f"{OPS}/tapi-notification:create-notification-subscription-service",
                              headers=HEADERS)
        address = created.json()["tapi-notification:output"]["subscription-service"][
            "notification-channel"]["stream-address"]
        assert client.get(address, headers={"Accept": "application/json"}).status_code == 406
