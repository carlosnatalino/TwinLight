"""A media channel asked for by its width, without naming its band.

ONF TR-547 v1.1 §6.2.12, use case 2c, has two mutually exclusive ways to
constrain the spectrum of a service: the explicit band, and the capacity,
which "implicitly define[s] the spectrum band" by the width in
``requested-capacity``. The twin then chooses the band (first fit). Its media
channel is as wide as its configuration makes it, 56.25 GHz here (a 50 GHz
channel and one 6.25 GHz guard slot), so the adapter admits a width up to that
and refuses a wider one before it writes anything.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
from support213 import (
    CC,
    CONTEXT,
    HEADERS,
    MC_SPEC,
    OPS,
    OTSI_SPEC,
    PCC,
    Bridge,
    adapter_client,
    assert_output_valid,
    assert_valid,
    band,
    end_point,
    error,
    mc_spec,
    rpc_input,
    services_body,
    twin_config,
    twin_services,
    unidirectional,
)
from tapi213.schema import Schema

S1 = "aaaaaaaa-0000-4000-8000-000000000001"
S2 = "aaaaaaaa-0000-4000-8000-000000000002"
QUALIFIER_NMC = "tapi-photonic-media:PHOTONIC_LAYER_QUALIFIER_NMC"


def width(value: str, unit: str = "GHz") -> dict[str, Any]:
    return {"requested-capacity": {"total-size": {"unit": unit, "value": value}}}


def bidirectional(uuid: str, a: str, b: str, **extra: Any) -> dict[str, Any]:
    return {
        "uuid": uuid, "connectivity-direction": "BIDIRECTIONAL",
        "end-point": [end_point("a", a, "BIDIRECTIONAL"), end_point("b", b, "BIDIRECTIONAL")],
        **extra,
    }


def path_of(uuid: str) -> str:
    return f"{CC}/connectivity-service={uuid}"


def post(adapter: Any, entry: dict[str, Any]) -> Any:
    return adapter.post(CC, content=services_body(entry), headers=HEADERS)


def config(adapter: Any, uuid: str) -> dict[str, Any]:
    response = adapter.get(f"{path_of(uuid)}?content=config")
    assert response.status_code == 200, response.text
    (entry,) = response.json()["tapi-connectivity:connectivity-service"]
    return dict(entry)


def bands(adapter: Any) -> list[tuple[str, str]]:
    """The spectrum each connection occupies, as its CEPs report it, sorted."""
    context = adapter.get(CONTEXT).json()["tapi-common:context"]
    ceps = {
        cep["uuid"]: cep["tapi-photonic-media:media-channel-connection-end-point-spec"]["media-channel"][
            "occupied-spectrum"]
        for topology in context["tapi-topology:topology-context"]["topology"]
        for node in topology["node"] for nep in node.get("owned-node-edge-point", [])
        for cep in nep.get("tapi-connectivity:cep-list", {}).get("connection-end-point", [])
    }
    connectivity = context["tapi-connectivity:connectivity-context"]
    connections = {c["uuid"]: c for c in connectivity.get("connection", [])}
    out = []
    for service in connectivity.get("connectivity-service", []):
        for ref in service["connection"]:
            found = {
                (ceps[end["connection-end-point-uuid"]]["lower-frequency"],
                 ceps[end["connection-end-point-uuid"]]["upper-frequency"])
                for end in connections[ref["connection-uuid"]]["connection-end-point"]
            }
            assert len(found) == 1, found
            out.extend(found)
    return sorted(out)


def mhz(spectrum: tuple[str, str]) -> int:
    return int(spectrum[1]) - int(spectrum[0])


def refused_as_too_wide(response: Any, asked: str, available: str = "56250 MHz") -> None:
    assert response.status_code == 400, response.text
    err = error(response)
    assert err["error-tag"] == "invalid-value"
    assert err["error-path"].endswith("/requested-capacity")
    assert f"{asked} MHz wide" in err["error-message"]
    assert available in err["error-message"]


def no_guard_band(twin: Any) -> None:
    response = twin.patch("/transparent/data/Config/rmsa", json={"default_guardband_slots": 0})
    assert response.status_code < 300, response.text


@contextmanager
def twin_with(tmp_path: Path, **sections: Any) -> Iterator[Any]:
    from fastapi.testclient import TestClient

    from twinlight.app import create_app

    with TestClient(create_app(twin_config(tmp_path, **sections))) as client:
        yield client


class TestCreate:
    def test_teraflowsdn_s_default(self, adapter: Any, twin: Any, sips: dict[str, str], s: Schema) -> None:
        """What TFS's TAPI service handler asks for when the service names
        neither a capacity nor a spectrum (ETSI merge request !524)."""
        entry = {
            "uuid": S1,
            "connectivity-direction": "UNIDIRECTIONAL",
            "end-point": [
                {"local-id": sip, "direction": direction,
                 "layer-protocol-name": "PHOTONIC_MEDIA", "layer-protocol-qualifier": QUALIFIER_NMC,
                 "service-interface-point": {"service-interface-point-uuid": sip}}
                for sip, direction in ((sips["A"], "INPUT"), (sips["C"], "OUTPUT"))
            ],
            "service-layer": "PHOTONIC_MEDIA",
            "service-type": "POINT_TO_POINT_CONNECTIVITY",
            **width("50"),
        }
        response = post(adapter, entry)
        assert response.status_code == 201, response.text
        # The configuration is the client's, the channel the twin's.
        assert config(adapter, S1)["requested-capacity"] == {"total-size": {"unit": "GHz", "value": "50"}}
        assert len(twin_services(twin)) == 1
        (spectrum,) = bands(adapter)
        assert mhz(spectrum) == 56_250
        assert_valid(s, CONTEXT, adapter.get(CONTEXT).json())

    @pytest.mark.parametrize(("value", "unit"), [
        ("50", "GHz"), ("50000", "MHz"), ("56", "GHz"), ("56250", "MHz"), ("1", "MHz"),
    ])
    def test_up_to_the_twin_s_media_channel(
        self, adapter: Any, sips: dict[str, str], value: str, unit: str,
    ) -> None:
        response = post(adapter, unidirectional(S1, sips["A"], sips["C"], **width(value, unit)))
        assert response.status_code == 201, response.text
        assert config(adapter, S1)["requested-capacity"]["total-size"] == {"unit": unit, "value": value}
        assert [mhz(b) for b in bands(adapter)] == [56_250]

    @pytest.mark.parametrize(("value", "unit", "asked"), [
        ("75", "GHz", "75000"), ("57", "GHz", "57000"), ("56251", "MHz", "56251"),
    ])
    def test_wider_is_refused(
        self, adapter: Any, twin: Any, bridge: Bridge, sips: dict[str, str],
        value: str, unit: str, asked: str,
    ) -> None:
        refused_as_too_wide(post(adapter, unidirectional(S1, sips["A"], sips["C"], **width(value, unit))), asked)
        assert twin_services(twin) == []
        assert not [r for r in bridge.requests if r[0] != "GET"]  # nothing was even tried

    @pytest.mark.parametrize("unit", ["GHz", "MHz"])
    @pytest.mark.parametrize("with_spectrum", [False, True])
    def test_zero(
        self, adapter: Any, twin: Any, sips: dict[str, str], unit: str, with_spectrum: bool,
    ) -> None:
        entry = unidirectional(S1, sips["A"], sips["C"], **width("0", unit))
        if with_spectrum:
            entry["end-point"][0].update(mc_spec(*band(102, 9)))
        response = post(adapter, entry)
        assert response.status_code == 400, response.text
        assert error(response)["error-tag"] == "invalid-value"
        assert error(response)["error-path"].endswith("/requested-capacity/total-size/value")
        assert twin_services(twin) == []

    def test_with_a_modulation(self, adapter: Any, twin: Any, sips: dict[str, str]) -> None:
        entry = unidirectional(S1, sips["A"], sips["B"], **width("50"))
        entry["end-point"][0][OTSI_SPEC] = {"otsi-config": {"modulation": "16QAM"}}
        assert post(adapter, entry).status_code == 201
        assert "MT_DP-QAM16" in json.dumps(twin_services(twin))

    def test_the_channel_named_decides_when_there_is_one(
        self, adapter: Any, bridge: Bridge, sips: dict[str, str],
    ) -> None:
        """With an ``mc-config/spectrum`` the width is that one's, exactly:
        50 GHz, enough on its own, contradicts a 56.25 GHz channel."""
        entry = unidirectional(S1, sips["A"], sips["C"], **width("50"))
        entry["end-point"][0].update(mc_spec(*band(102, 9)))
        response = post(adapter, entry)
        assert response.status_code == 400
        assert "mc-config/spectrum is 56250 MHz" in error(response)["error-message"]
        entry.update(width("56250", "MHz"))
        assert post(adapter, entry).status_code == 201
        assert bands(adapter) == [band(102, 9)]
        assert not [r for r in bridge.requests if r[1].startswith("/transparent")]


class TestBidirectional:
    def test_both_ways(self, adapter: Any, twin: Any, sips: dict[str, str]) -> None:
        response = post(adapter, bidirectional(S1, sips["A"], sips["C"], **width("50")))
        assert response.status_code == 201, response.text
        assert len(twin_services(twin)) == 2
        assert config(adapter, S1)["requested-capacity"]["total-size"] == {"unit": "GHz", "value": "50"}
        forward, backward = bands(adapter)
        assert forward == backward
        assert mhz(forward) == 56_250
        assert adapter.delete(path_of(S1)).status_code == 204
        assert twin_services(twin) == []

    @pytest.mark.parametrize("extra", [width("50"), {}], ids=["width", "nothing"])
    def test_each_way_is_a_first_fit_of_its_own(
        self, adapter: Any, sips: dict[str, str], extra: dict[str, Any],
    ) -> None:
        """Where one way is busier than the other, the two channels differ,
        with a width as without one. A spectrum holds both to one channel."""
        assert post(adapter, unidirectional(S2, sips["A"], sips["C"])).status_code == 201
        (taken,) = bands(adapter)
        assert post(adapter, bidirectional(S1, sips["A"], sips["C"], **extra)).status_code == 201
        found = bands(adapter)
        assert len(found) == 3
        assert found[:2] == [taken, taken]
        assert found[2] != taken
        assert [s["uuid"] for s in adapter.get(CC).json()["tapi-connectivity:connectivity-context"][
            "connectivity-service"]].count(S1) == 1

    def test_wider_is_refused(self, adapter: Any, twin: Any, sips: dict[str, str]) -> None:
        refused_as_too_wide(post(adapter, bidirectional(S1, sips["A"], sips["C"], **width("75"))), "75000")
        assert twin_services(twin) == []


class TestChange:
    @pytest.fixture
    def service(self, adapter: Any, sips: dict[str, str]) -> dict[str, Any]:
        entry = unidirectional(S1, sips["A"], sips["C"], **width("50"))
        assert post(adapter, entry).status_code == 201
        return entry

    def test_put(self, adapter: Any, twin: Any, service: dict[str, Any]) -> None:
        service.update(width("56250", "MHz"))
        response = adapter.put(path_of(S1), content=services_body(service), headers=HEADERS)
        assert response.status_code == 204, response.text
        assert config(adapter, S1)["requested-capacity"]["total-size"] == {"unit": "MHz", "value": "56250"}
        before = twin_services(twin)
        service.update(width("75"))
        refused_as_too_wide(
            adapter.put(path_of(S1), content=services_body(service), headers=HEADERS), "75000",
        )
        assert twin_services(twin) == before
        assert config(adapter, S1)["requested-capacity"]["total-size"] == {"unit": "MHz", "value": "56250"}

    def test_put_creates(self, adapter: Any, twin: Any, sips: dict[str, str]) -> None:
        entry = unidirectional(S2, sips["A"], sips["C"], **width("75"))
        refused_as_too_wide(adapter.put(path_of(S2), content=services_body(entry), headers=HEADERS), "75000")
        entry.update(width("50"))
        assert adapter.put(path_of(S2), content=services_body(entry), headers=HEADERS).status_code == 201
        assert len(twin_services(twin)) == 1

    def test_patch(self, adapter: Any, twin: Any, service: dict[str, Any]) -> None:
        def patch(**members: Any) -> Any:
            return adapter.patch(
                path_of(S1), content=services_body({"uuid": S1, **members}), headers=HEADERS,
            )

        before = twin_services(twin)
        refused_as_too_wide(patch(**width("75")), "75000")
        assert twin_services(twin) == before
        assert patch(**width("40")).status_code == 204
        assert config(adapter, S1)["requested-capacity"]["total-size"] == {"unit": "GHz", "value": "40"}

    def test_the_whole_connectivity_context(
        self, adapter: Any, twin: Any, sips: dict[str, str], service: dict[str, Any],
    ) -> None:
        """One edit of several services is admitted or refused as a whole."""
        before = twin_services(twin)
        body = {"tapi-connectivity:connectivity-context": {"connectivity-service": [
            service, unidirectional(S2, sips["B"], sips["C"], **width("75")),
        ]}}
        refused_as_too_wide(adapter.put(CC, content=json.dumps(body), headers=HEADERS), "75000")
        assert twin_services(twin) == before

    def test_naming_the_band_later(self, adapter: Any, service: dict[str, Any]) -> None:
        service.update(width("56250", "MHz"))
        service["end-point"][0].update(mc_spec(*band(200, 9)))
        assert adapter.put(path_of(S1), content=services_body(service), headers=HEADERS).status_code == 204
        assert bands(adapter) == [band(200, 9)]
        assert MC_SPEC in config(adapter, S1)["end-point"][0]


class TestRpcs:
    def call(self, adapter: Any, rpc: str, value: dict[str, Any]) -> Any:
        return adapter.post(
            f"{OPS}/tapi-connectivity:{rpc}", content=rpc_input("tapi-connectivity", value), headers=HEADERS,
        )

    def test_create_and_update(self, adapter: Any, twin: Any, sips: dict[str, str], s: Schema) -> None:
        ends = [end_point("1", sips["A"], "INPUT"), end_point("2", sips["C"], "OUTPUT")]
        refused_as_too_wide(self.call(adapter, "create-connectivity-service", {
            "end-point": ends, "connectivity-constraint": width("75"),
        }), "75000")
        assert twin_services(twin) == []
        response = self.call(adapter, "create-connectivity-service", {
            "end-point": ends, "connectivity-constraint": width("50"),
        })
        assert response.status_code == 200, response.text
        assert_output_valid(s, "tapi-connectivity:create-connectivity-service", response.json())
        service = response.json()["tapi-connectivity:output"]["service"]
        assert service["requested-capacity"]["total-size"] == {"unit": "GHz", "value": "50"}

        refused_as_too_wide(self.call(adapter, "update-connectivity-service", {
            "service-id-or-name": service["uuid"], "connectivity-constraint": width("75"),
        }), "75000")
        response = self.call(adapter, "update-connectivity-service", {
            "service-id-or-name": service["uuid"], "connectivity-constraint": width("56250", "MHz"),
        })
        assert response.status_code == 200, response.text
        updated = response.json()["tapi-connectivity:output"]["service"]
        assert updated["requested-capacity"]["total-size"] == {"unit": "MHz", "value": "56250"}


class TestPathComputation:
    """v2.1.3 has no requested-capacity in path computation. It has an end
    point ``capacity``, which the twin's path computation does not take."""

    def seps(self, sips: dict[str, str], **extra: Any) -> list[dict[str, Any]]:
        return [end_point("1", sips["A"], "INPUT", **extra), end_point("2", sips["C"], "OUTPUT")]

    def test_the_rpc(self, adapter: Any, sips: dict[str, str]) -> None:
        def compute(**value: Any) -> Any:
            return adapter.post(
                f"{OPS}/tapi-path-computation:compute-p-2-p-path",
                content=rpc_input("tapi-path-computation", value), headers=HEADERS,
            )

        response = compute(sep=self.seps(sips), **width("50"))
        assert response.status_code == 400
        assert error(response)["error-tag"] == "unknown-element"
        response = compute(sep=self.seps(sips, capacity={"total-size": {"unit": "GHz", "value": "50"}}))
        assert response.status_code == 501
        assert error(response)["error-path"].endswith("/capacity")

    def test_the_resource(self, adapter: Any, sips: dict[str, str]) -> None:
        def compute(entry: dict[str, Any]) -> Any:
            body = {"tapi-path-computation:path-comp-service": [{"uuid": S1, **entry}]}
            return adapter.post(PCC, content=json.dumps(body), headers=HEADERS)

        assert error(compute({"end-point": self.seps(sips), **width("50")}))["error-tag"] == "unknown-element"
        response = compute({"end-point": self.seps(sips, capacity={"total-size": {"unit": "GHz", "value": "50"}})})
        assert response.status_code == 501
        assert error(response)["error-path"].endswith("/capacity")
        assert compute({"end-point": self.seps(sips)}).status_code == 201


