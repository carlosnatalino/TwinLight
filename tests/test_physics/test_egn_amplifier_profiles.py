"""The EGN backend's amplifiers over frequency.

GNPy gives each channel its own noise figure and gain at every amplifier:
the equipment model's NF ripple, and a gain profile shaped by the gain
ripple and, for a tilt target, the dynamic gain tilt (``Edfa.interpol_params``).
Only GNPy's ``advanced_model`` amplifiers carry such tables in the bundled
library, and they are not allowed for design, so these tests build an
equipment variant in which ``high_detail_model_example`` replaces
``std_medium_gain`` (GNPy's own JSON, edited in ``tmp_path``; never
committed). Libraries without profiles must give what they gave before,
bit for bit.
"""

from __future__ import annotations

import asyncio
import copy
import dataclasses
import json
from pathlib import Path

import numpy as np
import pytest

from tests.conftest import _GNPY_EQUIPMENT, FIXTURES
from twinlight.config import GnpyConfig, PhysicsConfig, TwinConfig
from twinlight.physics.backend import LitChannel
from twinlight.physics.channel_plan import line_comb
from twinlight.physics.egn_backend import EgnBackend
from twinlight.physics.modulation import get_params
from twinlight.state.context import TapiContext

_EXAMPLES = Path(__file__).parent.parent.parent / "examples" / "gnpy-data"
_CORONET = _EXAMPLES / "CORONET_CONUS_Topology.json"
_HAS_CORONET = _CORONET.is_file() and (_EXAMPLES / "eqpt_config.json").is_file()
_MESH = FIXTURES / "mesh_network.json"
_PROFILED = "high_detail_model_example"

# Every fifth SI channel, and three frequencies off the 50 GHz grid, two of
# them outside the SI comb (191.35-195.10 THz) but inside the amplifiers'
# band, where admission can still assign spectrum.
_FREQUENCIES_HZ = tuple(
    [191.30e12, 193.11875e12, 195.45e12]
    + [191.35e12 + 50e9 * k for k in range(0, 76, 5)]
)

needs_gnpy_library = pytest.mark.skipif(
    _GNPY_EQUIPMENT is None, reason="gnpy is not installed with its example-data equipment library",
)
needs_coronet = pytest.mark.skipif(
    not _HAS_CORONET, reason="GNPy example data not provisioned (run twinlight-fetch-examples)",
)


def _on_si_comb(frequency_hz: float) -> bool:
    """Whether a channel sits on one of the bundled SI comb's channels."""
    k = (frequency_hz - 191.35e12) / 50e9
    return abs(k - round(k)) < 1e-6 and 0 <= round(k) <= 75


def _profile_library(directory: Path) -> Path:
    """GNPy's bundled library with its detailed amplifier allowed for design
    in place of ``std_medium_gain``."""
    assert _GNPY_EQUIPMENT is not None
    library = json.loads(Path(_GNPY_EQUIPMENT).read_text())
    for amp in library["Edfa"]:
        if amp["type_variety"] == _PROFILED:
            amp["allowed_for_design"] = True
        elif amp["type_variety"] == "std_medium_gain":
            amp["allowed_for_design"] = False
    path = directory / "eqpt_profiles.json"
    path.write_text(json.dumps(library))
    return path


def _context(
    topology: Path, equipment: Path, backend: str, snapshots: Path, nli_model: str = "gn",
) -> TapiContext:
    return TapiContext(TwinConfig(
        gnpy=GnpyConfig(topology=topology, equipment=equipment),
        physics=PhysicsConfig(backend=backend, nli_model=nli_model),
        simulation={"snapshot_dir": str(snapshots)},
    ))


@pytest.fixture(scope="module")
def profile_library(tmp_path_factory: pytest.TempPathFactory) -> Path:
    if _GNPY_EQUIPMENT is None:
        pytest.skip("gnpy is not installed with its example-data equipment library")
    return _profile_library(tmp_path_factory.mktemp("equipment"))


@pytest.fixture(scope="module")
def mesh_pair(
    profile_library: Path, tmp_path_factory: pytest.TempPathFactory,
) -> tuple[TapiContext, TapiContext]:
    snapshots = tmp_path_factory.mktemp("snapshots")
    return (_context(_MESH, profile_library, "gnpy", snapshots),
            _context(_MESH, profile_library, "egn", snapshots))


