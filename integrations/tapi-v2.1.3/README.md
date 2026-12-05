# T-API v2.1.3 adapter

The adapter serves ONF T-API v2.1.3 over RESTCONF (RFC 8040) in front of a
TwinLight twin, which speaks T-API v2.6.0. It exists for ETSI TeraFlowSDN
(TFS), whose `transport_api` device driver speaks v2.1.3, and serves any other
v2.1.3 client the same way. It implements the standard and nothing else:
[COMPLIANCE.md](COMPLIANCE.md) states what it implements, what it refuses
and why, and the requests TFS sends today that are not v2.1.3 (they are
refused, with the standard form of each).

The adapter is a component of its own. It runs in its own container, reaches
the twin over HTTP only, and keeps no state the twin does not hold, so either
side restarts without the other. It reads and writes the twin through the
twin's public T-API v2.6.0 RESTCONF (`/restconf/data/tapi-common:context`,
one conditional `PUT` per edit). It makes one read beyond T-API,
`GET /internal/services/{uuid}`, for the route the twin admitted each
lightpath on, because a v2.1.3 connection reports its route node by node and
v2.6.0 has no equivalent the twin serves.

```
TeraFlowSDN / v2.1.3 client
        │  RESTCONF, T-API v2.1.3            port 8213
        ▼
tapi213 adapter (this directory)
        │  RESTCONF, T-API v2.6.0  +  GET /internal/services/{uuid}
        ▼
TwinLight twin                                port 8080
```

## What a v2.1.3 client sees

| v2.1.3 | from the twin |
|---|---|
| `service-interface-point`, with `media-channel-service-interface-point-spec/mc-pool` in MHz | the twin's SIPs and their spectrum capability |
| `topology-context`: nodes, node edge points, links, `nw-topology-service` | the twin's topology |
| `connectivity-service` | one lightpath (UNIDIRECTIONAL) or two, one each way (BIDIRECTIONAL) |
| `connection` and its `lower-connection`s, `connection-end-point`s in each node edge point's `cep-list` | the route each lightpath was admitted on, one cross-connection per node |
| `otsi-termination`, `media-channel/occupied-spectrum` on the CEPs | the channel the twin chose: centre frequency, format, launch power, media channel |
| `path-computation-context` | the twin's path computation services and their candidate paths |
| `notification-context`, event streams | the adapter's own subscriptions, raised by polling the twin |

A service the adapter admitted reads back with the configuration its client
sent. A lightpath created another way (the twin's own API, its web UI, a
scenario) is a v2.1.3 service too, with a configuration derived from the
lightpath. Every body the adapter serves is checked against the v2.1.3 YANG
in its tests.

## Running

The twin must be up first, with its REST port reachable from the adapter's
container. From the repository root, with the twin of the root
`docker compose up` publishing port 8080 on the host:

```bash
docker compose -f integrations/tapi-v2.1.3/docker-compose.yml up --build -d
integrations/tapi-v2.1.3/scripts/smoke.sh            # http://localhost:8213
```

The compose file publishes the adapter on `127.0.0.1:8213`, this host only.
A TFS controller on another host needs `TAPI213_ADAPTER_BIND=0.0.0.0` and,
then, `ADAPTER_API_TOKENS` (§ Authentication). The container reaches the
twin through the host (`host.docker.internal`). To reach it on the twin's
own compose network instead, set `TWIN_BASE_URL=http://twin:8080` and attach
the service to that network (`twinlight_default` for the root stack) with an
override file:

```yaml
# integrations/tapi-v2.1.3/docker-compose.override.yml
services:
  tapi213-adapter:
    networks: [twin]
networks:
  twin:
    external: true
    name: twinlight_default
```

Outside Docker, from a checkout with the twin's virtual environment:

```bash
cd integrations/tapi-v2.1.3/adapter
TWIN_BASE_URL=http://localhost:8080 uvicorn tapi213.app:create_app --factory --port 8213
```

## Configuration

The adapter reads its settings from the environment when it starts.

| Variable | Default | Meaning |
|---|---|---|
| `TWIN_BASE_URL` | `http://twin:8080` in the image, the host's port 8080 in the compose file | The twin, as the adapter reaches it. |
| `TWINLIGHT_API_TOKEN` | unset | The bearer token the adapter presents to the twin. Needed when the twin has `TWINLIGHT_API_TOKENS` set. |
| `ADAPTER_API_TOKENS` | unset | Comma-separated tokens the adapter requires of its clients. Unset, it requires none. |
| `ADAPTER_POLL_SECONDS` | 5 | How often the adapter reads the twin while a notification subscription is ACTIVE. |
| `ADAPTER_CACHE_SECONDS` | 1 | How long one read of the twin serves reads of the adapter. Every edit reads the twin afresh. |
| `ADAPTER_HTTP_TIMEOUT` | 120 | Seconds the adapter waits for the twin. Admitting a lightpath runs the twin's propagation. |
| `ADAPTER_LOG_LEVEL` | INFO | The adapter's own log level. |
| `ADAPTER_PORT` | 8213 | The port inside the container. |