class TestTheTwinsWidth:
    """The width is what the twin makes it, so the adapter asks the twin."""

    @pytest.mark.parametrize("guard", [0, 1, 4])
    def test_another_guard_band(
        self, tmp_path: Path, request: pytest.FixtureRequest, guard: int,
    ) -> None:
        available = (8 + guard) * 6_250
        with twin_with(tmp_path, rmsa={"default_guardband_slots": guard}) as twin, adapter_client(twin) as adapter:
            ends = [sip["uuid"] for sip in adapter.get(CONTEXT).json()["tapi-common:context"][
                "service-interface-point"]][:2]
            refused_as_too_wide(
                post(adapter, unidirectional(S1, *ends, **width(str(available + 1), "MHz"))),
                str(available + 1), f"{available} MHz",
            )
            response = post(adapter, unidirectional(S1, *ends, **width(str(available), "MHz")))
            assert response.status_code == 201, response.text
            # What the adapter works out is what the twin assigns.
            assert [mhz(b) for b in bands(adapter)] == [available]

    def test_a_guard_band_changed_while_the_twin_runs(
        self, adapter: Any, twin: Any, sips: dict[str, str],
    ) -> None:
        assert post(adapter, unidirectional(S1, sips["A"], sips["C"], **width("56250", "MHz"))).status_code == 201
        no_guard_band(twin)
        # The service keeps its channel, and so its configuration.
        assert config(adapter, S1)["requested-capacity"]["total-size"] == {"unit": "MHz", "value": "56250"}
        refused_as_too_wide(
            post(adapter, unidirectional(S2, sips["B"], sips["C"], **width("56250", "MHz"))),
            "56250", "50000 MHz",
        )
        assert post(adapter, unidirectional(S2, sips["B"], sips["C"], **width("50"))).status_code == 201

    @pytest.mark.parametrize(("status", "body"), [
        (404, {}), (400, {}), (200, {}), (200, []),
        (200, {"twinlight-transparent:data": {"Config": None, "ModulationList": None}}),
    ])
    def test_a_twin_that_does_not_report_it(
        self, twin: Any, sips: dict[str, str], status: int, body: Any,
    ) -> None:
        """Not guessed: the adapter asks for the channel instead."""
        with adapter_client(twin, bridge=Answering(twin, lambda: httpx.Response(status, json=body))) as adapter:
            response = post(adapter, unidirectional(S1, sips["A"], sips["C"], **width("50")))
            assert response.status_code == 501, response.text
            err = error(response)
            assert err["error-tag"] == "operation-not-supported"
            assert err["error-path"].endswith("/requested-capacity")
            assert "mc-config/spectrum" in err["error-message"]
            assert twin_services(twin) == []
            # A service that names its channel does not need to know.
            entry = unidirectional(S1, sips["A"], sips["C"], **width("56250", "MHz"))
            entry["end-point"][0].update(mc_spec(*band(102, 9)))
            assert post(adapter, entry).status_code == 201

    def test_a_twin_that_fails(self, twin: Any, sips: dict[str, str]) -> None:
        with adapter_client(twin, bridge=Answering(twin, lambda: httpx.Response(503))) as adapter:
            response = post(adapter, unidirectional(S1, sips["A"], sips["C"], **width("50")))
            assert response.status_code in (502, 503), response.text
            assert twin_services(twin) == []


