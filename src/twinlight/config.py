"""Pydantic configuration models for TwinLight, the optical network digital twin.

Hierarchy:
    TwinConfig (root)
    ├── gnpy: GnpyConfig
    ├── server: ServerConfig
    ├── simulation: SimulationConfig
    ├── transients: TransientsConfig
    │   ├── edfa_reservoir: EdfaReservoirConfig
    │   ├── polarization: PolarizationConfig
    │   ├── phase_noise: PhaseNoiseConfig
    │   └── environmental: EnvironmentalConfig
    ├── rmsa: RmsaConfig
    ├── fec: FecConfig
    │   ├── threshold: FecThresholdConfig
    │   └── hard_decision: HardDecisionFecConfig
    ├── spectrum: SpectrumConfig
    ├── streaming: StreamingConfig
    └── logging: LoggingConfig
"""

from __future__ import annotations

import re
from enum import Enum
from pathlib import Path
from typing import Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, SettingsConfigDict

from twinlight import auth as _auth
from twinlight.auth import ApiToken


class ClockMode(str, Enum):
    WALL = "wall"
    ACCELERATED = "accelerated"
    STEP = "step"


class LogLevel(str, Enum):
    DEBUG = "DEBUG"
    INFO = "INFO"
    WARNING = "WARNING"
    ERROR = "ERROR"
    CRITICAL = "CRITICAL"


# -- GNPy section ----------------------------------------------------------

class GnpyConfig(BaseModel):
    """References to external GNPy JSON files."""

    model_config = ConfigDict(extra="forbid")

    topology: Path
    equipment: Path | None = None
    sim_params: Path | None = None
    extra_equipment: list[Path] = Field(default_factory=list)
    extra_config: list[Path] = Field(default_factory=list)
    no_insert_edfas: bool = False


# -- Server section ---------------------------------------------------------

#: The variable that replaces ``server.cors_origins``: a comma-separated list.
CORS_ORIGINS_ENV_VAR = "TWINLIGHT_CORS_ORIGINS"

# scheme "://" host [":" port], nothing after: RFC 3986 §3.1 scheme, a
# reg-name or IPv4 address, or an IP literal in brackets (§3.2.2).
_ORIGIN_RE = re.compile(
    r"([A-Za-z][A-Za-z0-9+.-]*)://"
    r"([A-Za-z0-9._~!$&'()*+,;=%-]+|\[[0-9A-Fa-f:.]+\])"
    r"(?::([0-9]{1,5}))?"
)
_DEFAULT_PORTS = {"http": 80, "https": 443}


def check_origin(origin: str) -> str:
    """``origin`` if a browser can send it as an ``Origin``, else ValueError.

    CORS compares the ``Origin`` request header with each allowed origin as
    a string, and a browser sends the ASCII serialisation of RFC 6454
    §6.2: ``scheme://host[:port]``, scheme and host in lowercase, the port
    left out when it is the scheme's default, and no path, not even a
    trailing slash. An entry in any other form would never match, so it is
    refused here rather than ignored. ``*`` allows every origin: the
    middleware sends no ``Access-Control-Allow-Credentials``, which is what
    the Fetch standard forbids ``*`` with (the bearer token travels in an
    ``Authorization`` header the page sets, not as a browser credential).
    """
    if origin == "*":
        return origin
    match = _ORIGIN_RE.fullmatch(origin)
    if match is None:
        raise ValueError(
            f"{origin!r} is not an origin: write scheme://host[:port], "
            "with no path, query or trailing slash"
        )
    scheme, host, port = match.groups()
    serialised = f"{scheme.lower()}://{host.lower()}"
    if port is not None:
        if not 0 < int(port) <= 65535:
            raise ValueError(f"{origin!r}: port {port} is outside 1-65535")
        if int(port) != _DEFAULT_PORTS.get(scheme.lower()):
            serialised += f":{int(port)}"
    if serialised != origin:
        raise ValueError(
            f"{origin!r}: a browser sends this origin as {serialised!r} "
            "(RFC 6454 §6.2), and CORS compares the two as strings; write that"
        )
    return origin