@pytest.fixture(scope="module")
def coronet_pair(
    profile_library: Path, tmp_path_factory: pytest.TempPathFactory,
) -> tuple[TapiContext, TapiContext]:
    if not _HAS_CORONET:
        pytest.skip("GNPy example data not provisioned (run twinlight-fetch-examples)")
    snapshots = tmp_path_factory.mktemp("snapshots")
    return (_context(_CORONET, profile_library, "gnpy", snapshots),
            _context(_CORONET, profile_library, "egn", snapshots))


def _path(ctx: TapiContext, src: str, dst: str) -> list[str]:
    return ctx.candidate_paths(src, dst)[0]


def _si_load(ctx: TapiContext, path: list[str], centre_hz: float, width_hz: float = 50e9,
             fmt: str = "DP-QPSK", boost_every_third: bool = False) -> list[LitChannel]:
    """The SI comb as lightpaths lit on ``path`` around a channel at
    ``centre_hz``: the load GNPy assumes."""
    comb = line_comb(
        ctx._backend.spectral_defaults, centre_frequency_hz=centre_hz,
        media_channel_width_hz=width_hz, baud_rate_hz=32e9, launch_power_dbm=0.0,
        bands=ctx._backend.amplifier_bands(path),
    )
    kurtosis = get_params(fmt).excess_kurtosis
    return [
        LitChannel(tuple(path), float(comb.frequency_hz[i]), float(comb.baud_rate_hz[i]),
                   float(comb.launch_power_dbm[i]) + (1.5 if boost_every_third and i % 3 == 0
                                                       else 0.0),
                   kurtosis)
        for i in comb.neighbours
    ]


def _channel(centre_hz: float, width_hz: float = 50e9, power_dbm: float = 0.0) -> dict:
    return {"centre_frequency_hz": centre_hz, "media_channel_width_hz": width_hz,
            "launch_power_dbm": power_dbm}


def _deviations(
    gnpy: TapiContext, egn: TapiContext, src: str, dst: str,
) -> tuple[np.ndarray, np.ndarray]:
    """EGN minus GNPy, OSNR and GSNR [dB], of one channel at each of
    ``_FREQUENCIES_HZ`` with the rest of the SI comb lit."""
    g_path, e_path = _path(gnpy, src, dst), _path(egn, src, dst)
    osnr, gsnr = [], []
    for f in _FREQUENCIES_HZ:
        ref = asyncio.run(gnpy._backend.compute_baseline(g_path, "DP-QPSK", **_channel(f)))
        ours = asyncio.run(egn._backend.compute_baseline(
            e_path, "DP-QPSK", **_channel(f), line_load=_si_load(egn, e_path, f),
        ))
        assert ref is not None and ours is not None
        osnr.append(ours.osnr_ase_db - ref.osnr_ase_db)
        gsnr.append(ours.gsnr_db - ref.gsnr_db)
    return np.array(osnr), np.array(gsnr)


def _ignore_profiles(backend: EgnBackend) -> None:
    """Treat every amplifier as flat: the band-average NF and gain."""
    backend._models = dataclasses.replace(backend._models, frequency_response={})
    backend._link_plans.clear()


def _link(backend: EgnBackend, src: str, dst: str) -> int:
    (link_id,) = backend._links_for_path([src, dst])
    return link_id


