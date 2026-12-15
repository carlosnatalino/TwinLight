# Architecture

How TwinLight is put together, and why. For the endpoint catalogue see
[API.md](API.md); for the impairment models see [PHYSICS.md](PHYSICS.md).

## Overview

```
                    twinlight-ui (React SPA, port 5173)
                              │  REST polling
                              ▼
┌─────────────────────────────────────────────────────────────────┐
│  FastAPI application  (src/twinlight, port 8080)                │
│                                                                 │
│  api/          T-API routers + /internal, /admin, /config,      │
│                /transparent                                     │
│  state/        TapiContext — the single owner of all state      │
│  streaming/    T-API measurement stream: sampler + record log   │
│  transparent/  transparent controller: paths, tree, datastores  │
│  physics/      QoT baseline + four transient models             │
│  algorithms/   routing, constraints, spectrum assignment        │
│  loader/       GNPy JSON → internal elements → T-API objects    │
│  models/       Pydantic models of the T-API wire format         │
└─────────────────────────────────────────────────────────────────┘
                              ▲
                              │  reads the record log (in-process)
                    gNMI gRPC server (port 50051)
                    T-API measurement stream, TR-548 §6
```

Both servers and the stream's sampler run on one asyncio event loop, started
together from `main.py` with `asyncio.gather`.

## Two invariants

Everything else follows from these.

### 1. The FastAPI application owns all state

`TapiContext` (`state/context.py`) is the single root object: topology, service
inventory, spectrum occupancy, physics caches, EDFA tracker state. It is created
in the app factory and attached to `app.state.context`.

The gNMI server holds **no state of its own**. It serves the T-API
performance-measurement stream (TR-548 §6) from the record log of the
`MeasurementStream` attached to `app.state.measurement_stream`. That stream's
sampler takes each reading through `api/internal.py:sample_service_opm` — the
function behind `GET /internal/opm` — so there is no second copy of the
topology, no second OPM computation, and no cache-coherency problem between the
two northbound interfaces: a gNMI record and a REST read of the same lightpath
at the same instant carry the same numbers.

The cost is that the gNMI server cannot outlive or scale independently of the
REST app. For a digital twin, where consistency between interfaces is the whole
point, that trade is worth making. The log sits behind the small `RecordLog`
interface (append, replay from a time, trim by age, oldest) so that a shared
backend such as Valkey Streams could take its place without touching the gNMI
code.

### 2. T-API surfaces stay standard

Routers under `api/common.py`, `api/topology.py`, `api/connectivity.py`,
`api/path_computation.py`, `api/equipment.py`, `api/oam.py` and
`api/streaming.py` implement **only** T-API v2.6.0: standard paths, standard hyphenated JSON keys, RESTCONF error bodies,
`application/yang-data+json` responses.

There is deliberately no photonic-media router. T-API puts the photonic layer
in *augments* — on the service-interface-point and on the connectivity-service
end-point — not in a module-level resource of its own, so it is served by the
routers that own those objects. A `tapi-photonic-media:` top-level resource
would have to invent leaves the YANG does not define, so twin-specific grid
parameters are served from `/internal/spectrum-context` instead.

Everything the standard does not cover lives on a separate prefix and in a
separate module:

| Prefix | Module | Contents |
|--------|--------|----------|
| `/internal/` | `api/internal.py`, `api/diagrams.py` | OPM readings, service path metadata, path-info estimates, ranked candidate paths, eye/constellation synthesis |
| `/admin/` | `api/admin.py` | Snapshot and restore |
| `/config/` | `api/config.py`, `api/parameters.py` | Runtime parameter overrides (fiber loss, EDFA NF, link failure); path-addressed, all-or-nothing parameter batches |
| `/transparent/` | `api/transparent.py` (logic in `transparent/`) | The fully transparent controller view: every element and parameter as one data tree, ns-3-style paths, RESTCONF-shaped datastores and operations — see [TRANSPARENT_CONTROLLER.md](TRANSPARENT_CONTROLLER.md) |
| `/metrics` | `api/metrics.py` | Prometheus exposition |

A T-API client therefore never encounters a proprietary extension inside a
standard path, and the compliance boundary is visible in the directory listing
rather than buried in a router.

## Module tour