def parse_cors_origins(value: str) -> list[str]:
    """The origins of a ``TWINLIGHT_CORS_ORIGINS`` value.

    Comma-separated; whitespace around an entry is trimmed and empty entries
    are skipped. Every entry must pass :func:`check_origin`, and at least
    one must be given: the variable replaces the configured list, so one
    that names nothing would quietly block the web UI.
    """
    origins = [entry.strip() for entry in value.split(",") if entry.strip()]
    if not origins:
        raise ValueError(
            f"{CORS_ORIGINS_ENV_VAR} names no origin; unset it to use "
            "server.cors_origins from the config file"
        )
    errors = []
    for origin in origins:
        try:
            check_origin(origin)
        except ValueError as exc:
            errors.append(str(exc))
    if errors:
        raise ValueError(f"Invalid {CORS_ORIGINS_ENV_VAR}:\n  " + "\n  ".join(errors))
    return origins


class _ServerSettings(BaseSettings):
    """Environment-and-dotenv source of ``TWINLIGHT_CORS_ORIGINS``.

    The same precedence as the API tokens (``twinlight.auth``): the process
    environment over the dotenv file, an empty variable treated as unset.
    """

    model_config = SettingsConfigDict(
        env_prefix="TWINLIGHT_",
        env_file_encoding="utf-8",
        env_ignore_empty=True,
        extra="ignore",
    )

    cors_origins: str | None = None


def load_cors_origins(env_file: Path | None = None) -> list[str] | None:
    """``TWINLIGHT_CORS_ORIGINS`` from the environment or ``env_file``, parsed.

    None when it is unset (or empty): the config file's list then applies.
    ``env_file`` defaults to ``./.env``.
    """
    # The default file is looked up per call, as twinlight.auth does, so
    # the test suite can point it away from a developer's own.
    settings = _ServerSettings(_env_file=env_file or _auth.DEFAULT_ENV_FILE)
    raw = settings.cors_origins
    return None if raw is None else parse_cors_origins(raw)


class ServerConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rest_host: str = "0.0.0.0"
    rest_port: int = 8080
    grpc_port: int = 50051
    cors_origins: list[str] = Field(
        default_factory=lambda: ["http://localhost:3000"],
        description=(
            "Origins a browser page may call the REST API from (CORS), each "
            "scheme://host[:port]. TWINLIGHT_CORS_ORIGINS replaces the list."
        ),
    )
    restconf_root: str = Field(
        default="/restconf",
        description=(
            "RESTCONF root resource (RFC 8040 §3.1). The T-API modules are "
            "served under {restconf_root}/data/... only, and the root is "
            "advertised at /.well-known/host-meta for clients to discover. "
            "An empty string puts the API resource at / and the data "
            "resource at /data/...; host-meta then names the root as the "
            "absolute URI the request reached (http://host:port), whose "
            "path is empty."
        ),
    )

    @field_validator("cors_origins")
    @classmethod
    def _check_cors_origins(cls, value: list[str]) -> list[str]:
        """Each origin as a browser sends it (see :func:`check_origin`)."""
        errors = []
        for origin in value:
            try:
                check_origin(origin)
            except ValueError as exc:
                errors.append(str(exc))
        if errors:
            raise ValueError("; ".join(errors))
        return value

    @field_validator("restconf_root")
    @classmethod
    def _check_restconf_root(cls, value: str) -> str:
        """A root is "" or an absolute path with no trailing slash.

        RFC 8040 §3.1 lets a server pick any root, so this is validated
        rather than fixed — but a malformed one would silently produce
        unroutable paths like ``restconf/data`` or ``/restconf//data``.
        """
        if value == "":
            return value
        if not value.startswith("/"):
            raise ValueError(
                f"restconf_root must start with '/' (got {value!r})"
            )
        return value.rstrip("/")