@needs_gnpy_library
class TestAgreementWithGnpyPerChannel:
    """Per channel, the EGN backend follows GNPy's ripple and tilt.

    Measured over the whole SI comb (76 channels) and off-grid: on the mesh
    the OSNR differs from GNPy's by 0.000-0.001 dB (A→B) and a constant
    0.009 dB (A→C), the full-load GN-model GSNR by -0.019 to +0.034 dB; on
    CORONET Albany → Long Island (669 km, 8 detailed amplifiers) the OSNR by
    +0.044 to +0.049 dB and the GSNR by +0.010 to +0.096 dB. The OSNR offset
    is constant over the band and present with the flat library too (GNPy's
    ROADMs equalise signal plus noise); the GSNR's shape is the dispersion
    slope and γ(f), which EGN takes at one frequency, also as before.
    Ignoring the profiles, the OSNR deviates by -0.04 to +0.27 dB (A→C) and
    -0.05 to +0.35 dB (Albany → Long Island).
    """

    @pytest.mark.parametrize(("src", "dst"), [("trx A", "trx B"), ("trx A", "trx C")])
    def test_mesh(self, mesh_pair, src, dst) -> None:
        osnr, gsnr = _deviations(*mesh_pair, src, dst)
        assert np.abs(osnr).max() < 0.02
        assert np.ptp(osnr) < 0.005  # the shape: ripple and gain offsets
        assert np.abs(gsnr).max() < 0.05

    @needs_coronet
    def test_coronet(self, coronet_pair) -> None:
        gnpy, egn = coronet_pair
        backend = egn._backend
        amplifiers = [
            stage.uid
            for link_id in backend._links_for_path(_path(egn, "trx Albany", "trx Long_Island"))
            or ()
            for stage in backend._link_plan(link_id).amplifiers
        ]
        # The route crosses detailed amplifiers (8 of its 11).
        assert sum(uid in backend._models.frequency_response for uid in amplifiers) >= 5
        osnr, gsnr = _deviations(gnpy, egn, "trx Albany", "trx Long_Island")
        assert np.abs(osnr).max() < 0.06
        assert np.ptp(osnr) < 0.01
        assert np.abs(gsnr).max() < 0.12

    def test_ignoring_the_profiles_departs_from_gnpy(
        self, profile_library: Path, tmp_path: Path,
    ) -> None:
        """The comparison above catches a return to the band average: the
        NF ripple alone is 0.76 dB peak to peak."""
        gnpy = _context(_MESH, profile_library, "gnpy", tmp_path)
        egn = _context(_MESH, profile_library, "egn", tmp_path)
        _ignore_profiles(egn._backend)
        osnr, _ = _deviations(gnpy, egn, "trx A", "trx C")
        assert np.abs(osnr).max() > 0.2
        assert np.ptp(osnr) > 0.25


@needs_gnpy_library
class TestFlatLibrariesAreUnchanged:
    """Without NF ripple, gain ripple or tilt target, nothing changes: no
    link has a profile, and the baselines are the ones computed before the
    profiles existed (pinned from that revision; only floating-point noise
    across platforms is tolerated)."""

    def test_no_link_has_a_profile(self, tmp_path: Path) -> None:
        topologies = [(_MESH, Path(str(_GNPY_EQUIPMENT)))]
        if _HAS_CORONET:
            topologies.append((_CORONET, _EXAMPLES / "eqpt_config.json"))
        for topology, equipment in topologies:
            backend = _context(topology, equipment, "egn", tmp_path)._backend
            assert backend._models.frequency_response == {}
            assert all(
                backend._link_plan(link_id).profile is None
                for link_id in range(len(backend._egn_topo.links))
            )

    # (scenario, nli_model, route, centre [Hz], format, launch [dBm],
    #  comb lit?) → (GSNR, OSNR) [dB] before amplifier profiles.
    PINNED = (
        ("mesh", "egn", ("trx A", "trx C"), 193.1e12, "DP-QPSK", 0.0, True,
         (21.77424284354037, 22.01844934987537)),
        ("mesh", "gn", ("trx A", "trx C"), 193.1e12, "DP-QPSK", 0.0, True,
         (21.354773200148813, 22.01844934987537)),
        ("mesh", "egn", ("trx A", "trx B"), 191.3e12, "DP-16QAM", 2.0, True,
         (26.284510918328394, 27.06942234403617)),
        ("mesh", "gn", ("trx C", "trx A"), 195.4e12, "DP-64QAM", 0.0, False,
         (21.81359968489039, 21.96702649384178)),
        ("coronet", "egn", ("trx Albany", "trx Long_Island"), 194.73125e12, "DP-64QAM", 0.0,
         True, (15.918731911349564, 16.939790666551467)),
        ("coronet", "gn", ("trx Albany", "trx Long_Island"), 194.73125e12, "DP-64QAM", 0.0,
         True, (15.673990762939829, 16.939790666551467)),
        ("coronet", "egn", ("trx Abilene", "trx Baltimore"), 191.35e12, "DP-QPSK", 2.0, True,
         (12.49593715984938, 14.367669173416015)),
        ("coronet", "gn", ("trx Abilene", "trx Baltimore"), 191.35e12, "DP-QPSK", 2.0, True,
         (12.158585760761413, 14.367669173416015)),
    )

    @pytest.mark.parametrize(
        ("scenario", "nli_model", "route", "centre_hz", "fmt", "power_dbm", "lit", "expected"),
        PINNED,
    )
    def test_pinned_baselines(
        self, tmp_path, scenario, nli_model, route, centre_hz, fmt, power_dbm, lit, expected,
    ) -> None:
        if scenario == "coronet":
            if not _HAS_CORONET:
                pytest.skip("GNPy example data not provisioned (run twinlight-fetch-examples)")
            topology, equipment = _CORONET, _EXAMPLES / "eqpt_config.json"
        else:
            topology, equipment = _MESH, Path(str(_GNPY_EQUIPMENT))
        ctx = TapiContext(TwinConfig(
            gnpy=GnpyConfig(topology=topology, equipment=equipment),
            physics=PhysicsConfig(backend="egn", nli_model=nli_model),
            simulation={"snapshot_dir": str(tmp_path)},
        ))
        path = _path(ctx, *route)
        load = (_si_load(ctx, path, centre_hz, 56.25e9, fmt, boost_every_third=True)
                if lit else [])
        baseline = asyncio.run(ctx._backend.compute_baseline(
            path, fmt, **_channel(centre_hz, 56.25e9, power_dbm), line_load=load,
        ))
        assert baseline is not None
        assert (baseline.gsnr_db, baseline.osnr_ase_db) == pytest.approx(expected, abs=1e-9)