```
src/twinlight/
  app.py                 FastAPI app factory: routers, middleware, app.state
  main.py                Entry point — REST + gRPC on one event loop
  cli.py                 Argparse CLI; load_config() merges YAML and flags
  config.py              Pydantic TwinConfig tree (validated, documented)
  auth.py                API tokens: TWINLIGHT_API_TOKENS parsing, the shared
                         TokenAuthenticator (SHA-256 digests, constant-time)
  example_data.py        twinlight-fetch-examples: provisions GNPy topologies

  models/                Pydantic models of the T-API wire format
    common.py              Context, ServiceInterfacePoint, NameAndValue, states
    topology.py            Topology, Node, Link, NodeEdgePoint
    connectivity.py        ConnectivityService, endpoints, photonic augments
    equipment.py           Physical context: device, equipment, physical-span
    path_computation.py    Path-computation service objects
    oam.py                 tapi-oam oam-job (provider-managed, read-only)
    tapi_schema.py         The v2.6.0 data-node tree: request members checked
                           against it (unknown-element), config views compared
    tapi_schema_tree.py    That tree, generated by tools/gen_tapi_schema.py

  state/
    context.py             TapiContext — root state owner (see below)
    topology_state.py      TopologyGraph: NetworkX DiGraph keyed by element UID
    spectrum_state.py      Per-link slot occupancy arrays (6.25 GHz flexi-grid)
    twin_overrides.py      Runtime-mutable twin config (transients, rmsa, fec):
                           allow-list and pydantic-constraint validation
    parameter_path.py      ns-3-style parameter paths: parse + resolve to (uid, attr)
    parameter_ops.py       Atomic set / to-by-by_percent batches over parameter paths

  loader/
    gnpy_topology.py       GNPy JSON → list[GnpyElement]
    egn_topology.py        Same, for the EGN backend's span abstraction
    tapi_builder.py        GnpyElement list → T-API Topology, Nodes, Links, SIPs

  physics/
    backend.py             PhysicalBackend Protocol (structural, not inherited)
    gnpy_backend.py        GNPy split-step implementation
    egn_backend.py         Closed-form GN/EGN implementation
    egn_kernel.py          The GN-model kernel itself (Poggiolini 2014, Carena 2012) and
                           its modulation-format correction (Semrau 2019, Poggiolini 2015)
    gnpy_adapter.py        build_gnpy_network(), compute_path_baseline(), OpmBaseline
    element_params.py      Per-element parameter read/write for the /config plane
    modulation.py          ModulationFormat enum and per-format parameters
    channel_plan.py        SI defaults and amplifier bands from the GNPy equipment library
    ber_conversion.py      GSNR → pre-FEC BER → Q-factor (Gaussian approximation)
    fec.py                 Pre-FEC → post-FEC BER: threshold and hard-decision models
    gmi.py                 GSNR → GMI / NGMI (Gauss–Hermite quadrature)
    analytical_metrics.py  CD/PMD/latency accumulation along a path
    transients/            The four time-varying impairment models + cascade.py

  transparent/           The transparent optical domain controller
    path.py                ns-3-style paths: selectors, [i-j] indices, $Kind casts
    tree.py                The data tree, built on demand from TapiContext;
                           leaf specs shared with the schema endpoint
    datastore.py           Datastores (operational, running, candidate,
                           startup), change sets, validate/apply, compare

  algorithms/
    routing.py             k_shortest_paths() over the NetworkX graph
    path_constraints.py    T-API routing/topology constraints → supported subset
    spectrum_assignment.py First-fit slot allocation with guard bands, within an
                           assignable-slot mask (the amplifier band)

  api/                   Routers (see the table above)
  streaming/             The T-API performance-measurement stream (TR-548 §6)
    measurement_stream.py  Sampler: one OPM sample per service per tick,
                           stream state (ALIGNING → ACTIVE), subscriber wake-up
    record_log.py          RecordLog interface + in-process truncated log
    records.py             OPM sample ↔ tapi.MeasurementDetails, oam-job paths
    gnmi_service.py        TapiGnmiServicer: Capabilities + TR-548 Subscribe
                           (validation, ST-6.4 resume)
    interceptors.py        TokenAuthInterceptor: bearer token on every RPC
    proto/                 Vendored gNMI and TAPI .proto files and their
                           generated code (committed, not linted)
  output/
    eye_diagram.py         Statistical eye synthesis from OPM
    constellation.py       Statistical constellation synthesis from OPM
  grpc_server.py         Builds and runs the gRPC server (interceptor only
                         when API tokens are configured)

src/twinlight_client/    Companion client library and CLI
  client.py                TapiClient — async REST wrapper (named for the
                           protocol it speaks, not for this project)
  streaming.py             TapiStreamClient — TR-548 discovery, subscription,
                           decoding and ST-6.4 resume
  cli.py                   twinlight-client: pick a service, follow its records
  soft_failure.py          twinlight-soft-failure: immediate changes, and the
                           clock and ramp logic for gradual ones
  transparent.py           TransparentClient — sync client for /transparent
  transparent_cli.py       twinlight-transparent: get/set/revert/commit/…
```

