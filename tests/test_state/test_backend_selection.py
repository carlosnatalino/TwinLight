"""Tests for backend selection (M2).

Verifies:
* ``physics.backend`` defaults to ``"gnpy"`` and produces a working
  ``GnpyBackend`` (this is also implicitly covered by every other test —
  here we just assert the dispatch path explicitly),
* an unknown backend name in the config raises ``ValueError``,
* selecting ``"egn"`` raises a clear ``ImportError`` *until* M4 lands
  the implementation (and after M4 lands, this test will need an
  ``importorskip`` instead — flagged below),
* the ``--physics-backend`` CLI flag overrides the YAML value.
"""

from __future__ import annotations

import io
from pathlib import Path
from unittest.mock import patch

import pytest

from twinlight.cli import load_config
from twinlight.config import GnpyConfig, PhysicsConfig, TwinConfig
from twinlight.example_data import find_example_file
from twinlight.physics.backend import build_backend
from twinlight.physics.gnpy_backend import GnpyBackend

FIXTURES = Path(__file__).parent.parent / "fixtures"
# Resolved from the installed gnpy package — see tests/conftest.py.
_GNPY_EQUIPMENT = find_example_file("eqpt_config.json")


class TestPhysicsConfig:
    def test_default_backend_is_gnpy(self) -> None:
        cfg = PhysicsConfig()
        assert cfg.backend == "gnpy"

    def test_unknown_backend_rejected_by_pydantic(self) -> None:
        from pydantic import ValidationError

        with pytest.raises(ValidationError):
            PhysicsConfig(backend="random-walk")  # type: ignore[arg-type]

    def test_nli_model_defaults_to_the_corrected_model(self) -> None:
        assert PhysicsConfig().nli_model == "egn"
        assert PhysicsConfig(nli_model="gn").nli_model == "gn"

    def test_unknown_nli_model_rejected_by_pydantic(self) -> None:
        from pydantic import ValidationError

        with pytest.raises(ValidationError):
            PhysicsConfig(nli_model="ggn")  # type: ignore[arg-type]

    def test_nli_model_is_not_runtime_mutable(self) -> None:
        """Startup-only, like physics.backend: a baseline computed before a
        switch would otherwise sit in the caches next to one after it."""
        from twinlight.state.twin_overrides import TWIN_ALLOWED, TwinOverrideError, validate

        assert "physics.nli_model" not in TWIN_ALLOWED
        with pytest.raises(TwinOverrideError, match="not runtime-mutable"):
            validate({"physics.nli_model": "gn"})


class TestNliModelSelection:
    def _config(self, backend: str, nli_model: str) -> TwinConfig:
        if _GNPY_EQUIPMENT is None:
            pytest.skip("gnpy is not installed with its example-data equipment library")
        return TwinConfig(
            gnpy=GnpyConfig(
                topology=FIXTURES / "edfa_example_network.json",
                equipment=_GNPY_EQUIPMENT,
            ),
            physics=PhysicsConfig(backend=backend, nli_model=nli_model),  # type: ignore[arg-type]
        )

    @pytest.mark.parametrize("nli_model", ["egn", "gn"])
    def test_the_egn_backend_takes_it(self, nli_model: str) -> None:
        assert build_backend(self._config("egn", nli_model)).nli_model == nli_model

    def test_the_gnpy_backend_ignores_it(self) -> None:
        """GNPy has no modulation-format correction: both settings propagate
        the same comb through the same GNPy model."""
        import asyncio

        from twinlight.state.context import TapiContext

        def gsnr(nli_model: str) -> float:
            ctx = TapiContext(self._config("gnpy", nli_model))
            assert not hasattr(ctx._backend, "nli_model")
            (path, *_) = ctx.candidate_paths("trx Brest_1", "trx Morlaix_1")
            baseline = asyncio.run(ctx._backend.compute_baseline(
                path, "DP-QPSK", centre_frequency_hz=193.1e12, media_channel_width_hz=50e9,
                launch_power_dbm=0.0,
            ))
            assert baseline is not None and baseline.status is None
            return baseline.gsnr_db

        assert gsnr("egn") == gsnr("gn")


class TestBuildBackend:
    def _gnpy_config(self) -> TwinConfig:
        if _GNPY_EQUIPMENT is None:
            pytest.skip("gnpy is not installed with its example-data equipment library")
        return TwinConfig(
            gnpy=GnpyConfig(
                topology=FIXTURES / "edfa_example_network.json",
                equipment=_GNPY_EQUIPMENT,
            ),
        )

    def test_gnpy_dispatch_returns_gnpybackend(self) -> None:
        cfg = self._gnpy_config()
        assert cfg.physics.backend == "gnpy"
        backend = build_backend(cfg)
        assert isinstance(backend, GnpyBackend)
        assert backend.name == "gnpy"
        assert backend.available is True

    def test_egn_dispatch_returns_egnbackend(self) -> None:
        from twinlight.physics.egn_backend import EgnBackend

        cfg = self._gnpy_config()
        cfg.physics.backend = "egn"
        backend = build_backend(cfg)
        assert isinstance(backend, EgnBackend)
        assert backend.name == "egn"
        assert backend.available is True


class TestCliOverride:
    def _argv(self, *args: str) -> list[str]:
        return [
            "--topology", str(FIXTURES / "edfa_example_network.json"),
            *args,
        ]

    def test_default_when_flag_not_passed(self) -> None:
        cfg = load_config(self._argv())
        assert cfg.physics.backend == "gnpy"

    def test_cli_flag_sets_backend(self) -> None:
        cfg = load_config(self._argv("--physics-backend", "egn"))
        assert cfg.physics.backend == "egn"

    def test_cli_flag_rejects_unknown_value(self) -> None:
        # argparse should reject anything outside choices=[gnpy, egn].
        with patch("sys.stderr", new_callable=io.StringIO), pytest.raises(SystemExit):
            load_config(self._argv("--physics-backend", "manakov"))

    def test_nli_model_flag(self) -> None:
        assert load_config(self._argv()).physics.nli_model == "egn"
        assert load_config(self._argv("--nli-model", "gn")).physics.nli_model == "gn"
        with patch("sys.stderr", new_callable=io.StringIO), pytest.raises(SystemExit):
            load_config(self._argv("--nli-model", "ggn"))