@needs_gnpy_library
class TestTiltTarget:
    """A tilt target set in the topology tilts the amplifier's gain through
    its dynamic gain tilt (``Edfa._gain_profile``), under both backends."""

    TILTED = "Edfa tilted booster A"

    def _topology(self, directory: Path, tilt_db: float) -> Path:
        """The mesh with an explicit booster after ROADM A towards B, a
        flat-ripple amplifier, at ``tilt_db``."""
        document = json.loads(_MESH.read_text())
        document["elements"].append({
            "uid": self.TILTED, "type": "Edfa", "type_variety": "std_medium_gain",
            "operational": {"tilt_target": tilt_db},
        })
        for connection in document["connections"]:
            if (connection["from_node"], connection["to_node"]) == ("roadm A", "fiber (A → B)"):
                connection["to_node"] = self.TILTED
        document["connections"].append({"from_node": self.TILTED, "to_node": "fiber (A → B)"})
        path = directory / f"mesh_tilt_{tilt_db}.json"
        path.write_text(json.dumps(document))
        return path

    def test_a_tilt_target_moves_egn_as_it_moves_gnpy(self, tmp_path: Path) -> None:
        """Measured: the tilt moves the OSNR by +0.41 dB at 191.35 THz and
        -0.54 dB at 195.10 THz under both backends, which agree to 0.0002 dB
        on the SI comb's frequencies. Off the comb they differ by up to
        0.04 dB (195.45 THz): GNPy normalises the gain over the comb with the
        channel added to it, the EGN backend over the SI comb, and a channel
        far out on a 3 dB tilt pulls the average."""
        equipment = Path(str(_GNPY_EQUIPMENT))
        osnr: dict[tuple[float, str], list[float]] = {}
        for tilt in (0.0, 3.0):
            topology = self._topology(tmp_path, tilt)
            for backend in ("gnpy", "egn"):
                ctx = _context(topology, equipment, backend, tmp_path)
                path = _path(ctx, "trx A", "trx B")
                assert self.TILTED in path
                if backend == "egn":
                    responses = ctx._backend._models.frequency_response
                    assert (self.TILTED in responses) == (tilt != 0.0)
                osnr[tilt, backend] = [
                    asyncio.run(ctx._backend.compute_baseline(
                        path, "DP-QPSK", **_channel(f))).osnr_ase_db  # type: ignore[union-attr]
                    for f in _FREQUENCIES_HZ
                ]
        moved = {backend: np.subtract(osnr[3.0, backend], osnr[0.0, backend])
                 for backend in ("gnpy", "egn")}
        assert np.ptp(moved["gnpy"]) > 0.8
        on_comb = np.array([_on_si_comb(f) for f in _FREQUENCIES_HZ])
        assert moved["egn"][on_comb] == pytest.approx(moved["gnpy"][on_comb], abs=0.002)
        assert moved["egn"][~on_comb] == pytest.approx(moved["gnpy"][~on_comb], abs=0.05)


