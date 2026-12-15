"""Shared test fixtures."""

from __future__ import annotations

import socket
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from twinlight.app import create_app
from twinlight.auth import CLIENT_TOKEN_ENV_VAR, TOKENS_ENV_VAR
from twinlight.config import CORS_ORIGINS_ENV_VAR, GnpyConfig, TwinConfig
from twinlight.example_data import find_example_file
from twinlight.models.connectivity import OTSIA_CSEP_SPEC
from twinlight.physics.modulation import MODULATION_TO_MT, ModulationFormat

FIXTURES = Path(__file__).parent / "fixtures"
REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True, scope="session")
def _no_snapshots_in_the_working_tree():
    """Fail the run if tests leave snapshot files in the repo.

    ``simulation.snapshot_dir`` defaults to a *relative* ``snapshots/``, so
    anything constructing a TwinConfig without overriding it writes into
    whatever directory pytest was started from. That is untidy, but the
    real hazard is that the twin resumes from ``snapshots/checkpoint.json``
    on startup — so a file a test left behind becomes state a developer's
    next run silently inherits.

    Checked as a session fixture rather than left to review: the failure it
    guards against is invisible until something downstream misbehaves.
    """
    snapshots = REPO_ROOT / "snapshots"
    before = set(snapshots.iterdir()) if snapshots.is_dir() else set()

    yield

    after = set(snapshots.iterdir()) if snapshots.is_dir() else set()
    created = sorted(p.name for p in after - before)
    assert not created, (
        f"tests wrote {created} into {snapshots}. Point "
        f"simulation.snapshot_dir at tmp_path — see the twin_config fixture."
    )


@pytest.fixture(autouse=True, scope="session")
def _no_host_name_lookup() -> Iterator[None]:
    """Keep the host's name resolver out of the test run.

    Every app a test builds creates a ``MeasurementStream``, which calls
    ``socket.getfqdn()`` once to advertise the gNMI address (TR-548 §6.3.1,
    ``streaming/measurement_stream.py``). That is a blocking resolver call.
    On a host that is slow to resolve its own name (5 s per call, waiting in
    mDNS, on the machine where this was found) the suite pays it once per
    app and takes over an hour instead of three minutes, at 0 % CPU, with
    nothing in the output to say why.

    The answer is fixed for the session instead, to a name that resolves on
    every host, so an advertised address stays reachable. The tests of the
    lookup itself (``test_streaming/test_connection_address.py``) patch it
    again for their own duration.
    """
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(socket, "getfqdn", lambda name="": "localhost")
        yield