## Startup sequence

1. `cli.py:load_config()` reads the YAML file and merges CLI overrides. All
   relative paths in the YAML resolve against the YAML file's own directory, so
   a scenario directory can be relocated wholesale.
2. `TapiContext.__init__` loads the GNPy topology JSON into `GnpyElement`
   objects, hands them to `TapiBuilder` to produce the T-API `Topology`, `Node`,
   `Link` and `ServiceInterfacePoint` objects, and builds the `TopologyGraph`.
   Each `Node` names its element's `physical-context` device in the standard
   `tapi-equipment:device-supports-node` augment; the device's equipment carries
   the element's position as `geolocation`, which is how the web UI places the
   node on its map.
3. The selected `PhysicalBackend` is constructed. GNPy additionally runs
   `designed_network(equipment, network)` here, which is where amplifier
   placement and power design happen.
4. `SpectrumState` allocates the per-link slot arrays.
5. If `--restore` / `--restore-latest` was given, the snapshot is replayed:
   services are re-created and spectrum occupancy is reinstated. A snapshot
   taken under a different physical-layer backend is rejected.
6. `main.py` starts uvicorn, the gRPC server and the measurement stream's
   sampler with `asyncio.gather`. The stream is `ALIGNING` until the sampler's
   first tick is logged, then `ACTIVE`.

## Request lifecycles

### Creating a connectivity service

`POST /restconf/data/tapi-common:context/tapi-connectivity:connectivity-context`
(RFC 8040 §4.4.1: a list entry is created on its parent; the answer is a `201`
with a `Location` naming the new `connectivity-service={uuid}`)

1. Resolve both endpoint SIP UUIDs to GNPy element UIDs via
   `TapiContext._sip_to_gnpy_uid` (populated at build time — `TapiBuilder`
   stores each element's UID in the SIP's name list).
2. Compute candidate paths under the service's `routing-constraint` and
   `topology-constraint` (`TapiContext.candidate_paths`;
   `algorithms/path_constraints.py` decides what is supported). Exclusions
   are applied by searching a `networkx.restricted_view` that hides the
   excluded nodes and links. Without includes, and with a GNPy network,
   GNPy's `compute_constrained_path` gives the best route; GNPy has no
   k-shortest function, so the other candidates come from the search
   `compute_constrained_path` itself runs —
   `networkx.shortest_simple_paths(network, weight="weight")`, the weight
   being the length of the fiber an edge leaves — and candidate 1 is
   therefore GNPy's route. With includes, `compute_constrained_path` filters
   every simple path for them with no bound (it ran past 45 s on CORONET), so
   `algorithms/routing.py:waypoint_paths` runs a branch and bound instead. It
   extends the route one junction (ROADM, end transceiver, include) at a time,
   with each link direction's amplifiers and fibers contracted into one arc.
   It drops a partial route once its length plus a lower bound on the rest
   cannot beat the k-th best found. The bound is the shortest distance once
   every include is visited, and before that a min-cost flow over the
   remaining includes on the node-split graph. With one include left, that
   flow is Suurballe's disjoint pair, exact when links cost the same both
   ways. A bound never exceeds the true length, so the answer is exact: the k
   shortest routes, or none when none exists. Each search has a budget of
   3,000 bound evaluations (about 1.6 s on CORONET), with a 3 s time
   backstop. If the budget runs out first, the request is a `409` saying so,
   never a route that may not be the best and never "no route". On CORONET,
   one include takes at most about 0.1 s for k = 5. Two or three includes in
   random order across the continent sometimes run out of budget, mostly when
   proving that no route exists. Without a GNPy network (the EGN backend) the same searches run on
   the parsed topology graph, whose edges carry the same fiber-length weight.
   The unconstrained best route is memoised in `_route_cache`.