@needs_gnpy_library
class TestNeighboursAtTheirOwnFrequency:
    def test_cross_channel_nli_follows_the_neighbours_gain_deviation(
        self, profile_library: Path, tmp_path: Path,
    ) -> None:
        """Two neighbours equally far from the channel under test, one where
        the booster's gain is above its average and one where it is below,
        cause cross-channel NLI in the ratio of their powers squared in the
        fiber (Poggiolini 2014 Eq. 120: ∝ P_pump²). With the profiles ignored
        they are interchangeable."""
        egn = _context(_MESH, profile_library, "egn", tmp_path)
        backend = egn._backend
        path = _path(egn, "trx A", "trx B")
        profile = backend._link_plan(_link(backend, "roadm A", "roadm B")).profile
        assert profile is not None
        centre = 193.1e12
        spacings = 50e9 * np.arange(1, 37)
        (above,) = profile.fiber_offsets(centre + spacings)  # one fiber
        (below,) = profile.fiber_offsets(centre - spacings)
        k = int(np.argmax(np.abs(np.subtract(above, below))))
        assert abs(above[k] - below[k]) > 0.05  # not vacuous

        def nli(neighbour_hz: float | None) -> float:
            load = [] if neighbour_hz is None else [LitChannel(
                tuple(path), neighbour_hz, 32e9, 0.0, get_params("DP-QPSK").excess_kurtosis,
            )]
            baseline = asyncio.run(backend.compute_baseline(
                path, "DP-QPSK", **_channel(centre), line_load=load,
            ))
            assert baseline is not None
            return float(10 ** (-baseline.gsnr_db / 10))

        alone = nli(None)
        up = nli(centre + spacings[k]) - alone
        down = nli(centre - spacings[k]) - alone
        assert up / down == pytest.approx(10 ** (2 * (above[k] - below[k]) / 10), rel=1e-6)

        _ignore_profiles(backend)
        alone = nli(None)
        assert nli(centre + spacings[k]) - alone == pytest.approx(
            nli(centre - spacings[k]) - alone, rel=1e-9,
        )


def _gnpy_booster_after_propagation(gnpy: TapiContext, booster: str):
    """GNPy's booster on A → B after it propagated the SI comb as ROADM A
    hands it over (its -20 dBm per-channel target)."""
    from gnpy.core.info import create_input_spectral_information

    si = create_input_spectral_information(
        f_min=191.35e12, f_max=195.1e12, roll_off=0.15, baud_rate=32e9,
        spacing=50e9, tx_osnr=100.0, tx_power=1e-5,
    )
    element = copy.deepcopy(gnpy._backend.uid_map[booster])  # propagation mutates it
    element(si)
    return element


@needs_gnpy_library
class TestNoiseFigureWrites:
    BOOSTER = "Edfa_booster_roadm A_to_fiber (A → B)"

    def test_a_read_is_the_band_average(self, mesh_pair) -> None:
        """``nf0`` reads GNPy's nf_avg at the operating gain, not a channel's
        NF: the ripple is per channel."""
        gnpy, egn = mesh_pair
        assert self.BOOSTER in egn._backend._models.frequency_response
        element = _gnpy_booster_after_propagation(gnpy, self.BOOSTER)
        assert np.ptp(element.nf) > 0.3  # the ripple GNPy applies per channel
        band_average = float(np.mean(element.nf - element.interpol_nf_ripple))
        assert egn._backend.read_attribute(self.BOOSTER, "nf0") == pytest.approx(
            band_average, abs=1e-4,
        )

    def test_a_write_replaces_the_band_average_and_keeps_the_ripple(
        self, profile_library: Path, tmp_path: Path,
    ) -> None:
        ctx = _context(_MESH, profile_library, "egn", tmp_path)
        backend = ctx._backend
        route = _path(ctx, "trx A", "trx B")
        link_id = _link(backend, "roadm A", "roadm B")
        profile = backend._link_plan(link_id).profile
        assert profile is not None
        ripple_before = profile.rows[0].copy()  # the booster's NF ripple
        assert np.ptp(ripple_before) > 0.5

        backend.write_attribute(self.BOOSTER, "nf0", 6.0)
        assert backend.read_attribute(self.BOOSTER, "nf0") == 6.0
        plan = backend._link_plan(link_id)
        assert plan.amplifiers[0].noise_figure_db == 6.0
        assert plan.profile is not None
        np.testing.assert_array_equal(plan.profile.rows[0], ripple_before)

        # Each channel's ASE takes 6.0 dB plus the ripple at its frequency:
        # against the same write with the profiles ignored, the OSNR moves
        # with the ripple across the band.
        def osnr(f: float) -> float:
            baseline = asyncio.run(backend.compute_baseline(route, "DP-QPSK", **_channel(f)))
            assert baseline is not None
            return baseline.osnr_ase_db

        with_ripple = [osnr(f) for f in _FREQUENCIES_HZ]
        _ignore_profiles(backend)
        flat = [osnr(f) for f in _FREQUENCIES_HZ]
        assert np.ptp(np.subtract(with_ripple, flat)) > 0.2


