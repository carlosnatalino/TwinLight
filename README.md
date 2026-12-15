<div align="center">

<picture>
  <source srcset="docs/assets/twinlight-logo-dark.svg" media="(prefers-color-scheme: dark)">
  <img src="docs/assets/twinlight-logo.svg" alt="TwinLight" width="360">
</picture>

**A multi-timescale digital twin of an optical network, behind standard T-API interfaces.**

[![CI](https://github.com/carlosnatalino/TwinLight/actions/workflows/ci.yml/badge.svg)](https://github.com/carlosnatalino/TwinLight/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.12](https://img.shields.io/badge/python-3.12-blue.svg)](https://www.python.org/downloads/release/python-3120/)
[![T-API v2.6.0](https://img.shields.io/badge/T--API-v2.6.0-0b7285.svg)](https://www.opennetworking.org/)
[![Physics: GNPy | GN-model](https://img.shields.io/badge/physics-GNPy%20%7C%20GN--model-6741d9.svg)](https://gnpy.readthedocs.io/)

</div>

---

TwinLight is an optical network **digital twin**: it loads a GNPy network
description, computes a physics-based quality-of-transmission (QoT) baseline for
every lightpath, layers four literature-grounded models of *time-varying*
impairments on top, and exposes the result through the interfaces a real optical
domain controller would offer — [T-API v2.6.0][tapi] REST, the T-API
performance-measurement stream over gNMI (TR-548), and a Prometheus metrics
endpoint.

The result behaves like an optical domain controller you can experiment against:
useful for validating SDN control logic, running what-if and failure scenarios,
generating labelled monitoring data for machine-learning studies, and
reproducible network-planning research.

**What makes it a *multi-timescale* twin.** Most optical network simulators give
a single static QoT figure per lightpath. TwinLight combines two regimes in one
model:

| Timescale | What it captures | How |
|-----------|------------------|-----|
| **Slow / static** | Per-lightpath QoT baseline (GSNR, OSNR, CD, PMD, latency) | GNPy split-step propagation, or a self-contained closed-form GN/EGN kernel |
| **Fast / transient** | µs-to-diurnal fluctuations of those same metrics | Four analytical impairment models composed over the baseline (see [Physics](#physics)) |

Every OPM read — REST response, gNMI stream record, or Prometheus scrape — is evaluated
at the current wall-clock time, so a subscriber sees a signal that *moves* the
way a deployed coherent receiver's telemetry moves.

## Table of contents

- [Table of contents](#table-of-contents)
- [Feature overview](#feature-overview)
- [Quick start with Docker Compose](#quick-start-with-docker-compose)
- [Local installation (development)](#local-installation-development)
- [Usage](#usage)
  - [Run the twin](#run-the-twin)
  - [Create a connectivity service](#create-a-connectivity-service)
  - [Populate the twin with demo services](#populate-the-twin-with-demo-services)
  - [Stream live OPM](#stream-live-opm)
  - [Rehearse soft failures](#rehearse-soft-failures)
  - [Drive the transparent controller](#drive-the-transparent-controller)
  - [Checkpoint and restore](#checkpoint-and-restore)
  - [Require API tokens](#require-api-tokens)
- [Architecture](#architecture)
- [Physics](#physics)
  - [QoT baseline](#qot-baseline)
  - [Time-varying impairments](#time-varying-impairments)
  - [Modulation formats](#modulation-formats)
- [Configuration](#configuration)
- [Example scenarios and GNPy reference data](#example-scenarios-and-gnpy-reference-data)
- [Development](#development)
- [Documentation](#documentation)
- [Citing TwinLight](#citing-twinlight)
- [References](#references)
  - [Physical-layer transients](#physical-layer-transients)
  - [QoT and propagation models](#qot-and-propagation-models)
  - [Digital twins and optical network emulation](#digital-twins-and-optical-network-emulation)
  - [Standards and specifications](#standards-and-specifications)
  - [Software this project builds on](#software-this-project-builds-on)
- [License and acknowledgements](#license-and-acknowledgements)

## Feature overview

- **T-API v2.6.0 northbound** — context, topology, connectivity-service CRUD,
  path computation, physical inventory and photonic-media spectrum, over
  RESTCONF (RFC 8040): standard response bodies, the RFC 8040 §7 error tags,
  64-bit numbers as JSON strings (RFC 7951 §6.1),
  `HEAD` and `OPTIONS` everywhere, the datastore and YANG library, and
  `application/yang-data+json`. What does and does not conform is in
  [docs/TAPI_COMPLIANCE.md](docs/TAPI_COMPLIANCE.md#27-rfc-8040-and-rfc-7951-conformance-matrix).
- **Two interchangeable physical-layer backends** — GNPy split-step propagation
  (default) or a dependency-free closed-form GN/EGN kernel, selected at startup.
- **Four time-varying impairment models** — EDFA gain-reservoir transients,
  polarization (PMD drift + PDL hinge model), equalization-enhanced phase noise,
  and environmental/thermal drift, each traceable to a published formulation.
- **QoT-aware RMSA** — k-shortest-path routing ranked by fiber length as GNPy
  ranks it, first-fit spectrum assignment on a 6.25 GHz flexi-grid, and
  admission control against the required GSNR of the modulation format,
  choosing the densest format that closes the link when none is requested.
- **Streaming telemetry** — the T-API v2.6.0 performance-measurement stream of
  TR-548 over gNMI: discovered through `tapi-streaming:stream-context`, one
  protobuf `MeasurementDetails` record per service per tick under the service's
  `tapi-oam` job, a truncated log that lets a client resume after a dropped
  connection.
- **Optional token authentication** — set `TWINLIGHT_API_TOKENS` in the
  environment or a `.env` file and every REST request and gNMI call needs one
  of those bearer tokens; leave it unset and both interfaces stay open.
- **Observability out of the box** — Prometheus `/metrics` plus a provisioned
  Grafana dashboard in the Compose stack.
- **Web UI** — a React SPA for topology, services, spectrum occupancy, path
  computation and live OPM charts. The Topology page draws the network at its
  nodes' geographic positions, which the twin serves in the standard T-API
  equipment `geolocation` from the GNPy topology's coordinates.
- **A fully transparent optical domain controller** — besides the abstracted
  T-API view, every element and every modelled parameter (span loss, connector
  loss, dispersion, PMD; amplifier gain, tilt, VOAs, NF, saturation power; ROADM
  targets; the transient, RMSA and FEC model parameters) is one data tree under
  `/transparent`, addressed with ns-3-style paths independently of T-API objects,
  over a RESTCONF-shaped protocol with running/candidate/startup datastores,
  YANG Patch transactions, ETags, and a QoT what-if before you commit.
- **Path-addressed parameter changes and soft failures** — set or shift span
  loss, amplifier gain/NF/tilt and ROADM targets in atomic batches addressed
  with ns-3-style parameter paths; the `twinlight-soft-failure` client drifts
  them gradually (linear, accelerating, saturating, sigmoid or stepped) on a
  timeline it keeps itself.
- **Reproducibility** — snapshot/restore of the full connectivity and spectrum
  state, so an experiment can be re-run from a known checkpoint.

## Quick start with Docker Compose

The Compose stack is the recommended way to run TwinLight. It builds the twin,
the web UI, and a pre-provisioned Prometheus + Grafana pair, and needs nothing
installed beyond Docker.

```bash
git clone https://github.com/carlosnatalino/TwinLight.git
cd TwinLight
docker compose up --build
```

That is the whole setup. The GNPy reference topologies are provisioned inside
the image during the build (see [below](#example-scenarios-and-gnpy-reference-data)),
so there is no manual download step.

Once the stack reports healthy:

| URL | What you get |
|-----|--------------|
| <http://localhost:5173> | Web UI — topology, services, spectrum, live OPM |
| <http://localhost:8080/health> | Twin health check |
| <http://localhost:8080/docs> | Interactive OpenAPI documentation |
| <http://localhost:8080/restconf/data/tapi-common:context> | T-API context — the northbound entry point |
| <http://localhost:8080/metrics> | Prometheus exposition |
| <http://localhost:9090> | Prometheus UI |
| <http://localhost:3000> | Grafana (`admin` / `admin`); the dashboard is provisioned in the *TwinLight* folder and starred, so it appears under *Starred* on the home page |
| `localhost:50051` | gNMI: the T-API measurement stream (discover it at `/restconf/data/tapi-common:context/tapi-streaming:stream-context`); from the host, run `twinlight-client --gnmi-target localhost:50051`, since the advertised `grpc://twin:50051` resolves only inside the Compose network |

T-API is served under the RESTCONF root only, `/restconf/data/…` by default.
The root is configurable (`server.restconf_root`) and advertised at
`/.well-known/host-meta`, which the bundled clients read instead of assuming
`/restconf`; releases before this one also answered at a bare `/data/…`, and
[docs/API.md](docs/API.md#migrating-from-earlier-releases) maps the old paths,
bodies and status codes to the new ones.

The default scenario is **CORONET CONUS** — a 75-ROADM US continental backbone
with 198 fiber spans. To run the small two-site scenario instead:

```bash
docker compose run --rm --service-ports twin \
    twinlight --config /app/examples/twin_config.yaml --rest-host 0.0.0.0
```

`./snapshots/` is mounted from the host, so both the shutdown checkpoint and any
`POST /admin/snapshot` files survive container rebuilds. `docker compose down`
sends SIGTERM, so the twin checkpoints itself and the next `up` resumes where it
left off. To start clean instead, add `--reset`:

```bash
docker compose run --rm --service-ports twin \
    twinlight --config /app/examples/coronet_conus_config.yaml --rest-host 0.0.0.0 --reset
```

```bash
docker compose down          # stop the stack, keep Prometheus/Grafana volumes
docker compose down -v       # stop and discard the metric history too
```

The twin allows the web UI's origin through `TWINLIGHT_CORS_ORIGINS`, which
the Compose file derives from `TWINLIGHT_UI_PORT`, so the UI keeps working on
another port; set the variable in `.env` to allow other origins
([docs/CONFIGURATION.md](docs/CONFIGURATION.md#server--listening-sockets)).

To run a second stack beside one that is already up (another checkout, or a
pull request under review), move its container names, image tags, ports and
snapshot directory with the variables listed in [.env.example](.env.example);
[integrations/onos/README.md § Running a second stack side by side](integrations/onos/README.md#running-a-second-stack-side-by-side)
walks through it, with and without ONOS.

> **Apple Silicon note.** One of GNPy's transitive dependencies
> (`oopt-gnpy-libyang`) publishes manylinux wheels for x86-64 only, so the twin
> image is built for `linux/amd64` and runs under Rosetta/QEMU on arm64 hosts.
> This is handled automatically; expect a slower first build.

## Local installation (development)

A local installation is **recommended for development only** — for evaluation and
experiments, prefer the Compose stack above.

TwinLight requires **Python 3.12** (GNPy is not yet compatible with newer
releases) and uses [`uv`][uv] for environment and dependency management.

```bash
# 1. Install uv (see https://docs.astral.sh/uv/ for other platforms)
curl -LsSf https://astral.sh/uv/install.sh | sh

# 2. Clone and create the environment
git clone https://github.com/carlosnatalino/TwinLight.git
cd TwinLight
uv venv --python 3.12
source .venv/bin/activate

# 3. Install TwinLight with its development dependencies
uv pip install -e ".[dev]"

# 4. Provision the GNPy reference topologies used by the examples
twinlight-fetch-examples
```

<details>
<summary>Using plain <code>pip</code> instead of <code>uv</code></summary>

`uv` is the supported path — it resolves the dependency tree in seconds and
installs GNPy's native dependencies reliably on both x86-64 and arm64. If you
prefer `pip`, this is a standard PEP 621 package:

```bash
python3.12 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
```

</details>

The web UI is a separate npm workspace (Node 20+, **npm** — not pnpm or bun):

```bash
npm --prefix twinlight-ui ci      # reproducible install from package-lock.json
npm --prefix twinlight-ui run dev # dev server on http://localhost:5173
```

## Usage

### Run the twin

```bash
twinlight --config examples/coronet_conus_config.yaml    # 75-node backbone
twinlight --config examples/twin_config.yaml             # small two-site span
twinlight --config examples/twin_config.yaml --rest-port 8081 -vv
twinlight --config examples/twin_config.yaml --physics-backend egn
```

`--physics-backend {gnpy,egn}` overrides `physics.backend` in the YAML file, and
`--nli-model {egn,gn}` the EGN backend's `physics.nli_model`; CLI arguments
always win over the configuration file.

### Create a connectivity service

Services are created through the standard T-API connectivity endpoint: a
`POST` on the `connectivity-context`, the parent of the new service, as RFC 8040
§4.4.1 specifies. Pick two service-interface-point (SIP) UUIDs from
`GET /restconf/data/tapi-common:context/service-interface-point` (the list is
the body's one member, `{"tapi-common:service-interface-point": [ … ]}`), then:

```bash
curl -X POST http://localhost:8080/restconf/data/tapi-common:context/tapi-connectivity:connectivity-context \
  -H "Content-Type: application/json" \
  -d '{
    "tapi-connectivity:connectivity-service": {
      "name": [{"value-name": "service-name", "value": "demo-link"}],
      "end-point": [
        {"local-id": "a-end",
         "service-interface-point": {"service-interface-point-uuid": "<SIP_A_UUID>"},
         "layer-protocol-constraint": [{
           "local-id": "otsi",
           "tapi-photonic-media:otsia-connectivity-service-end-point-spec": {
             "otsi-config": [{"local-id": "1",
                              "modulation": {"standard-modulation-technique": "MT_DP-QAM16"}}]
           }
         }]},
        {"local-id": "z-end",
         "service-interface-point": {"service-interface-point-uuid": "<SIP_Z_UUID>"}}
      ]
    }
  }'
```

The modulation format is carried where T-API v2.6.0 puts it: a
`tapi-photonic-media` augment on the end-point, with the ONF identities
`MT_DP-QPSK`, `MT_DP-QAM16` and `MT_DP-QAM64`. Omit it and admission picks the
densest format whose QoT passes (DP-QPSK when no physics backend is loaded). A bare top-level `modulation-format` key is not part of T-API and is
rejected with a `400` (`invalid-value`) that names the standard location.

The twin computes candidate paths, assigns the requested spectrum or else
first-fit inside the amplifier band, and admits the request only if the
propagated GSNR clears the format's required GSNR plus the configured system
margin. An admitted service answers `201` with a `Location` header naming it
(`…/connectivity-context/connectivity-service=<uuid>`) and the service itself,
with its UUID, format and assigned spectrum, in the body a `GET` of it returns:
`{"tapi-connectivity:connectivity-service": [ { … } ]}`, an array of one
(RFC 7951 §5.4). A request the twin cannot accept as sent is a `400` whose
`error-tag` names the problem, an end-point SIP that does not exist a `409`
`data-missing`, and an admission refusal a `409` `resource-denied`.

### Populate the twin with demo services

An empty twin has nothing to monitor. The [`examples/demo_services.py`](examples/demo_services.py)
script creates one or more services per modulation format between random
endpoint pairs, so the monitoring, spectrum and services views have something to
show. It needs only the Python standard library — no TwinLight install — so it
works against a twin running anywhere, including the Compose stack, and runs the
same on Windows, macOS and Linux:

```bash
python3 examples/demo_services.py                               # one per format
python3 examples/demo_services.py -n 5                          # five per format
python3 examples/demo_services.py --base-url http://host:8080 --attempts 300
```

`-n` / `--services-per-mf` sets how many services to create for **each** of the
three modulation formats (default `1`), so `-n 5` provisions up to fifteen
services in total — a quick way to fill the spectrum and stress the views.
`--attempts` bounds how many random endpoint pairs each service tries before it
gives up. Endpoint pairs are retried because admission is genuinely allowed to
fail: a `409` means no route, no contiguous spectrum, or a GSNR below the
format's threshold. Higher-order formats need more GSNR, so `DP-64QAM` will
usually take more attempts than `DP-QPSK`, and on a long-haul topology it may not
be admissible at all — so with a large `-n` you may see fewer services admitted
than requested, which the script reports per format.

Then open the **Monitoring** page in the web UI, or follow one on the T-API
measurement stream with `twinlight-client`. To clear them again, delete each service by UUID with
`DELETE /restconf/data/tapi-common:context/tapi-connectivity:connectivity-context/connectivity-service={uuid}`.

> **Why a printed GSNR differs from the admission figure.** Admission tests the
> *static* QoT baseline, while the GSNR printed above is the *live* reading with
> the transient models applied. In steady state the two differ by a few tenths
> of a dB (PDL drift and equalization-enhanced phase noise), which
> `rmsa.qot_margin_db` is there to absorb; larger excursions appear briefly
> around add/drop events on shared amplifiers. Set `transients.*.enabled: false`
> (or `POST /config/set`) to see the baseline the admission decision used. See
> [docs/PHYSICS.md § 3](docs/PHYSICS.md#3-from-gsnr-to-ber-q-post-fec-ber-and-gmi) for why
> admission gates on the baseline.

### Stream live OPM

The companion client library and CLI ship in the same distribution:

```bash
twinlight-client                                   # REST on localhost:8080, stream address from discovery
twinlight-client --gnmi-target localhost:50051     # Compose stack, or a host name that does not resolve
twinlight-client --rest-url http://host:8080       # another twin
```

It lists the active services and lets you pick one, then discovers the T-API
measurement stream and the service's oam-job over RESTCONF and prints that
job's records: the transient-aware OPM (OSNR, GSNR, Q-factor, pre- and post-FEC
BER, NGMI, chromatic dispersion, PMD), decoded from TAPI protobuf. After a
dropped connection it resubscribes from its last record, so no sample is lost.

The stream address is the one the twin advertises, `grpc://<its FQDN>:50051` by
default. From the host, the Compose stack's `grpc://twin:50051` does not
resolve, and neither does a laptop's bare host name; the client then stops at
once, names the address it tried, and suggests the two remedies: pass
`--gnmi-target localhost:50051`, or set `streaming.advertised_address` on the
twin ([details](docs/API.md#when-the-advertised-address-cannot-be-reached)).
[docs/API.md § gNMI streaming](docs/API.md#gnmi-streaming) has the rest, including
migrating from the earlier, custom gNMI paths.

To see every step of the protocol — discovery, Capabilities, history replay,
decoding, resume after a dropped connection, value qualifiers on a fiber cut —
run [`examples/tapi_stream_walkthrough.py`](examples/tapi_stream_walkthrough.py)
(`--fail-link --follow` for the full tour; it takes `--gnmi-target` too). Any gNMI client can subscribe too;
[docs/API.md § Testing with gnmic](docs/API.md#testing-with-gnmic) shows the
commands for [gnmic](https://gnmic.openconfig.net).

### Rehearse soft failures

A soft failure is a slow degradation rather than a cut: a span's loss creeping
up, an amplifier's gain sagging. The twin applies parameter changes immediately
and keeps no clock; the `twinlight-soft-failure` client keeps the timeline and
sends the values as they evolve, and every affected service's OPM follows:

```bash
twinlight-soft-failure params '/Fiber/*/*'                       # what is addressable
twinlight-soft-failure set '/Fiber/*/loss_coef=0.22'             # change now
twinlight-soft-failure ramp '/Fiber/Span1/loss_coef' --by 0.05 --duration 10m \
    --profile saturating --revert-on-interrupt                   # one gradual drift
twinlight-soft-failure run examples/soft_failure_scenario.yaml   # ramps and steps
```

Parameters are addressed ns-3 style —
`[/Service/<sel>] [/Link/<from>/<to>] /<Kind>/<uid>/<attribute>` with globs,
`|` alternatives, quoted literals and regexes. The path language and the two
endpoints the client drives — `POST /config/parameters` and
`POST /config/parameters/changes` — are documented in
[docs/API.md](docs/API.md#config--parameters-by-path).

### Drive the transparent controller

T-API shows the network the way an *abstracted* optical domain controller does.
`/transparent` shows it the way a *fully transparent* one does: every element of
the physical backend's network — designed boosters and fiber sub-spans included
— and every parameter the twin models, as one tree addressed ns-3 style:

```bash
twinlight-transparent get '/LinkList/*/*' --depth 1           # every link
twinlight-transparent get '/ElementList/*/$Edfa' --leaves --content config
twinlight-transparent set --candidate '/ElementList/*/$Fiber/con_in=1.0' \
                                      '/Config/rmsa/qot_margin_db=2'
twinlight-transparent validate --qot                          # predicted GSNR per service
twinlight-transparent commit
twinlight-transparent revert /                                # back to startup
```

Writes go through the same code as `/config`, so OPM, gNMI, Prometheus and
snapshots follow. [`examples/transparent_odc_scenario.py`](examples/transparent_odc_scenario.py)
plays an orchestrator through a full maintenance window — stage, what-if,
ETag-guarded commit, roll back — and
[docs/TRANSPARENT_CONTROLLER.md](docs/TRANSPARENT_CONTROLLER.md) documents the
tree, the path grammar and the protocol.

### Checkpoint and restore

The twin checkpoints itself when it shuts down gracefully — Ctrl+C, SIGTERM,
`docker compose down` — and resumes from that checkpoint next time it starts.
Nothing needs to be passed for a twin to survive a restart:

```bash
twinlight --config examples/twin_config.yaml            # resume, or start clean if there is no checkpoint
twinlight --config examples/twin_config.yaml --restore  # resume; error if there is no checkpoint
twinlight --config examples/twin_config.yaml --reset    # start clean, keeping checkpoint.json.bak
```

The checkpoint is `snapshots/checkpoint.json`. Explicit, timestamped snapshots
are separate and are never loaded on their own:

```bash
curl -X POST http://localhost:8080/admin/snapshot        # -> snapshots/twin-<ISO8601>.json
twinlight --config examples/twin_config.yaml --restore snapshots/twin-….json
twinlight --config examples/twin_config.yaml --restore-latest
```

Both kinds record the physical-layer backend that produced them; restoring one
under a different backend is rejected rather than silently reinterpreted.

### Require API tokens

Authentication is off until you configure tokens. Once `TWINLIGHT_API_TOKENS`
is set, every REST request and every gNMI RPC must carry one of them as a bearer
token; only `GET /health` stays public, for liveness probes. The same token
works on both interfaces. The twin reads the variable from the environment or
from `./.env`:

```bash
cp .env.example .env
python -c 'import secrets; print(secrets.token_urlsafe(32))'   # once per client
```

```dotenv
# .env: the tokens the twin accepts, optionally named for the logs
TWINLIGHT_API_TOKENS=ui:<token-1>,onos:<token-2>
# the token twinlight-client, twinlight-soft-failure, demo_services.py and the
# ONOS adapter and scripts present
TWINLIGHT_API_TOKEN=<token-1>
```

```bash
twinlight --config examples/twin_config.yaml       # logs "bearer token required on REST and gNMI"
curl -H "Authorization: Bearer <token-1>" http://localhost:8080/internal/whoami
# {"principal":"ui","authentication":"bearer-token"}
twinlight-client                                   # REST and gNMI, token from ./.env (--gnmi-target: see Stream live OPM)
```

A request without a valid token gets `401` with a `WWW-Authenticate: Bearer`
challenge; a gNMI call gets `UNAUTHENTICATED`. With no tokens configured the
check is not installed at all, so an open twin pays nothing for it. The web UI
asks for a token when the twin needs one (it answers `401` to
`GET /internal/whoami`), checks it before accepting it, and keeps it in that
browser tab's session storage until the tab or browser is closed; it never
reads a token from a file or from its `config.js`, and never writes one to
`localStorage`. **Settings → API Token** changes or clears it. In the Compose stack, put
`TWINLIGHT_API_TOKENS` in a `.env` next to `docker-compose.yml`; Compose passes
it to the twin. To keep Prometheus scraping, follow the comment in
[`docker/prometheus.yml`](docker/prometheus.yml). The ONOS integration's
adapter presents `TWINLIGHT_API_TOKEN` on ONOS's behalf and accepts requests
without credentials, so anyone who can reach its port uses the twin with that
token. See
[integrations/onos/README.md § Authentication](integrations/onos/README.md#authentication).

Tokens are sent in clear text: the twin does not terminate TLS, so terminate it
in front of the twin for anything beyond a lab network. Details are in
[docs/CONFIGURATION.md](docs/CONFIGURATION.md#authentication--api-tokens) and
[docs/API.md](docs/API.md#authentication).

## Architecture

```
twinlight-ui (React SPA)            ← port 5173
      │ HTTP polling + REST
      ▼
FastAPI application (src/twinlight) ← port 8080
      │ owns all state: topology, services, spectrum, physics, RMSA
      ▼
PhysicalBackend (Protocol)
   ├─ GnpyBackend   ← gnpy split-step propagation (default)
   └─ EgnBackend    ← closed-form GN/EGN kernel, self-contained
      +
NetworkX DiGraph                    ← routing graph
      +
Transient layer                     ← four analytical impairment models

gNMI gRPC server                    ← T-API measurement stream (TR-548), port 50051
```

Two design rules shape the codebase:

1. **The FastAPI application owns all state.** The gNMI/gRPC server has no
   state of its own — it streams the record log of the app's measurement
   stream, whose sampler reads OPM through the same function as
   `GET /internal/opm`, so there is no second computation and no second cache
   to keep coherent.
2. **T-API surfaces stay standard.** Anything non-standard — OPM readings, path
   metadata, admin utilities, runtime configuration, the transparent controller
   — lives under separate `/internal/`, `/admin/`, `/config/` and
   `/transparent/` prefixes, so a T-API client never meets a proprietary
   extension inside a standard path.

See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for the module-level tour and
[docs/API.md](docs/API.md) for the full endpoint reference.

## Physics

### QoT baseline

Each admitted lightpath is propagated once and cached. Two backends are
available, selected by `physics.backend` or `--physics-backend`:

| Backend | Method | Notes |
|---------|--------|-------|
| `gnpy` (default) | Split-step propagation over the designed network; the service channel on the equipment library's SI comb | Needs a GNPy equipment library; the reference implementation of the GN/EGN model [[10]](#ref-10) |
| `egn` | Closed-form GN kernel in `physics/egn_kernel.py`; the lightpaths actually lit load the line, and by default their cross-channel NLI is corrected for their modulation format | Follows Carena *et al.* [[8]](#ref-8) [[9]](#ref-9), with the NLI of Poggiolini *et al.* [[33]](#ref-33) and the closed-form modulation-format (EGN) correction of Semrau *et al.* [[35]](#ref-35), whose many-span limit is Poggiolini *et al.* [[36]](#ref-36). Reuses GNPy's amplifier design, operating points and noise-figure models when an equipment library is configured, and each amplifier's NF ripple, gain ripple and gain tilt at a channel's own frequency (GNPy's gain profile after di Muro [[37]](#ref-37)); with the plain GN model (`physics.nli_model: gn`) it matches the GNPy backend within 0.05–0.25 dB at the same load, and the correction raises the GSNR by 0.2–0.35 dB at full load. Works without an equipment library too |

Both produce a backend-agnostic `OpmBaseline` that the transient layer perturbs,
so results stay comparable across backends.

### Time-varying impairments

Four models compose over the baseline through a QoT combiner with separate GSNR
and OSNR tracks. GSNR receives all four; OSNR receives only the models with a
physical route to the optical domain — EEPN is a DSP-domain impairment and is
deliberately excluded from OSNR.

| Model | Effect | Formulation | Timescale |
|-------|--------|-------------|-----------|
| **EDFA gain reservoir** | ΔGSNR, ΔOSNR | Exponential step response of the erbium reservoir with asymmetric add/drop time constants (Bononi & Rusch [[1]](#ref-1)); the swing follows the channel-count ratio and stays bounded along a link's amplifiers, relaxing faster on a longer cascade (Sun *et al.* [[2]](#ref-2) [[34]](#ref-34)); without AGC, Tancevski *et al.* [[3]](#ref-3) | µs–ms |
| **Polarization** | ΔPMD, PDL→OSNR penalty | PMD drift accumulated in quadrature (Gordon & Kogelnik [[4]](#ref-4)); PDL as a cascade of discrete hinges with Maxwell-distributed per-hinge PDL and incommensurate drift — Zarkosvky & Shtaif [[5]](#ref-5), applied to coherent systems per D'Amico [[15]](#ref-15) and Miotto [[16]](#ref-16) | 90 s / 300 s |
| **Phase noise (EEPN)** | ΔGSNR | Dispersion-dependent equalization-enhanced phase noise, `α = π·c/(2f₀²)·|D_t|·B·Δν_LO` — Shieh & Ho [[11]](#ref-11), linewidth model per Henry [[12]](#ref-12) | ~120 s |
| **Environmental** | ΔCD, fiber-loss penalty | Thermal dispersion drift `dD/dT` and loss variation over a diurnal cycle — Kato *et al.* [[13]](#ref-13) | 86 400 s |

Pre-FEC BER and Q-factor are recomputed from the perturbed GSNR using the
Gaussian approximation for coherent DP-QAM [[14]](#ref-14). From those, two
post-FEC BER estimates are reported as separate KPIs — a threshold model, and
bounded-distance decoding of a hard-decision code, RS(255,239) by default,
after Sklar [[29]](#ref-29) and validated against Smith *et al.* [[30]](#ref-30)
— together with the generalized mutual information (GMI) and its normalized
form, the soft-decision FEC metric of Alvarado *et al.* [[31]](#ref-31).

Known simplifications relative to the source literature are documented in
[docs/PHYSICS.md](docs/PHYSICS.md) — read it before drawing quantitative
conclusions from the twin.

### Modulation formats

| Format | Bits/symbol | Required GSNR | Baud rate | Excess kurtosis Φ |
|--------|-------------|---------------|-----------|-------------------|
| DP-QPSK | 2 | 8.5 dB | 32 Gbaud | −1 |
| DP-16QAM | 4 | 14.5 dB | 32 Gbaud | −17/25 |
| DP-64QAM | 6 | 20.5 dB | 32 Gbaud | −13/21 |

Φ = E\|X\|⁴/E²\|X\|² − 2 scales the EGN backend's modulation-format correction
of the NLI a channel causes on its neighbours [[35]](#ref-35) [[36]](#ref-36).

## Configuration

TwinLight is configured with a YAML file that references GNPy JSON topology and
equipment files and adds twin-specific sections. All relative paths resolve from
the YAML file's own directory.

```yaml
gnpy:
  topology: "gnpy-data/CORONET_CONUS_Topology.json"
  equipment: "gnpy-data/eqpt_config.json"
  no_insert_edfas: true        # topologies with bare fiber spans

physics:
  backend: gnpy                # gnpy | egn
  nli_model: egn               # egn backend: egn (format-corrected) | gn

transients:
  edfa_reservoir: { enabled: true,  tau_ms: 10.0 }
  polarization:   { enabled: true,  pdl_per_roadm_db: 0.5, pdl_per_edfa_db: 0.1 }
  phase_noise:    { enabled: true,  lo_linewidth_hz: 100000.0 }
  environmental:  { enabled: false, temp_variation_c: 5.0 }

rmsa:
  k_shortest_paths: 5
  qot_margin_db: 1.5           # system margin

spectrum:
  num_slots: 768               # 768 × 6.25 GHz = 4.8 THz C-band
  slot_width_ghz: 6.25
```

Every field, its default and its literature justification are documented in
[docs/CONFIGURATION.md](docs/CONFIGURATION.md), and the shipped example files are
extensively commented.

## Example scenarios and GNPy reference data

Two scenarios ship with the project:

| Scenario | Topology | Scale |
|----------|----------|-------|
| `examples/twin_config.yaml` | `edfa_example_network` | 2 transceivers, inline EDFAs |
| `examples/coronet_conus_config.yaml` | CORONET CONUS | 75 ROADMs, 198 fiber spans |

Both reference network topologies and an equipment library that belong to the
[oopt-gnpy][gnpy-repo] project. **TwinLight does not redistribute those files.**
They are provisioned instead from the `gnpy` distribution that TwinLight already
installs as a dependency, which guarantees the topology schema matches the GNPy
version in use:

```bash
twinlight-fetch-examples          # populate examples/gnpy-data/
twinlight-fetch-examples --list   # show which files are needed, and why
twinlight-fetch-examples --force  # refresh after upgrading gnpy
```

The Docker image runs this during the build, so the Compose quick start needs no
manual step. See [examples/gnpy-data/README.md](examples/gnpy-data/README.md) for
the manual alternative.

Bringing your own topology needs no code change — point `gnpy.topology` at any
GNPy-format JSON file.

## Development

Contributions are welcome; please read [CONTRIBUTING.md](CONTRIBUTING.md) first.

The checks below are exactly what CI runs on every pull request
([`.github/workflows/ci.yml`](.github/workflows/ci.yml)):

```bash
pytest                                  # backend test suite
pytest --cov                            # … with coverage (floor: 60%)
ruff check .                            # lint
mypy                                    # static type checking
npm --prefix twinlight-ui test -- run   # web UI tests (vitest)
npm --prefix twinlight-ui run build     # web UI production build
```

CI additionally builds both Docker images and smoke-tests the twin image, so the
documented quick start cannot silently break.

Generated gRPC/protobuf code under `src/twinlight/streaming/proto/` is committed
and excluded from linting, typing and coverage — regenerate it from the `.proto`
files rather than editing it by hand (see
[CONTRIBUTING.md](CONTRIBUTING.md#regenerating-the-grpcprotobuf-code)).

## Documentation

| Document | Contents |
|----------|----------|
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | Module tour, state ownership, request lifecycle |
| [docs/API.md](docs/API.md) | Full REST + gNMI endpoint reference with payloads |
| [docs/TRANSPARENT_CONTROLLER.md](docs/TRANSPARENT_CONTROLLER.md) | The transparent controller: data tree, ns-3-style paths, datastores, what-if, scenario |
| [docs/CONFIGURATION.md](docs/CONFIGURATION.md) | Every YAML field and CLI flag |
| [docs/PHYSICS.md](docs/PHYSICS.md) | Model equations, citations and known limitations |
| [docs/TAPI_COMPLIANCE.md](docs/TAPI_COMPLIANCE.md) | What is and is not T-API v2.6.0 compliant |
| [docs/ROADMAP.md](docs/ROADMAP.md) | Known issues and planned changes |
| [twinlight-ui/README.md](twinlight-ui/README.md) | Web UI structure and development |
| [integrations/README.md](integrations/README.md) | Third-party systems driven against the twin |

## Citing TwinLight

If TwinLight supports work you publish, please cite the paper describing it:

```bibtex
@inproceedings{twinlight2026,
  author    = {Natalino, Carlos and Lechowicz, Piotr and Ambrosone, Renato and
               Miotto, Enrico and Curri, Vittorio and Monti, Paolo},
  title     = {{TwinLight}: A Multi-Timescale Physical-Layer-Aware
               {T-API}-Compliant Optical Domain Controller Digital Twin},
  booktitle = {European Conference on Optical Communications (ECOC)},
  address   = {Malaga, Spain},
  month     = sep,
  year      = {2026}
}
```

To cite a specific version of the software itself, use the metadata in
[CITATION.cff](CITATION.cff) — GitHub renders it under *Cite this repository*,
and resolves to the paper above via `preferred-citation`.

Please also cite the physical-layer models you rely on — GNPy [[10]](#ref-10) and
the GN/EGN model [[8]](#ref-8) [[9]](#ref-9) in particular.

## References

The works below are cited by key in the source code, next to the equations they
implement. Citation keys used in code comments are shown in brackets.

### Physical-layer transients

1. <a id="ref-1"></a>A. Bononi and L. A. Rusch, "Doped-fiber amplifier dynamics: a system perspective," *IEEE/OSA Journal of Lightwave Technology*, vol. 16, no. 5, pp. 945–956, 1998. `[Bononi-Rusch]` — EDFA gain-reservoir step response (Eq. 5/19/29).
2. <a id="ref-2"></a>Y. Sun, J. L. Zyskind, and A. K. Srivastava, "Average inversion level, modeling, and physics of erbium-doped fiber amplifiers," *IEEE Journal of Selected Topics in Quantum Electronics*, vol. 3, no. 4, pp. 991–1007, 1997. `[Sun_1997]` — surviving-channel swing set by the channel-count ratio, bounded along a cascade.
3. <a id="ref-3"></a>L. Tancevski, A. Bononi, and L. A. Rusch, "Output power and SNR swings in cascades of EDFAs for circuit- and packet-switched optical networks," *IEEE/OSA Journal of Lightwave Technology*, vol. 17, no. 5, pp. 733–742, 1999. — cascade gain-excursion magnitudes.
4. <a id="ref-4"></a>J. P. Gordon and H. Kogelnik, "PMD fundamentals: polarization mode dispersion in optical fibers," *Proceedings of the National Academy of Sciences*, vol. 97, no. 9, pp. 4541–4550, 2000. `[Gordon-Kogelnik]` — Maxwell-distributed DGD, quadrature accumulation.
5. <a id="ref-5"></a>E. Zarkosvky and M. Shtaif, "Statistics of the optical signal-to-noise ratio in systems with polarization-dependent loss," *Optics Letters*, vol. 45, no. 5, pp. 1224–1227, 2020. `[Zarkosvky-Shtaif 2020]` — PDL hinge model (Eq. 3–5).
6. <a id="ref-6"></a>A. Mecozzi and M. Shtaif, "The statistics of polarization-dependent loss in optical communication systems," *IEEE Photonics Technology Letters*, vol. 14, no. 3, pp. 313–315, 2002. — PDL statistics underpinning the hinge distribution.
7. <a id="ref-7"></a>C. B. Czegledi *et al.*, "Polarization drift channel model for coherent fibre-optic systems," *Scientific Reports*, vol. 6, art. 21217, 2016. — state-of-polarization drift rates used as defaults.

### QoT and propagation models

8. <a id="ref-8"></a>A. Carena, V. Curri, G. Bosco, P. Poggiolini, and F. Forghieri, "Modeling of the impact of nonlinear propagation effects in uncompensated optical coherent transmission links," *IEEE/OSA Journal of Lightwave Technology*, vol. 30, no. 10, pp. 1524–1539, 2012. `[Carena_2012]` — closed-form GN-model integral.
9. <a id="ref-9"></a>A. Carena, G. Bosco, V. Curri, Y. Jiang, P. Poggiolini, and F. Forghieri, "EGN model of non-linear fiber propagation," *Optics Express*, vol. 22, no. 13, pp. 16335–16362, 2014. `[Carena_2014]` — EGN correction to the GN model.
10. <a id="ref-10"></a>V. Curri, "GNPy: an open source application for physical layer aware open optical networks," *IEEE/OSA Journal of Lightwave Technology*, vol. 40, no. 11, pp. 3498–3511, 2022. `[Curri_2022]` — the GNPy library and its lightpath GSNR abstraction.
11. <a id="ref-11"></a>W. Shieh and K.-P. Ho, "Equalization-enhanced phase noise for coherent-detection systems using electronic digital signal processing," *Optics Express*, vol. 16, no. 20, pp. 15718–15727, 2008. `[Shieh-Ho]` — EEPN penalty (Eq. 33–41).
12. <a id="ref-12"></a>C. H. Henry, "Theory of the linewidth of semiconductor lasers," *IEEE Journal of Quantum Electronics*, vol. 18, no. 2, pp. 259–264, 1982. — laser-linewidth model behind the phase-noise defaults.
13. <a id="ref-13"></a>T. Kato, Y. Koyano, and M. Nishimura, "Temperature dependence of chromatic dispersion in various types of optical fiber," *Optics Letters*, vol. 25, no. 16, pp. 1156–1158, 2000. `[Kato]` — thermal `dD/dT` coefficient.
14. <a id="ref-14"></a>R.-J. Essiambre, G. Kramer, P. J. Winzer, G. J. Foschini, and B. Goebel, "Capacity limits of optical fiber networks," *IEEE/OSA Journal of Lightwave Technology*, vol. 28, no. 4, pp. 662–701, 2010. — Gaussian approximation for the GSNR → BER → Q conversion.
15. <a id="ref-15"></a>A. D'Amico *et al.*, "Impact of polarization-dependent loss on the QoT of optical networks," in *Optical Fiber Communication Conference (OFC)*, 2023, paper W1E.6. `[D'Amico OFC 2023]` — PDL→OSNR penalty scenarios and measured per-WSS PDL.
16. <a id="ref-16"></a>G. Miotto *et al.*, "Statistical characterization of PDL-induced QoT degradation in optical networks," in *Optical Fiber Communication Conference (OFC)*, 2025, paper M3F.5. `[Miotto OFC 2025]` — per-hinge Maxwell PDL sampling and the distributed-ASE assumption.

### Digital twins and optical network emulation

17. <a id="ref-17"></a>M. Sequeira *et al.*, "OCATA: a deep-learning-based digital twin for the optical time domain," in *European Conference on Optical Communication (ECOC)*, 2023. — reference for time-domain optical digital twins and eye/constellation synthesis.
18. <a id="ref-18"></a>C. Natalino, T. Magalhães, F. Arpanaei, F. R. L. Lobato, J. C. W. A. Costa, J. A. Hernández, and P. Monti, "Optical Networking Gym: an open-source toolkit for resource assignment problems in optical networks," *IEEE/OSA Journal of Optical Communications and Networking*, vol. 16, no. 12, pp. G40–G51, 2024. doi:[10.1364/JOCN.532850](https://doi.org/10.1364/JOCN.532850). Code: https://github.com/carlosnatalino/optical-networking-gym — origin of the RMSA heuristics and the GN-model kernel structure reused here.

### Standards and specifications

19. <a id="ref-19"></a>Open Networking Foundation, *Transport API (T-API) v2.6.0*, TR-547 / TR-548, 2022. https://www.opennetworking.org/ — the northbound interface implemented here.
20. <a id="ref-20"></a>OpenConfig, *gNMI: gRPC Network Management Interface Specification*. https://github.com/openconfig/reference/blob/master/rpc/gnmi/gnmi-specification.md — the streaming telemetry interface.
21. <a id="ref-21"></a>ITU-T Recommendation G.652, *Characteristics of a single-mode optical fibre and cable*. — SSMF parameter defaults (PMD coefficient, dispersion, loss).
22. <a id="ref-22"></a>ITU-T Recommendation G.694.1, *Spectral grids for WDM applications: DWDM frequency grid*. — the 6.25 GHz flexi-grid slot model.
23. <a id="ref-23"></a>A. Bierman, M. Bjorklund, and K. Watsen, *RESTCONF Protocol*, IETF RFC 8040, 2017. https://www.rfc-editor.org/rfc/rfc8040 — error format and the `yang-data+json` media type.

### Software this project builds on

24. <a id="ref-24"></a>Telecom Infra Project, **oopt-gnpy** — *GNPy: optical route planning and QoT estimation library*. https://github.com/Telecominfraproject/oopt-gnpy (BSD-3-Clause). Physical-layer propagation and the reference topologies used by the examples.
25. <a id="ref-25"></a>A. A. Hagberg, D. A. Schult, and P. J. Swart, "Exploring network structure, dynamics, and function using NetworkX," in *Proc. 7th Python in Science Conference (SciPy)*, 2008, pp. 11–15. — routing graph and k-shortest paths.
26. <a id="ref-26"></a>P. Virtanen *et al.*, "SciPy 1.0: fundamental algorithms for scientific computing in Python," *Nature Methods*, vol. 17, pp. 261–272, 2020. — `erfc`/`erfcinv` in the BER conversion.
27. <a id="ref-27"></a>C. R. Harris *et al.*, "Array programming with NumPy," *Nature*, vol. 585, pp. 357–362, 2020. — numerical state arrays.
28. <a id="ref-28"></a>S. Ramírez, **FastAPI**. https://fastapi.tiangolo.com/ — REST application framework and OpenAPI generation.

### Forward error correction

29. <a id="ref-29"></a>B. Sklar, *Digital Communications: Fundamentals and Applications*, 2nd ed. Prentice Hall, 2001, Ch. 8. — decoded symbol error rate of a bounded-distance Reed–Solomon decoder, the basis of `post-fec-ber-hd`.
30. <a id="ref-30"></a>B. P. Smith, A. Farhood, A. Hunt, F. R. Kschischang, and J. Lodge, "Staircase codes: FEC for 100 Gb/s OTN," *IEEE/OSA Journal of Lightwave Technology*, vol. 30, no. 1, pp. 110–117, 2012. — the 6.2 dB net coding gain of RS(255,239) at 1e-15 that the hard-decision model is validated against.
31. <a id="ref-31"></a>A. Alvarado, E. Agrell, D. Lavery, R. Maher, and P. Bayvel, "Replacing the soft-decision FEC limit paradigm in the design of optical communication systems," *IEEE/OSA Journal of Lightwave Technology*, vol. 33, no. 20, pp. 4338–4352, 2015. — GMI as the predictor of post-FEC BER for soft-decision decoding.
32. <a id="ref-32"></a>ITU-T Recommendation G.709, *Interfaces for the optical transport network*. — the RS(255,239) GFEC, default code of the hard-decision model.
33. <a id="ref-33"></a>P. Poggiolini, G. Bosco, A. Carena, V. Curri, Y. Jiang, and F. Forghieri, "The GN-model of fiber non-linear propagation and its applications," *IEEE/OSA Journal of Lightwave Technology*, vol. 32, no. 4, pp. 694–721, 2014 (arXiv:1209.0394). `[Poggiolini_2014]` — incoherent closed form (Eq. 120/123) for the EGN kernel's cross-channel NLI, as GNPy's `gn_model_analytic` implements it.
34. <a id="ref-34"></a>Y. Sun, A. K. Srivastava, J. L. Zyskind, J. W. Sulhoff, C. Wolf, and R. W. Tkach, "Fast power transients in WDM optical networks with cascaded EDFAs," *Electronics Letters*, vol. 33, no. 4, pp. 313–314, 1997. `[Sun_1997_FastPowerTransients]` — the transient's rate scales linearly with the number of EDFAs.
35. <a id="ref-35"></a>D. Semrau, E. Sillekens, R. I. Killey, and P. Bayvel, "A modulation format correction formula for the Gaussian noise model in the presence of inter-channel stimulated Raman scattering," *IEEE/OSA Journal of Lightwave Technology*, vol. 37, no. 19, pp. 5122–5131, 2019 (arXiv:1903.02506); erratum, vol. 38, no. 6, p. 1604, 2020, which fixes the printed φ_i,k of Eqs. 14–16 (the arXiv text is already right). `[Semrau_2019]` — closed-form modulation-format correction of the cross-channel NLI per interferer and span count (Eqs. 8–12, 14, 15), applied by the EGN backend without ISRS.
36. <a id="ref-36"></a>P. Poggiolini, G. Bosco, A. Carena, V. Curri, Y. Jiang, and F. Forghieri, "A simple and effective closed-form GN model correction formula accounting for signal non-Gaussian distribution," *IEEE/OSA Journal of Lightwave Technology*, vol. 33, no. 2, pp. 459–473, 2015 (arXiv:1402.3528). `[Poggiolini_2015]` — the correction's many-span, large-spacing limit (Eq. 2) and the excess-kurtosis values of PM-QPSK/16QAM/64QAM.
37. <a id="ref-37"></a>R. di Muro, "The Er³⁺ fiber gain coefficient derived from a dynamic gain tilt technique," *IEEE/OSA Journal of Lightwave Technology*, vol. 18, no. 3, pp. 343–347, 2000. `[diMuro_2000]` — the dynamic-gain-tilt gain profile GNPy's `Edfa._gain_profile` implements, which the EGN backend evaluates per channel.

## License and acknowledgements

TwinLight is released under the [MIT License](LICENSE).

It builds directly on [oopt-gnpy][gnpy-repo] (BSD-3-Clause) for physical-layer
propagation, and its RMSA heuristics and GN-model kernel structure derive from
[optical-networking-gym][ong] by the same author. The GNPy reference topologies
used by the example scenarios remain the property of the oopt-gnpy project and
are fetched at install time rather than redistributed here.

[tapi]: https://www.opennetworking.org/
[gnpy-repo]: https://github.com/Telecominfraproject/oopt-gnpy
[ong]: https://github.com/carlosnatalino/optical-networking-gym
[uv]: https://docs.astral.sh/uv/
