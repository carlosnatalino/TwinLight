# T-API v2.1.3 adapter

The adapter serves ONF T-API v2.1.3 over RESTCONF (RFC 8040) in front of a
TwinLight twin, which speaks T-API v2.6.0. It exists for ETSI TeraFlowSDN
(TFS), whose `transport_api` device driver speaks v2.1.3, and serves any other
v2.1.3 client the same way. It implements the standard and nothing else:
[COMPLIANCE.md](COMPLIANCE.md) states what it implements, what it refuses
and why, and the requests TFS's `develop` branch sends that are not v2.1.3
(they are refused, with the standard form of each).

The adapter is a component of its own. It runs in its own container, reaches
the twin over HTTP only, and keeps no state the twin does not hold, so either
side restarts without the other. It reads and writes the twin through the
twin's public T-API v2.6.0 RESTCONF (`/restconf/data/tapi-common:context`,
one conditional `PUT` per edit). It makes two reads beyond T-API, for what
v2.6.0 has no equivalent the twin serves:

- `GET /internal/services/{uuid}`, the route the twin admitted each lightpath
  on, because a v2.1.3 connection reports its route node by node;
- `GET /transparent/data/…`, the twin's guard band, slot width and channel
  spacings, when a service asks for the width of its media channel and not for
  its band ([COMPLIANCE.md § 5](COMPLIANCE.md#5-connectivity-services)).

```
TeraFlowSDN / v2.1.3 client
        │  RESTCONF, T-API v2.1.3            port 8213
        ▼
tapi213 adapter (this directory)
        │  RESTCONF, T-API v2.6.0  +  GET /internal/services/{uuid}, /transparent/data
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
then, HTTPS with client certificates or tokens (§ Authentication). The
container reaches the twin through the host (`host.docker.internal`). To reach
it on the twin's own compose network instead, set `TWIN_BASE_URL=http://twin:8080` and attach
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
TWIN_BASE_URL=http://localhost:8080 python -m tapi213
```

## Configuration

The adapter reads its settings from the environment when it starts.

| Variable | Default | Meaning |
|---|---|---|
| `TWIN_BASE_URL` | `http://twin:8080` in the image, the host's port 8080 in the compose file | The twin, as the adapter reaches it. |
| `TWINLIGHT_API_TOKEN` | unset | The bearer token the adapter presents to the twin. Needed when the twin has `TWINLIGHT_API_TOKENS` set. |
| `ADAPTER_API_TOKENS` | unset | Comma-separated tokens the adapter accepts from its clients (§ Tokens). |
| `ADAPTER_TLS_CERT_FILE`, `ADAPTER_TLS_KEY_FILE` | unset | The server's certificate (PEM, followed by any intermediate CAs) and its key. Set, the port serves HTTPS only, TLS 1.2 or later. Each needs the other. |
| `ADAPTER_TLS_CLIENT_CA_FILE` | unset | The CA certificates (PEM) that clients' certificates must chain to. Set, a client certificate authenticates. Needs the two above. |
| `ADAPTER_TLS_CERT_TO_NAME` | `* san-any` | How a client certificate becomes a username (§ Usernames from certificates). Needs `ADAPTER_TLS_CLIENT_CA_FILE`. |
| `ADAPTER_POLL_SECONDS` | 5 | How often the adapter reads the twin while a notification subscription is ACTIVE. |
| `ADAPTER_CACHE_SECONDS` | 1 | How long one read of the twin serves reads of the adapter. Every edit reads the twin afresh. |
| `ADAPTER_HTTP_TIMEOUT` | 120 | Seconds the adapter waits for the twin. Admitting a lightpath runs the twin's propagation. |
| `ADAPTER_LOG_LEVEL` | INFO | The adapter's own log level. |
| `ADAPTER_HOST`, `ADAPTER_PORT` | `127.0.0.1` (`0.0.0.0` in the image), 8213 | The address and port `python -m tapi213` listens on, inside the container. |

The compose file passes these on, except `ADAPTER_HOST` and `ADAPTER_PORT`,
and takes the host's paths for the three files. Its own variables
(`TAPI213_ADAPTER_BIND`, `TAPI213_ADAPTER_PORT`, `TAPI213_ADAPTER_USER`) are
listed at its top.

## Authentication

RESTCONF requires TLS and client authentication (RFC 8040 §2). The adapter
implements both, and both are off until they are configured, so that it runs
locally with no setup. T-API v2.1.3 itself defines no authentication.
[COMPLIANCE.md § 9](COMPLIANCE.md#9-transport-and-authentication-rfc-8040-2)
states which requirement each configuration meets.

| `ADAPTER_TLS_CERT_FILE`, `_KEY_FILE` | `ADAPTER_TLS_CLIENT_CA_FILE` | `ADAPTER_API_TOKENS` | The port serves | Who is served |
|---|---|---|---|---|
| – | – | – | HTTP | everyone (the default; local use only) |
| – | – | set | HTTP | a client with a token, which crosses the network in the clear |
| set | – | – | HTTPS | everyone |
| set | – | set | HTTPS | a client with a token |
| set | set | – | HTTPS | a client with a certificate |
| set | set | set | HTTPS | a client with either one |

A request without valid credentials gets `401` with an `access-denied`
RESTCONF error. `GET /health` is the one path served without credentials.
With authentication on, the adapter logs each POST, PUT, PATCH and DELETE
with the client's username.

### Tokens

With `ADAPTER_API_TOKENS` set, a request presents one of the tokens, either
as a bearer token (`Authorization: Bearer <token>`) or as the password of
HTTP Basic authentication, with any user name. The tokens are compared in
constant time and never logged.

The adapter's own token to the twin is `TWINLIGHT_API_TOKEN`, one of the
twin's `TWINLIGHT_API_TOKENS`. Giving the adapter a named token of its own
(`tapi213:<token>`) lets the twin's log tell its requests apart and revoke it
alone. When the adapter is open (neither tokens nor a client CA) and its port
is published beyond this host, anyone who reaches the port uses the twin with
the adapter's token, so the compose file binds the port to `127.0.0.1` by
default.

### HTTPS and client certificates

`scripts/dev-pki.sh` makes a CA, a server certificate and a client
certificate for development, in `integrations/tapi-v2.1.3/pki/`, which git
ignores. `SERVER_SAN` holds the names and addresses clients reach the adapter
at, and `CLIENT_SAN` the client's identity. From the repository root:

```bash
SERVER_SAN="DNS:localhost,IP:127.0.0.1,IP:192.0.2.10" CLIENT_SAN="DNS:teraflowsdn" \
  integrations/tapi-v2.1.3/scripts/dev-pki.sh

export ADAPTER_TLS_CERT_FILE=pki/server.crt ADAPTER_TLS_KEY_FILE=pki/server.key
export ADAPTER_TLS_CLIENT_CA_FILE=pki/ca.crt
export TAPI213_ADAPTER_USER="$(id -u):$(id -g)"      # the key's owner, see below
docker compose -f integrations/tapi-v2.1.3/docker-compose.yml up --build -d

cd integrations/tapi-v2.1.3
curl --cacert pki/ca.crt --cert pki/client.crt --key pki/client.key \
  https://localhost:8213/restconf/operations
ADAPTER_CA_FILE=pki/ca.crt ADAPTER_CLIENT_CERT_FILE=pki/client.crt \
  ADAPTER_CLIENT_KEY_FILE=pki/client.key scripts/smoke.sh https://localhost:8213
```

With the compose file the three file settings are paths on the host, relative
to the compose file's directory or absolute. Each file is mounted read-only,
on its own. The adapter reads them when it starts, so a renewed certificate
needs a restart.

**The container's user must be able to read the key.** The image runs as uid
1000, and a key is normally readable by its owner only. Either run the adapter
as the key's owner, with `TAPI213_ADAPTER_USER=<uid>:<gid>` as above (it
writes nothing, so any uid works), or give the key to uid 1000
(`sudo chown 1000 server.key && sudo chmod 400 server.key`). A key with a
passphrase is not supported.

The adapter never falls back to HTTP. One of certificate and key without the
other, a client CA without them, a file it cannot read, and a key that is not
the certificate's each stop the start with a message that names the setting.

A client certificate must be issued by a CA in `ADAPTER_TLS_CLIENT_CA_FILE`
(an intermediate CA suffices there, without its root) and, if it has an
extended key usage, allow `clientAuth`. Otherwise the connection ends in the
TLS handshake. Python's TLS server neither logs that nor tells the client
why; `openssl verify -purpose sslclient -CAfile ca.crt client.crt` does.

The adapter accepts every certificate those CAs issue, so use a CA that
issues certificates for this purpose only. It does not check revocation
lists: to shut out one certificate, replace the CA.

### Usernames from certificates

The RESTCONF username of a client with a certificate comes from the
certificate, by the algorithm of RFC 7589 §7. `ADAPTER_TLS_CERT_TO_NAME` is
its ordered list of entries, separated by `;`:

```
<fingerprint> <map type> [<username>]
```

The fingerprint is the SHA-256 of a client certificate, or of a CA in
`ADAPTER_TLS_CLIENT_CA_FILE` for the certificates it issued, as `openssl x509
-noout -fingerprint -sha256` prints it. `*` stands for any of those CAs.

| Map type | Username |
|---|---|
| `specified` | the one that follows in the entry |
| `san-rfc822-name` | the certificate's e-mail address, its host part in lowercase |
| `san-dns-name` | its DNS name, in lowercase |
| `san-ip-address` | its IP address: `192.0.2.1`, or 32 hexadecimal digits for IPv6 |
| `san-any` | the first of these three in the certificate |
| `common-name` | its common name (deprecated by RFC 7589) |

The default is `* san-any`. The first entry that matches the certificate and
gives a username decides:

```bash
ADAPTER_TLS_CERT_TO_NAME="79:8E:…:4D:33 specified tfs-lab; * san-any; * common-name"
```

When no entry gives a username, the adapter closes the connection before it
reads a request, as RFC 7589 §7 (d) requires, and logs a warning with the
certificate's fingerprint. The client sees the connection close, whether or
not it also sends a token. With the default this happens to a certificate
without an e-mail address, DNS name or IP address in its subjectAltName. Add
`* common-name` to accept such certificates.

The username identifies the client in the log. It grants nothing: every
authenticated client may do everything the adapter serves.

## Connecting TeraFlowSDN

Add the twin to TFS as a device with the `transport_api` driver, the
adapter's address and port 8213. TFS then discovers the SIPs as endpoints of
type `PHOTONIC_MEDIA:FLEX:G_6_25GHZ:BIDIRECTIONAL` (its `config_getter`, run in
`test_tfs.py`). The credentials go in the device's settings:

| Adapter | TFS device settings |
|---|---|
| open, HTTP | none |
| `ADAPTER_API_TOKENS` | `username` (any) and `password` (a token) |
| HTTPS | `scheme`: `"https"`, and `ca_cert_file`: the CA of the adapter's certificate. `verify_certs` (default true) stays on. |
| HTTPS and `ADAPTER_API_TOKENS` | those, and `token`, or `username` and `password` |
| HTTPS and `ADAPTER_TLS_CLIENT_CA_FILE` | those, and `client_cert_file` and `client_key_file` |

The files are paths where TFS's Device component runs, and the adapter's
certificate must name the address TFS uses (`SERVER_SAN`). `scheme`,
`verify_certs`, `token` and the certificate files need a TFS release whose
`transport_api` driver has them (ETSI TeraFlowSDN merge request !524). An
earlier driver sends `username` and `password` only.

Service creation depends on the TFS release. With ETSI TeraFlowSDN merge
request !524, TFS sends standard v2.1.3 bodies with the driver's credentials,
and an error from the adapter fails the TFS service. Its service handler asks
by default for a 50 GHz media channel without naming a band: the twin chooses
the band, and its 56.25 GHz media channel (with the example configurations) is
wide enough. A wider request, such as 75 GHz, gets a `400` with the width
available.

TFS's `develop` branch, without !524, cannot create services through the
adapter. Its three request builders send bodies that are not v2.1.3, and the
adapter refuses them with a `400` that names the member at fault.
[COMPLIANCE.md § TeraFlowSDN](COMPLIANCE.md#teraflowsdn) lists each deviation
and its standard form, and `tests/test_tfs.py` holds both. Two of the three
paths (optical slices and media channels) also post without the driver's
credentials and record success whatever the answer, so with authentication
on they get `401`, and TFS does not report it.

## Endpoints

| Resource | Methods |
|---|---|
| `/.well-known/host-meta` | GET: the RESTCONF root, `/restconf` (RFC 8040 §3.1) |
| `/restconf`, `/restconf/yang-library-version` | GET, HEAD, OPTIONS |
| `/restconf/data[/<path>]` | GET, HEAD, OPTIONS, POST, PUT, PATCH, DELETE |
| `/restconf/operations[/<module>:<rpc>]` | GET the list; POST invokes one of the 25 RPCs |
| `/streams/tapi-notification-<uuid>` | GET: a subscription's events, `text/event-stream` |
| `/health` | GET: `{"status": "ok" \| "degraded", "twin-reachable": …}`, always 200, the one path that needs no credentials |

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
request bodies. `tests/test_tls.py` covers HTTPS and client certificates over
real TLS connections, with certificates it makes at run time (it needs the
`openssl` command and skips without it). CI runs them all, builds the image,
and runs `scripts/smoke.sh` against the image in front of a native twin, over
HTTP and over HTTPS with a client certificate.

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
YANG Patch. It has no authorization: an authenticated client may do everything.
It reaches the twin over HTTP, because the twin does not serve HTTPS.