## Authentication

Authentication is off unless `ADAPTER_API_TOKENS` is set. With it set, every
request except `GET /health` presents one of the tokens, either as a bearer
token (`Authorization: Bearer <token>`) or as the password of HTTP Basic
authentication, with any user name. The second form is the one TFS sends:
its `transport_api` device takes `username` and `password` settings. A
request without a valid token gets `401` with an `access-denied` RESTCONF
error. The tokens are compared in constant time and never logged.

The adapter's own token to the twin is `TWINLIGHT_API_TOKEN`, one of the
twin's `TWINLIGHT_API_TOKENS`. Giving the adapter a named token of its own
(`tapi213:<token>`) lets the twin's log tell its requests apart and revoke it
alone. When the adapter is open (no `ADAPTER_API_TOKENS`) and its port is
published beyond this host, anyone who reaches the port uses the twin with
the adapter's token, so the compose file binds the port to `127.0.0.1` by
default.

## Connecting TeraFlowSDN

Add the twin to TFS as a device with the `transport_api` driver, the
adapter's address and port 8213, and, when `ADAPTER_API_TOKENS` is set,
`username` (any) and `password` (a token) in the device's settings. TFS then
discovers the SIPs as endpoints of type
`PHOTONIC_MEDIA:FLEX:G_6_25GHZ:BIDIRECTIONAL` (its `config_getter`, run in
`test_tfs.py`).

TFS's service creation does not work against the adapter as TFS is written
today. Its three request builders send bodies that are not v2.1.3, and the
adapter refuses them with a `400` that names the member at fault.
[COMPLIANCE.md § TeraFlowSDN](COMPLIANCE.md#teraflowsdn) lists each deviation
and its standard form, and `tests/test_tfs.py` holds both. Two of the three
paths (optical slices and media channels) also post without the driver's
credentials and record success whatever the answer, so with
`ADAPTER_API_TOKENS` set they get `401`, and TFS does not report it.

## Endpoints

| Resource | Methods |
|---|---|
| `/.well-known/host-meta` | GET: the RESTCONF root, `/restconf` (RFC 8040 §3.1) |
| `/restconf`, `/restconf/yang-library-version` | GET, HEAD, OPTIONS |
| `/restconf/data[/<path>]` | GET, HEAD, OPTIONS, POST, PUT, PATCH, DELETE |
| `/restconf/operations[/<module>:<rpc>]` | GET the list; POST invokes one of the 25 RPCs |
| `/streams/tapi-notification-<uuid>` | GET: a subscription's events, `text/event-stream` |
| `/health` | GET: `{"status": "ok" \| "degraded", "twin-reachable": …}`, always 200, never authenticated |

## Testing

The tests need the twin's development environment (`uv pip install -e
".[dev]"` at the repository root). Run them from the root:

```bash
.venv/bin/pytest integrations/tapi-v2.1.3/adapter/tests -q
cd integrations/tapi-v2.1.3/adapter && ../../../.venv/bin/mypy --strict tapi213
```

Unit tests cover the YANG codec, resource paths, the compiled schema, unit
conversions and the notification store. Contract tests run the adapter
against a real twin built in-process over the routing tests' five-ROADM mesh
(`tests/fixtures/mesh_network.json`), through the same HTTP client the
container uses. They check every served body against the YANG, both sides of
each provisioning (the v2.1.3 view and the lightpath the twin got), the RFC
8040 protocol rules, all 25 RPCs, event streams over a real socket, and TFS's
request bodies. CI runs them, builds the image, and runs
`scripts/smoke.sh` against the image in front of a native twin.

The schema the adapter validates against, `tapi213/schema/tapi-v2.1.3.json`,
is compiled from ONF's published v2.1.3 YANG modules by
`tools/gen_schema.py` (pyang). Regenerate it only from those modules.

## Limitations

The adapter provisions what the twin provisions, a point-to-point photonic
lightpath on one channel, and refuses every other request with `501`
(COMPLIANCE.md lists them). Notifications come from comparing reads of the
twin every `ADAPTER_POLL_SECONDS`, so a change undone within one interval
raises none, and subscriptions end when the adapter restarts. The adapter
serves JSON only, without the optional RESTCONF query parameters (`depth`,
`fields`, `filter`, `with-defaults`, `start-time`, `stop-time`) and without
YANG Patch.