# -- Simulation section -----------------------------------------------------

class SimulationConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    clock_mode: ClockMode = ClockMode.WALL
    time_scale: float = Field(default=1.0, gt=0)
    auto_snapshot_interval: int = Field(default=60, ge=0)
    snapshot_dir: Path = Path("snapshots/")
    # The checkpoint is written on graceful shutdown and picked up again on the
    # next start, so a twin survives a restart without anyone asking it to.
    # It is a single well-known file, distinct from the timestamped snapshots
    # that POST /admin/snapshot writes into the same directory.
    checkpoint_file: str = Field(default="checkpoint.json", min_length=1)
    auto_checkpoint: bool = True


# -- Transient model sections -----------------------------------------------
# Defaults and citations: literature/deep research/
#   "Analytical Models for Time-Varying Optical Impairments in WDM Systems - A Digital Twin Foundation.md"

class EdfaReservoirConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    tau_ms: float = Field(
        default=10.0, gt=0,
        description=(
            "Erbium metastable lifetime [ms]. "
            "Sun-Saleh-Zyskind 1997, Electron. Lett. vol. 33. "
            "The excursion's magnitude is not a knob: it follows from the "
            "channel counts before and after the event (Sun, Zyskind & "
            "Srivastava, IEEE JSTQE 3(4):991, 1997)."
        ),
    )
    tau_add_factor: float = Field(
        default=0.001, gt=0,
        description=(
            "tau_e/tau ratio for channel-add events. "
            "Bononi-Rusch JLT 1998 Eq. 29: ~1-10 us."
        ),
    )
    tau_drop_factor: float = Field(
        default=0.01, gt=0,
        description=(
            "tau_e/tau ratio for channel-drop events. "
            "Bononi-Rusch JLT 1998 Eq. 29: ~100-500 us."
        ),
    )
    solver_method: str = "RK45"
    solver_max_step_ms: float = Field(default=0.1, gt=0)


class PolarizationConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    pmd_coeff_ps_per_sqrt_km: float = Field(
        default=0.04, ge=0,
        description="PMD coefficient [ps/√km]. Default: ITU-T G.652 SSMF (Gordon-Kogelnik, PNAS 2000).",
    )
    # --- PDL: hinge model of Zarkosvky & Shtaif, Opt. Lett. 45(5):1224 (2020),
    #     Eqs. 3-5; OSNR-penalty usage per D'Amico OFC 2023 / Miotto OFC 2025.
    pdl_per_roadm_db: float = Field(
        default=0.5, ge=0,
        description="Mean of the per-ROADM/WSS Maxwell-distributed PDL [dB]; each hinge draws an individual value seeded by its UID (Miotto OFC 2025). Default: D'Amico OFC 2023 measured 0.2-0.8 dB per WSS.",
    )
    pdl_per_edfa_db: float = Field(
        default=0.1, ge=0,
        description="Mean of the per-EDFA Maxwell-distributed PDL [dB]; each hinge draws an individual value seeded by its UID. Default: small residual PDL of an inline amplifier.",
    )
    sop_drift_rate_rad_per_s: float = Field(
        default=1000.0, ge=0,
        description="SOP drift rate [rad/s]. Default: ~1 krad/s buried fiber (Czegledi et al., Scientific Reports 2016).",
    )
    pmd_drift_period_s: float = Field(
        default=90.0, gt=0,
        description="SOP drift cycle period [s] for PMD random-walk time variation. Default: field-timescale approximation.",
    )
    pmd_drift_amplitude: float = Field(
        default=0.1, ge=0, le=1.0,
        description="Per-fiber PMD drift amplitude as fraction of baseline (e.g. 0.1 = 10%). Default: Analytical Models §5.",
    )
    sop_drift_period_s: float = Field(
        default=300.0, gt=0,
        description="Base period [s] over which each hinge's SOP alignment cosθ sweeps [-1,1] as fiber birefringence drifts. Each hinge is detuned by a small UID-dependent factor (±25%) so periods are incommensurate and the joint alignment space is ergodically covered. Default: minutes-scale.",
    )
    ase_distribution: Literal["distributed", "rx", "tx"] = Field(
        default="distributed",
        description="ASE injection assumption for the PDL/OSNR interplay (D'Amico OFC 2023): 'distributed' = equal ASE at each path EDFA (Miotto OFC 2025); 'rx' = all ASE at receiver (worst case); 'tx' = all ASE at transmitter (OSNR conserved).",
    )


class PhaseNoiseConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    tx_linewidth_hz: float = Field(
        default=100_000.0, ge=0,
        description="Transmitter laser linewidth [Hz]. Default: typical 100 kHz for coherent (Henry, IEEE JQE 1982; Analytical Models §4).",
    )
    lo_linewidth_hz: float = Field(
        default=100_000.0, ge=0,
        description="Local oscillator linewidth [Hz]. Default: same as Tx for balanced EEPN (Shieh-Ho, Opt. Express 2008).",
    )
    linewidth_variation_period_s: float = Field(
        default=120.0, gt=0,
        description="Period [s] of linewidth time variation (laser aging/thermal). Default: minutes-scale drift.",
    )
    linewidth_variation_amplitude: float = Field(
        default=0.1, ge=0, le=1.0,
        description="Linewidth variation ±fraction (e.g. 0.1 = ±10%). Default: Analytical Models §4.",
    )


class EnvironmentalConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    temp_variation_c: float = Field(
        default=5.0, ge=0,
        description="Ambient temperature variation [°C] over diurnal cycle. Default: typical daily swing.",
    )
    temp_cycle_period_s: float = Field(
        default=86400.0, gt=0,
        description="Diurnal cycle period [s]. Default: 24 h.",
    )
    timezone_offset: float = Field(
        default=0.0,
        description="Hours to shift diurnal cycle relative to wall clock",
    )
    # Kato, Koyano & Nishimura, Opt. Lett. 25(16):1156 (2000) measure negative
    # coefficients, -0.0005 (dispersion-flattened) to -0.0038 (large-core
    # NZ-DSF), and give no G.652 value; see PHYSICS.md § Known limitations.
    cd_temp_coeff_ps_nm_km_c: float = Field(
        default=-0.0015,
        description="dD/dT [ps/(nm·km·°C)]; negative: dispersion falls as the fiber warms. Default: within the range Kato et al. Opt. Lett. 2000 measured (-0.0005 to -0.0038), which has no G.652 value.",
    )
    alpha_temp_coeff_db_km_c: float = Field(
        default=2e-4, ge=0,
        description="dα/dT [dB/(km·°C)] of each span; the OSNR loses one span's change under output-power control. Default: deployed G.652 fiber, no recorded source.",
    )


class TransientsConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    edfa_reservoir: EdfaReservoirConfig = Field(default_factory=EdfaReservoirConfig)
    polarization: PolarizationConfig = Field(default_factory=PolarizationConfig)
    phase_noise: PhaseNoiseConfig = Field(default_factory=PhaseNoiseConfig)
    environmental: EnvironmentalConfig = Field(default_factory=EnvironmentalConfig)


# -- RMSA section -----------------------------------------------------------

class RmsaConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    k_shortest_paths: int = Field(default=3, ge=1)
    qot_margin_db: float = Field(default=1.5, ge=0)
    default_guardband_slots: int = Field(default=1, ge=0)


# -- FEC section ------------------------------------------------------------
# Two independent post-FEC BER models, reported side by side as separate
# KPIs; physics in physics/fec.py, rationale in docs/PHYSICS.md § 3.