@needs_gnpy_library
class TestThePlanFollowsWrites:
    FIBER = "fiber (A → B)"

    def test_a_fiber_write_rebuilds_the_profile(
        self, profile_library: Path, tmp_path: Path,
    ) -> None:
        """A fiber's loss moves the gain, hence the NF, of the amplifier
        after it: the link's plan, profile included, is rebuilt, and gives
        what a backend that never saw the old loss gives."""
        warm_ctx = _context(_MESH, profile_library, "egn", tmp_path)
        warm = warm_ctx._backend
        route = _path(warm_ctx, "trx A", "trx B")
        link_id = _link(warm, "roadm A", "roadm B")
        before = warm._link_plan(link_id)
        assert before.profile is not None
        warm.write_attribute(self.FIBER, "loss_coef", 0.25)
        after = warm._link_plan(link_id)
        assert after is not before and after.profile is not before.profile
        assert after.amplifiers[1].gain_db > before.amplifiers[1].gain_db

        cold = _context(_MESH, profile_library, "egn", tmp_path)._backend
        cold.write_attribute(self.FIBER, "loss_coef", 0.25)
        for f in _FREQUENCIES_HZ:
            ours = asyncio.run(warm.compute_baseline(route, "DP-QPSK", **_channel(f)))
            ref = asyncio.run(cold.compute_baseline(route, "DP-QPSK", **_channel(f)))
            assert ours == ref

    def test_context_caches_match_a_cold_recompute(
        self, profile_library: Path, tmp_path: Path,
    ) -> None:
        """Through admissions, a parameter write and a cut, every cached
        baseline equals a recomputation from cold plans and caches."""
        from tests.conftest import MeshRefs, tapi_end_point
        from twinlight.models.connectivity import ConnectivityService

        ctx = _context(_MESH, profile_library, "egn", tmp_path, nli_model="egn")
        refs = MeshRefs(ctx)
        ends = [("trx A", "trx C"), ("trx A", "trx B"), ("trx B", "trx C"), ("trx A", "trx C")]
        services = []
        for a, z in ends:
            svc = ConnectivityService.model_validate({"end-point": [
                tapi_end_point("a", refs.sip(a), "DP-16QAM"),
                tapi_end_point("z", refs.sip(z), "DP-16QAM"),
            ]})
            asyncio.run(ctx.add_service(svc))
            services.append(svc)

        def check() -> None:
            warm = {s.uuid: asyncio.run(ctx.get_or_compute_baseline(s)) for s in services}
            ctx._lit_channel_memo.clear()
            ctx._backend._link_plans.clear()
            ctx._backend._route_bands.clear()
            ctx._backend._route_lit_fibers.clear()
            for s in services:
                ctx.invalidate_baseline(s.uuid)
            cold = {s.uuid: asyncio.run(ctx.get_or_compute_baseline(s)) for s in services}
            assert cold == warm

        check()
        ctx.apply_element_overrides({self.FIBER: {"loss_coef": 0.24}})
        check()
        ctx.set_link_failed("fiber (B → C)", True)
        check()
