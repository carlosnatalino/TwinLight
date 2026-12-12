"""Fixtures for the T-API v2.1.3 adapter's tests.

Two kinds of test live here:

* unit tests of the YANG codec, the resource paths, the schema and the
  notification store, which need nothing but the adapter;
* contract tests, which run the adapter against a real TwinLight twin built
  in-process (``twin`` and ``adapter`` below). They need the ``twinlight``
  package and GNPy's equipment library, and skip without them.

The contract tests exercise the adapter as the Docker component runs it: its
``TwinClient`` speaks HTTP to the twin's public T-API v2.6.0 RESTCONF (and
``/internal/services/{uuid}`` for routes, and ``/transparent/data`` for the
width of a media channel), here through an in-memory
transport instead of a socket.

Run them from the repository root (the root ``pytest`` only collects
``tests/``, which keeps the twin's coverage gate measuring the twin):

    .venv/bin/pytest integrations/tapi-v2.1.3/adapter/tests -q
"""

from __future__ import annotations

import socket
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from support213 import CONTEXT, Bridge, adapter_client, twin_config
from tapi213.schema import Schema, schema


@pytest.fixture(autouse=True, scope="session")
def _no_host_name_lookup() -> Iterator[None]:
    """The twin advertises its gNMI address with ``socket.getfqdn()``, a
    blocking resolver call that can take seconds per app on a host slow to
    resolve its own name. Fixed for the session, as in the twin's own suite."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(socket, "getfqdn", lambda name="": "localhost")
        yield


@pytest.fixture(autouse=True)
def _no_ambient_tokens(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Keep a developer's own tokens out of the run: the twin reads
    ``TWINLIGHT_API_TOKENS`` from the environment and ``./.env``, the
    adapter ``ADAPTER_API_TOKENS`` and ``TWINLIGHT_API_TOKEN``."""
    for name in ("TWINLIGHT_API_TOKENS", "TWINLIGHT_API_TOKEN", "ADAPTER_API_TOKENS", "TWIN_BASE_URL"):
        monkeypatch.delenv(name, raising=False)
    try:
        import twinlight.auth
    except ImportError:
        return
    monkeypatch.setattr(twinlight.auth, "DEFAULT_ENV_FILE", tmp_path / "absent.env")


@pytest.fixture(scope="session")
def s() -> Schema:
    return schema()


@pytest.fixture
def twin(tmp_path: Path) -> Iterator[Any]:
    """A twin over the five-ROADM mesh, served by its own FastAPI app."""
    from fastapi.testclient import TestClient

    from twinlight.app import create_app

    with TestClient(create_app(twin_config(tmp_path))) as client:
        yield client


@pytest.fixture
def bridge(twin: Any) -> Bridge:
    return Bridge(twin)


@pytest.fixture
def adapter(twin: Any, bridge: Bridge) -> Iterator[Any]:
    """The adapter, in front of ``twin``."""
    with adapter_client(twin, bridge=bridge) as client:
        yield client


@pytest.fixture
def sips(adapter: Any) -> dict[str, str]:
    """The SIP uuid of each transceiver, by its node (A, B, C)."""
    context = adapter.get(CONTEXT).json()["tapi-common:context"]
    out = {}
    for sip in context["service-interface-point"]:
        for name in sip.get("name", []):
            if name["value"].startswith("trx "):
                out[name["value"].removeprefix("trx ")] = sip["uuid"]
    assert set(out) == {"A", "B", "C"}, out
    return out