class FecThresholdConfig(BaseModel):
    """Threshold ("cliff") model: error-free below a pre-FEC BER limit."""

    model_config = ConfigDict(extra="forbid")

    pre_fec_ber_threshold: float = Field(
        default=3.8e-3, gt=0, lt=0.5,
        description=(
            "Pre-FEC BER the code corrects to the output floor. Default: the "
            "7%-overhead HD-FEC limit the modulation table's required GSNRs "
            "are quoted against. Others in use: 1.22e-2 for 400ZR CFEC (OIF "
            "400ZR IA), 2.0e-2 for oFEC (OpenROADM MSA)."
        ),
    )
    post_fec_ber_floor: float = Field(
        default=1e-15, gt=0, lt=1,
        description=(
            "Post-FEC BER reported below the threshold: the output BER the "
            "code is specified at. Default: 1e-15, the usual OTN target."
        ),
    )


class HardDecisionFecConfig(BaseModel):
    """A t-error-correcting block code with bounded-distance decoding.

    ``symbol_bits`` is m for a Reed-Solomon code over GF(2^m), or 1 for a
    binary code such as BCH.
    """

    model_config = ConfigDict(extra="forbid")

    n: int = Field(
        default=255, ge=2,
        description="Code length [symbols]. Default: RS(255,239), the ITU-T G.709 GFEC.",
    )
    k: int = Field(default=239, ge=1, description="Information length [symbols].")
    t: int = Field(default=8, ge=1, description="Correctable symbol errors per codeword.")
    symbol_bits: int = Field(default=8, ge=1, le=16, description="Bits per code symbol (m).")

    @model_validator(mode="after")
    def _check_code(self) -> HardDecisionFecConfig:
        """Reject parameters no block code can have.

        The Singleton bound (d ≤ n - k + 1) caps t at (n - k) / 2 for any
        code, and an RS code over GF(2^m) is at most 2^m - 1 symbols long.
        """
        if self.k >= self.n:
            raise ValueError(f"k must be less than n (got n={self.n}, k={self.k})")
        if 2 * self.t > self.n - self.k:
            raise ValueError(
                f"t={self.t} exceeds the Singleton bound (n-k)/2 = {(self.n - self.k) / 2}"
            )
        if self.symbol_bits > 1 and self.n > 2**self.symbol_bits - 1:
            raise ValueError(
                f"an RS code over GF(2^{self.symbol_bits}) has n ≤ "
                f"{2**self.symbol_bits - 1} (got n={self.n})"
            )
        return self


class FecConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    threshold: FecThresholdConfig = Field(default_factory=FecThresholdConfig)
    hard_decision: HardDecisionFecConfig = Field(default_factory=HardDecisionFecConfig)


# -- Spectrum section -------------------------------------------------------

class SpectrumConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    num_slots: int = Field(default=768, ge=1)
    slot_width_ghz: float = Field(default=6.25, gt=0)
    center_frequency_thz: float = Field(default=193.1, gt=0)


# -- Streaming section ------------------------------------------------------
# The T-API v2.6.0 performance-measurement stream over gNMI (TR-548 §6).
# Served on server.grpc_port; discovered at
# {server.restconf_root}/data/tapi-common:context/tapi-streaming:stream-context.

_CONNECTION_ADDRESS = re.compile(r"^grpc://[^\s/:]+:[0-9]{1,5}$|^grpc://\[[0-9a-fA-F:.]+\]:[0-9]{1,5}$")


class StreamingConfig(BaseModel):
    """The measurement stream's log, cadence and address.

    Authentication is twin-wide, not per interface: see ``api_tokens``.
    """

    model_config = ConfigDict(extra="forbid")

    sample_interval_s: float = Field(
        default=1.0, gt=0,
        description=(
            "Seconds between samples. Every tick takes one OPM sample of every "
            "connectivity service and logs one record per OAM job, whether or "
            "not a client is subscribed."
        ),
    )
    record_retention_min: int = Field(
        default=5, ge=1,
        description=(
            "Minutes a record stays in the truncated log, and so how long a "
            "client may be disconnected and still resume without loss (TR-548 "
            "ST-6.4). Published as the stream type's record-retention."
        ),
    )
    advertised_address: str = Field(
        default="",
        description=(
            "connection-address published on the available-stream, in the "
            "grpc://<host>:<port> form TR-548 §6.3.1 asks for. Empty derives it "
            "from this host's FQDN and server.grpc_port; set it when clients "
            "reach the twin through another name or a mapped port."
        ),
    )

    @field_validator("advertised_address")
    @classmethod
    def _check_address(cls, value: str) -> str:
        if value and not _CONNECTION_ADDRESS.match(value):
            raise ValueError(
                f"advertised_address must be grpc://<host>:<port> (got {value!r})"
            )
        return value