@pytest.fixture(autouse=True)
def _no_ambient_api_tokens(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Keep a developer's own API tokens out of the test run.

    ``load_config()`` reads ``TWINLIGHT_API_TOKENS`` from the environment and
    from ``./.env``. Without this, anyone with tokens configured locally
    would see the CLI tests build an authenticating twin, and every request
    a test makes after ``load_config()`` would fail with 401. Tests that want
    tokens set them explicitly.
    """
    monkeypatch.delenv(TOKENS_ENV_VAR, raising=False)
    monkeypatch.delenv(CLIENT_TOKEN_ENV_VAR, raising=False)
    # The same for the CORS origins, which load_config() reads alike.
    monkeypatch.delenv(CORS_ORIGINS_ENV_VAR, raising=False)
    monkeypatch.setattr("twinlight.auth.DEFAULT_ENV_FILE", tmp_path / "absent.env")


def tapi_end_point(
    local_id: str,
    sip_uuid: str,
    modulation: str = "DP-QPSK",
) -> dict:
    """A connectivity-service end-point in T-API v2.6.0 shape.

    T-API expresses modulation as a ``tapi-photonic-media`` augment on the
    end-point's layer-protocol-constraint, never as a field on the service
    itself. Built here once so the modules that create services do not each
    re-encode the augment — and so a future shape change is one edit.
    """
    return {
        "local-id": local_id,
        "service-interface-point": {
            "service-interface-point-uuid": sip_uuid,
        },
        "layer-protocol-constraint": [
            {
                "local-id": "otsi",
                OTSIA_CSEP_SPEC: {
                    "otsi-config": [
                        {
                            "local-id": "1",
                            "modulation": {
                                "standard-modulation-technique":
                                    MODULATION_TO_MT[
                                        ModulationFormat(modulation)
                                    ],
                            },
                        },
                    ],
                },
            },
        ],
    }


@pytest.fixture
def edfa_topology_path() -> Path:
    return FIXTURES / "edfa_example_network.json"


@pytest.fixture
def twin_config(edfa_topology_path: Path, tmp_path: Path) -> TwinConfig:
    """A TwinConfig pointing at the test fixture topology."""
    # Create a dummy equipment file (not used in Phase 1 but required by schema)
    eqpt = tmp_path / "equipment.json"
    eqpt.write_text("{}")
    return TwinConfig(
        gnpy=GnpyConfig(
            topology=edfa_topology_path,
            equipment=eqpt,
        ),
        # Snapshots go to tmp_path, never the repo. simulation.snapshot_dir
        # defaults to a *relative* "snapshots/", so a test that posts to
        # /admin/snapshot without an explicit path would otherwise drop a
        # file into the working tree on every run — and a stale one there
        # is what a restarting twin picks up as its checkpoint.
        simulation={"snapshot_dir": str(tmp_path / "snapshots")},
    )


@pytest.fixture
def app(twin_config: TwinConfig) -> TestClient:
    """FastAPI TestClient wired to our test config."""
    fastapi_app = create_app(twin_config)
    return TestClient(fastapi_app)


# ---------------------------------------------------------------------------
# Real-GNPy fixtures (M2+): the /config plane and snapshot v2 tests need a
# TapiContext where the GNPy network actually loaded, so they can verify
# baseline invalidation, GSNR shifts on parameter mutation, etc.
# ---------------------------------------------------------------------------

# Resolved from the installed gnpy package, never from a hardcoded virtualenv
# path: a fixed "venv/..." path silently skips every GNPy-backed test whenever
# the layout differs (CI builds a ".venv/" via uv), hiding failures in a green run.
_GNPY_EQUIPMENT = find_example_file("eqpt_config.json")


@pytest.fixture
def gnpy_twin_config(
    edfa_topology_path: Path, tmp_path: Path
) -> TwinConfig:
    """TwinConfig that successfully loads the bundled GNPy equipment file.

    Skips the test if the equipment file isn't installed (e.g. CI image
    without the gnpy package). Use this in tests that exercise GNPy
    propagation or the ``/config`` element overrides.
    """
    if _GNPY_EQUIPMENT is None:
        pytest.skip("gnpy is not installed with its example-data equipment library")
    return TwinConfig(
        gnpy=GnpyConfig(
            topology=edfa_topology_path,
            equipment=_GNPY_EQUIPMENT,
        ),
        # Keep snapshots out of the working tree — see twin_config.
        simulation={"snapshot_dir": str(tmp_path / "snapshots")},
    )


@pytest.fixture
def gnpy_context(gnpy_twin_config: TwinConfig):
    """A TapiContext with a real GNPy network loaded."""
    from twinlight.state.context import TapiContext

    return TapiContext(gnpy_twin_config)


@pytest.fixture
def gnpy_app(gnpy_twin_config: TwinConfig) -> TestClient:
    """FastAPI TestClient with a real GNPy network loaded.

    Use this for endpoint tests that need GNPy-dependent features
    (/config, OPM with real baselines, etc.).
    """
    return TestClient(create_app(gnpy_twin_config))


# ---------------------------------------------------------------------------
# Mesh fixtures: a five-ROADM mesh authored for the routing tests (A, B, C carry
# transceivers). Ranked by fiber length, A → C is A-B-C (160 km), A-D-C (200),
# A-B-D-C and A-D-B-C (240), A-E-C (250). See tests/fixtures/mesh_network.json.
# ---------------------------------------------------------------------------


def _mesh_config(tmp_path: Path, backend: str, nli_model: str = "egn") -> TwinConfig:
    if _GNPY_EQUIPMENT is None:
        pytest.skip("gnpy is not installed with its example-data equipment library")
    return TwinConfig(
        gnpy=GnpyConfig(
            topology=FIXTURES / "mesh_network.json",
            equipment=_GNPY_EQUIPMENT,
        ),
        physics={"backend": backend, "nli_model": nli_model},
        rmsa={"k_shortest_paths": 5},
        simulation={"snapshot_dir": str(tmp_path / "snapshots")},
    )


@pytest.fixture(params=["gnpy", "egn"])
def mesh_context(request: pytest.FixtureRequest, tmp_path: Path):
    """A TapiContext over the mesh, once per physics backend."""
    from twinlight.state.context import TapiContext

    return TapiContext(_mesh_config(tmp_path, request.param))


@pytest.fixture
def mesh_gnpy_context(tmp_path: Path):
    from twinlight.state.context import TapiContext

    return TapiContext(_mesh_config(tmp_path, "gnpy"))


@pytest.fixture
def mesh_app(tmp_path: Path) -> TestClient:
    """FastAPI TestClient over the mesh with the GNPy backend."""
    return TestClient(create_app(_mesh_config(tmp_path, "gnpy")))


class MeshRefs:
    """T-API references of mesh elements, looked up by element UID."""

    def __init__(self, ctx) -> None:
        self._ctx = ctx

    def sip(self, trx_uid: str) -> str:
        return next(s.uuid for s in self._ctx.sips if self._ctx.get_gnpy_uid(s.uuid) == trx_uid)

    def node(self, uid: str) -> dict:
        topo, node = self._ctx._gnpy_uid_to_node_ref[uid]
        return {"topology-uuid": topo, "node-uuid": node}

    def link(self, a: str, z: str) -> dict:
        topo, link = self._ctx._gnpy_pair_to_link_ref[(a, z)]
        return {"topology-uuid": topo, "link-uuid": link}

    def roadms(self, path: list[str]) -> list[str]:
        return [uid[len("roadm "):] for uid in path if uid.startswith("roadm ")]