class Answering(Bridge):
    """A bridge that answers the reads of ``/transparent`` itself."""

    def __init__(self, client: Any, answer: Callable[[], httpx.Response]) -> None:
        super().__init__(client)
        self.answer = answer

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/transparent"):
            return self.answer()
        return await super().handle_async_request(request)


def test_a_lightpath_narrower_than_its_service_asked(
    adapter: Any, twin: Any, sips: dict[str, str],
) -> None:
    """The configuration is read back only while the lightpath provides it:
    here the guard band shrinks, and another client of the twin has the
    lightpath admitted again, 50 GHz wide."""
    assert post(adapter, unidirectional(S1, sips["A"], sips["C"], **width("56250", "MHz"))).status_code == 201
    (lightpath,) = twin_services(twin)
    cc = "/restconf/data/tapi-common:context/tapi-connectivity:connectivity-context"
    no_guard_band(twin)
    assert twin.delete(f"{cc}/connectivity-service={S1}").status_code == 204
    again = {"uuid": S1, "name": lightpath["name"], "end-point": [
        {k: v for k, v in end.items() if k in ("local-id", "direction", "service-interface-point")}
        for end in lightpath["end-point"]
    ]}
    response = twin.post(cc, json={"tapi-connectivity:connectivity-service": again})
    assert response.status_code == 201, response.text
    assert [mhz(b) for b in bands(adapter)] == [50_000]
    assert "requested-capacity" not in config(adapter, S1)