# -- Logging section --------------------------------------------------------

class LoggingConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    level: LogLevel = LogLevel.INFO
    format: str = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"


# -- Physics backend section ------------------------------------------------

class PhysicsConfig(BaseModel):
    """Selects which propagation engine computes QoT baselines.

    ``gnpy`` (default): split-step propagation via the gnpy 3.x library;
    needs ``gnpy.equipment`` to be configured.
    ``egn``: the closed-form GN/EGN kernel in ``physics/egn_kernel.py``.
    Self-contained — no extra install, and no equipment file required.

    ``nli_model`` selects the kernel's NLI model under the ``egn`` backend;
    the ``gnpy`` backend ignores it.

    Selection is a startup choice: once the process is running, all
    baselines come from the same backend and NLI model, and a snapshot
    taken under one cannot be restored under another.
    """

    model_config = ConfigDict(extra="forbid")

    backend: Literal["gnpy", "egn"] = "gnpy"
    nli_model: Literal["egn", "gn"] = Field(
        default="egn",
        description=(
            "NLI model of the egn backend. 'egn': the GN model with the "
            "closed-form modulation-format correction of the cross-channel "
            "NLI (Semrau et al., JLT 2019, Eq. 15 without ISRS), so QPSK "
            "neighbours cause less NLI than 16QAM and 64QAM ones. 'gn': the "
            "plain incoherent GN model, which GNPy's gn_model_analytic "
            "computes. Ignored by the gnpy backend."
        ),
    )


# -- Root config ------------------------------------------------------------

class TwinConfig(BaseModel):
    """Root validated configuration for TwinLight, the optical network digital twin."""

    model_config = ConfigDict(extra="forbid")

    gnpy: GnpyConfig
    server: ServerConfig = Field(default_factory=ServerConfig)
    simulation: SimulationConfig = Field(default_factory=SimulationConfig)
    transients: TransientsConfig = Field(default_factory=TransientsConfig)
    rmsa: RmsaConfig = Field(default_factory=RmsaConfig)
    fec: FecConfig = Field(default_factory=FecConfig)
    spectrum: SpectrumConfig = Field(default_factory=SpectrumConfig)
    physics: PhysicsConfig = Field(default_factory=PhysicsConfig)
    streaming: StreamingConfig = Field(default_factory=StreamingConfig)
    logging: LoggingConfig = Field(default_factory=LoggingConfig)
    restore_path: Path | None = Field(default=None, exclude=True)
    # Set by --reset. Startup state is decided entirely in cli.py, but the file
    # operation the flag implies (moving an existing checkpoint aside) belongs
    # with the other startup side effects in main.py, not in a config loader.
    reset: bool = Field(default=False, exclude=True)
    # The accepted API tokens. Never from YAML: cli.load_config() reads them
    # from TWINLIGHT_API_TOKENS or a .env file (see twinlight.auth). Empty
    # means authentication is off. Excluded from dumps and repr so a config
    # that is logged or serialised never carries a secret.
    api_tokens: tuple[ApiToken, ...] = Field(default=(), exclude=True, repr=False)

    def checkpoint_path(self) -> Path:
        """Absolute-ish path of the shutdown checkpoint."""
        return self.simulation.snapshot_dir / self.simulation.checkpoint_file