3. For each of the `rmsa.k_shortest_paths` candidates, in order, and on each
   for the requested format — or every format from the highest spectral
   efficiency down when none is requested (`TapiContext._admit`): find a
   block — the requested one, checked against the grid once and against the
   path's amplifier band and occupancy per candidate, or else first-fit
   (`algorithms/spectrum_assignment.py`) restricted to the slots inside the
   band every amplifier on the path passes (`backend.amplifier_bands`,
   GNPy's `find_elements_common_range`) — propagate the path
   through the active backend to obtain an `OpmBaseline`, and check
   `GSNR ≥ required_gsnr(format) + rmsa.qot_margin_db`. A propagation that
   fails (`PropagationError`, or no result) skips that (path, format) with the
   reason in the refusal; nothing is admitted without a verdict. Propagations are
   memoised for the duration of one admission, keyed by path, central
   frequency, launch power and symbol rate, so formats occupying the same
   block share one.
4. The first (candidate, format, block) that passes is admitted: the block is
   allocated, the format in effect is written onto the service, its
   propagation seeds `_baseline_cache`, the EDFA tracker is told a channel was
   added, and the T-API object is returned with the assigned spectrum on its
   end-points.
5. If no candidate passes, the request is refused with a RESTCONF error body
   explaining which constraint failed.
6. Under a backend whose baselines depend on the line load
   (`backend.uses_line_load`, the EGN backend), the new channel is a
   neighbour of every lightpath sharing a fiber with it: their baselines are
   recomputed with it lit (at its frequency, symbol rate and power, and with
   the default `physics.nli_model: egn` its modulation format, through the
   excess kurtosis `LitChannel` carries), and their `operational-state` follows (`DISABLED`
   below the format's required GSNR). Admission evaluates the candidate with
   the existing lightpaths lit (`_line_load`).

All of this runs under `_admission_lock`, so concurrent admissions never
pick the same block. A replacement (`replace_service`, the T-API `PUT`)
detaches the old service, admits the new one, and on refusal reattaches the
old one unchanged.

Admission also creates the service's `tapi-oam` oam-job, the anchor of its
records on the measurement stream; a replacement detaches the job with the old
service and reattaches it if the new one is refused. Deletion reverses all of
this: slots are released, `invalidate_baseline(uuid)` drops the cached
propagation, the EDFA tracker records the drop event, the oam-job is removed,
and under the EGN backend the lightpaths that shared a fiber with it are
re-evaluated before the request returns, as an admission's are
(`_reevaluate`, over a line load built once for all of them), so no
neighbour's `operational-state` lags the change.

### Reading OPM

`GET /internal/opm/{uuid}`, a gNMI stream record, and a Prometheus scrape all
funnel into the same computation (`sample_service_opm` for the first two):

1. Fetch the cached `OpmBaseline` for the service (propagating once if absent).
2. Call `physics/transients/cascade.py:apply_all_transients(baseline, t, …)`
   with the current wall-clock time and the context's `EdfaStateTracker`.
3. The cascade evaluates the four models, combines them on separate GSNR and
   OSNR tracks, and recomputes BER and Q from the perturbed GSNR, then the
   post-FEC BERs and GMI from those (`physics/fec.py`, configured by `fec`).

The baseline propagation is the expensive step and is cached; the transient
evaluation is cheap and deliberately *not* cached, which is what makes every
read reflect the current instant.

### Changing parameters by path

`POST /config/parameters` and `POST /config/parameters/changes`

1. `state/parameter_path.py` parses each path and resolves it against the
   backend's `uid_map` and `supported_attributes()` schema, so the same path
   language works under GNPy and EGN. `/Service` scopes use the
   element → service reverse index; `/Link` scopes use an inline-element →
   terminal index built at startup by walking the elements the backend
   propagates over: GNPy's designed network, or the EGN backend's
   `element_topology`, which is the same design (both contain the boosters,
   preamplifiers and split fibers the parsed topology lacks). Route
   constraints use a second index over the routing graph, which under EGN is
   the parsed topology.
2. `state/parameter_ops.py` computes every resulting value from the values
   before the batch and checks them all — range, type, no parameter written
   twice — collecting every error before refusing. A dry run stops here.
3. `TapiContext.apply_element_overrides_atomic` writes the batch through
   `apply_element_overrides`, which records the overrides and invalidates the
   affected baselines. A write failing despite validation rolls back the earlier
   ones, so a batch lands entirely or not at all.

The twin keeps no clock for these. A gradual change (a soft failure) is the
`twinlight-soft-failure` client calling step 3 repeatedly: it plans a scenario
with one dry run of `/changes`, then sends each tick's values for every due ramp
in one `POST /config/parameters`. Timing, ramp shapes and recovery therefore
live entirely in the client, and the twin's state is always just its current
parameter values — which is also all a snapshot needs to capture.

### Changing parameters through the transparent controller

`PUT`, `PATCH`, YANG Patch and `DELETE` on `/transparent/data/…` (running) or
`/transparent/ds/candidate/…`, and `POST /transparent/operations/commit`

1. `transparent/path.py` parses the path — from the *undecoded* request path,
   so `%2F` stays inside a segment — and `transparent/tree.py` resolves it
   against a tree built on demand from the live context. The tree is a view:
   `/ElementList`, `/NodeList`, `/LinkList/…/ElementList` and
   `/ServiceList/…/ElementList` all reach the same element leaves.
2. `transparent/datastore.py` turns the request into a change set
   `{LeafKey: value | REVERT}`. Only two kinds of key exist — an element
   attribute and a twin-config field — so every view writes the same leaf.
3. The whole change set is validated (backend allow-list bounds for element
   attributes, the pydantic model for twin config, cross-field rules on the
   section as it would be after the change), reporting every error.
4. A running write applies it: `apply_element_overrides_atomic` for element
   values and failures, `revert_element_overrides` / `revert_twin_overrides`
   for reverts, `apply_twin_overrides` for twin config. These are the methods
   `/config` uses, so baselines, override records and snapshots follow. A
   candidate write stores the change set instead, and `commit` applies the
   accumulated set the same way.

Two pieces of `TapiContext` state exist for this interface:

- **the running revision** (`ctx.revision`), bumped by every configuration
  change through any of those methods — whichever router called them. It is
  the running datastore's ETag, so a conditional write through `/transparent`
  notices a change made through `/config/set`;
- **startup values** (`_element_startup`, `_startup_config`): before an element
  attribute is first written, its value and the backend's capture token are
  recorded; the token restores exactly what the engine stored, an unset value
  included. Reverts — and `restore_from`, which now reverts before reapplying a
  snapshot — use them.

The QoT what-if (`validate` with `with-qot-impact`) is
`TapiContext.preview_qot`: under `_propagation_lock` it writes the changed
attributes to the live elements, propagates each affected service's allocated
path, and restores every attribute from its capture token in a `finally`.
Backend propagation does not yield to the event loop, so no other request can
observe the tentative values; nothing is cached.

## Concurrency

- One asyncio event loop hosts uvicorn, the gRPC server, the stream sampler,
  and every request. The sampler samples every service once per tick whether or
  not anyone is subscribed; subscribers wait on an `asyncio.Condition` and are
  handed the same logged record objects.
- `TapiContext._propagation_lock` (an `asyncio.Lock`) serialises physical-layer
  propagation. GNPy propagation mutates element state, so concurrent
  propagations would interfere; path elements are additionally deep-copied
  before propagation so cached network state is never mutated.
- Everything else is single-threaded by construction, so no further locking is
  needed.

## Caches

| Cache | Key | Invalidated by |
|-------|-----|----------------|
| `_gnpy_uid_map` | element UID | built at startup; rebuilt by a redesign |
| `_route_cache` | `(src_uid, dst_uid)` | topology mutation (e.g. link failure) |
| `_baseline_cache` | service UUID | service deletion, `/config` parameter change (including `/config/parameters` batches), link failure |
| `_lit_channel_memo` | service UUID | never needs to be: each entry is checked on use against the allocation and service objects it was built from (replaced, never mutated) and the launch power and format; deletion drops the entry to save memory |
| EGN `_route_bands`, `_route_lit_fibers` | route (UID tuple) | bands: never (equipment models, not runtime-writable); lit fibers: every cut or restore |
| EGN `_link_plans` | link | any write or revert of an element of the link (`_invalidate`). Holds the reference channel's power at every amplifier and fiber input, each amplifier's operating gain and band-average NF, and, where an amplifier's model varies over frequency, the link profile: each stage's power offset and each amplifier's NF ripple as functions of frequency |
| `_physical_context_cache` | running revision | any configuration change (every write that bumps the revision: element parameters, redesign, link failure, twin config, restore). Holds the T-API `physical-context` tree, built from each element's UID, kind, `type_variety` and position (`metadata.location`, served as `geolocation`); frozen models and tuples, so no request can change the shared object |

## Middleware

Starlette middlewares, applied in `app.py`. Order matters: the last one added
runs outermost, so a request meets them bottom-up in this table (CORS first,
then authentication, then the rest):

| Middleware | Purpose |
|------------|---------|
| `CORSMiddleware` | Answers preflights and adds CORS headers, including to a 401, so a browser client can read it. |
| `RestconfHeadersMiddleware` | Stamps `Content-Type: application/yang-data+json` on every JSON body under the RESTCONF root (the API resource included) and `Cache-Control: no-cache` on every RESTCONF response (RFC 8040 §3.3, §5.5). Just inside CORS, so a 401 gets them too. |
| `HeadMiddleware` | Runs a `HEAD` as the `GET` it mirrors and drops the body (RFC 8040 §4.2), on every route. Outside authentication, so a `HEAD` is authenticated as its `GET` would be and a 401 to it has no body either. |
| `TokenAuthMiddleware` | Only when API tokens are configured. A pure ASGI middleware that rejects every request without a valid bearer token (401, RFC 6750 challenge, RFC 8040 `access-denied` body) before routing; `/health` is the one exemption. Without tokens it is not installed. Its gRPC counterpart, `streaming/interceptors.py:TokenAuthInterceptor`, checks the same `app.state.authenticator` and is likewise installed only with tokens. |
| `PathDecodeMiddleware` | URL-decodes `%3A` → `:` before routing. Browsers percent-encode colons in paths per the WHATWG URL spec, but T-API RESTCONF paths contain literal colons. |
| `RestconfRequestMiddleware` | Under the RESTCONF root only, after authentication: refuses an unexpected or repeated query parameter (400), an `Accept` without JSON (406) and a body that is not JSON (415), as RFC 8040 §4.8 and §5.2 require. |
| `ConditionalRequestMiddleware` | `api/conditional.py`. On the datastore and the data resources: adds `ETag` and `Last-Modified` to a `2xx` `GET`, evaluates `If-Match`, `If-None-Match`, `If-Modified-Since` and `If-Unmodified-Since` (`304`, `412`; RFC 8040 §3.4.1, RFC 9110 §13) and applies `content=config`/`nonconfig` (§4.8.1) as a filter over the handler's body. Every unsafe request on any path holds `ctx.write_gate` shared, a conditional RESTCONF write exclusively, so no write lands between a precondition and its write. The validators live in the state layer (`state/revision.py`), moved by `TapiContext`'s mutators. |
| `OptionsMiddleware` | Answers `OPTIONS` on every route with `200` and the `Allow` set a 405 there would name, plus `Accept-Patch` on a RESTCONF resource that takes `PATCH` (RFC 8040 §4.1). Inside authentication and path decoding. |
| `AllowHeaderMiddleware` | Innermost. Rewrites the `Allow` header of every 405 to name all the methods the resource serves (RFC 9110 §15.5.6), from the router's own matching, plus `HEAD` where `GET` is and `OPTIONS`: Starlette names only the first route that matches the path, and FastAPI registers one route per method. A route added later is covered automatically; only a handler that refuses a method its route serves (`api/transparent.py:refused_methods`) has to say so. |

## Extension points

- **A new physical-layer backend**: implement the `PhysicalBackend` Protocol in
  `physics/backend.py` and register it in the backend selection in `app.py`.
  The Protocol is structural, so no inheritance is required.
- **A new transient model**: add a pure function (or a stateful tracker, as the
  EDFA model does) under `physics/transients/`, then compose it in
  `cascade.py:apply_all_transients` — deciding explicitly whether it feeds the
  GSNR track, the OSNR track, or both.
- **A new RMSA policy**: `algorithms/` holds routing and spectrum assignment as
  independent functions; both are called from the admission path in
  `TapiContext`.
- **Multi-band**: the spectrum grid is parameterised (`spectrum.num_slots`,
  `slot_width_ghz`, `center_frequency_thz`) but the physics currently assumes
  C-band only.
