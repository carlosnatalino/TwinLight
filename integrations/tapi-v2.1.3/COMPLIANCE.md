# T-API v2.1.3 compliance

The adapter implements ONF T-API v2.1.3 as its published YANG modules define
it, over RESTCONF (RFC 8040) with the JSON encoding of RFC 7951. It accepts
only what that YANG and those RFCs define, refuses the rest with the RESTCONF
error the RFCs assign, and serves only data the YANG defines. The tests check
every body it serves against the YANG (`tests/support213.py:assert_valid`).
This document lists what the adapter implements, what it refuses, how v2.1.3
maps onto the twin's v2.6.0, which of RFC 8040's security requirements it
meets in which configuration (§ 9), and where TeraFlowSDN's requests depart from
v2.1.3.

## 1. Modules

| Module | Revision | |
|---|---|---|
| tapi-common | 2020-04-23 | implemented |
| tapi-topology | 2020-04-23 | implemented (read-only) |
| tapi-connectivity | 2020-06-16 | implemented |
| tapi-path-computation | 2020-04-23 | implemented |
| tapi-notification | 2020-06-16 | implemented (polled, § 7) |
| tapi-photonic-media | 2020-06-16 | implemented (its augments, § 5) |
| tapi-oam, tapi-equipment, tapi-virtual-network, tapi-streaming, tapi-odu, tapi-dsr, tapi-eth | v2.1.3 | imported only: no data nodes, no RPCs |

`/restconf/data/ietf-yang-library:yang-library` (RFC 8525) and its RFC 7895
form `modules-state` list them. The schema is compiled from the published
modules by `tools/gen_schema.py` and ships with the adapter
(`tapi213/schema/tapi-v2.1.3.json`).

## 2. RESTCONF (RFC 8040)

| Feature | Behaviour |
|---|---|
| Root discovery (§3.1) | `/.well-known/host-meta` names `/restconf`. |
| API resource (§3.3) | `/restconf`, `/restconf/yang-library-version` (2019-01-04). |
| Datastore and data resources (§3.4, §3.5) | GET, HEAD, OPTIONS, POST (create, `201` with `Location`), PUT (`201` created, `204` replaced), plain PATCH (merge, §4.6.1), DELETE. |
| Operations (§3.6) | `/restconf/operations` lists the 25 RPCs. A POST of `{"<module>:input": …}` answers `{"<module>:output": …}`, or `204` when the RPC has no output or no output data. |
| `content` (§4.8.1) | `config`, `nonconfig`, `all`. |
| Other query parameters | `depth`, `fields`, `filter`, `insert`, `point`, `start-time`, `stop-time`, `with-defaults` are refused with `400 invalid-value`, as §4.8 requires of an unsupported parameter. |
| Entity-tags and timestamps (§3.4.1, §3.5.1) | `ETag` and `Last-Modified` on every read: one validator for the configuration (`content=config`), one for all data. `If-Match`, `If-None-Match`, `If-Modified-Since` and `If-Unmodified-Since` are honoured (RFC 9110 §13). A write's `If-Match` may name either validator. |
| Media types | `application/yang-data+json` in and out. A body sent as `application/json` is accepted. XML gets `406` (Accept) or `415` (Content-Type), and YANG Patch (RFC 8072) gets `415`. |
| Defaults (RFC 6243, §9.1.2) | `basic-mode=explicit`: configuration reads back as the client set it, without the YANG defaults it left out. |
| Streams (§6) | One per notification subscription, `text/event-stream`, listed in `ietf-restconf-monitoring:restconf-state/streams`. |
| Errors (§7) | An `ietf-restconf:errors` body with `error-type`, `error-tag`, `error-path` (an RFC 7951 instance-identifier) and `error-info/bad-element` where one member is at fault. |

## 3. JSON encoding (RFC 7951)

The adapter checks every request body against the YANG and answers the first
fault it finds.

| Fault | Error |
|---|---|
| A member the node does not have, or a name that is not a member name (`"direction:"`) | `400 unknown-element`, naming the qualified form when the name exists in another module |
| A member of a module the server does not implement | `400 unknown-namespace` |
| A member qualified where its module does not change, or unqualified at the top level of a body | `400 malformed-message` |
| A value of the wrong JSON type: a number for int64, uint64 or decimal64 (strings in §6.1), a string for a boolean, an object for a list | `400 bad-element` |
| A value outside its type: an unknown enumeration or identity, an out-of-range number, too many fraction digits | `400 invalid-value` |
| An identityref of another module in simple form | `400 invalid-value`, naming the qualified form |
| A list entry without its keys | `400 missing-element` |
| Two entries with the same keys | `400 invalid-value`, app-tag `data-not-unique` |
| Too few or too many entries (`end-point` has at least two) | `400 operation-failed`, app-tag `too-few-elements` or `too-many-elements` |
| A body that is not JSON, or a member twice | `400 malformed-message` |

A write may carry state (`config false` members, as a read with `content=all`
returns them). The adapter checks that state and then ignores it.

## 4. The datastore

The configuration a client can change is the connectivity services, the path
computation services and the notification subscriptions. The twin derives
the rest of the configuration from its topology.

| Change | Answer |
|---|---|
| The context's `uuid` or `name`, or its deletion | `403 access-denied` |
| Creating or deleting a service interface point | `403 access-denied` |
| Changing a service interface point (its `administrative-state`, its name) | `501 operation-not-supported` |
| Writing a `config false` node (a topology, a connection) | `405 operation-not-supported`, with `Allow` |
| Replacing or deleting a whole list without keys | `405 operation-not-supported` |

An edit is applied to the v2.1.3 configuration, validated as a whole, and
committed to the twin in one conditional `PUT` of the twin's context. The
twin admits every lightpath of the edit or none. When the twin refuses (no
route, no spectrum, a quality-of-transmission below the format's threshold,
an occupied channel), the adapter relays the twin's status and message, and
nothing changes. When another client of the twin changed it in the meantime
(`412` from the twin), the adapter reads the twin again and retries. After
four attempts in all it answers `409 in-use`.

The twin keeps no v2.1.3 configuration. The adapter therefore stores each
service's configuration, as its client sent it, on the twin's lightpath, as
one entry of the lightpath's `name` list (value-name `tapi-v2.1.3-config`).
The adapter hides that entry from v2.1.3 clients and uses it only while the
lightpath still matches it. A lightpath that another client of the twin
created or changed reports a configuration derived from the lightpath. The
entry is visible to clients of the twin's own v2.6.0 interface.

## 5. Connectivity services

A connectivity service is one lightpath of the twin (`UNIDIRECTIONAL`, the
default) or two lightpaths, one each way (`BIDIRECTIONAL`). Both get the
channel the service names. When it names none, the twin assigns each the first
free channel of its own direction: the same one, unless one direction is
busier than the other. The following members are implemented.

| v2.1.3 member | Meaning in the twin |
|---|---|
| `uuid`, `name`, `administrative-state` | The lightpath's. The reverse lightpath of a bidirectional service gets a UUID derived from the service's. |
| `end-point` (two) | `INPUT` is the lightpath's source, `OUTPUT` its sink. Without a direction, the first end point is the source. A bidirectional service's end points are `BIDIRECTIONAL` or have no direction. |
| `end-point/layer-protocol-name`, `service-layer` | `PHOTONIC_MEDIA` |
| `end-point/layer-protocol-qualifier` | One of OTSi, OTSiA, OTSiMC, MC, NMC, OCH (`tapi-photonic-media:PHOTONIC_LAYER_QUALIFIER_*`) |
| `service-type` | `POINT_TO_POINT_CONNECTIVITY` |
| `otsi-…-spec/otsi-config/central-frequency` (MHz) | The channel's centre frequency (Hz), checked against the grid its `frequency-constraint` names (193.1 THz ± n × the granularity) |
| `otsi-…-spec/otsi-config/modulation` | `QPSK` is DP-QPSK and `16QAM` DP-16QAM. `UNDEFINED` lets the twin choose. |
| `otsi-…-spec/otsi-config/transmit-power/total-power` (dBm) | The channel's launch power (the twin counts 0.01 dBm) |
| `media-channel-…-spec/mc-config/spectrum` (MHz) | The media channel (Hz). The twin's grid has its slot edges at 190.696875 THz + n × 6.25 GHz. |
| `otsia-` and `mca-…-spec` | As their single-signal counterparts, with `number-of-otsi` or `number-of-mc` 1 |
| `requested-capacity` in TBPS, GBPS, MBPS, KBPS | The least dense format that carries the rate: DP-QPSK 100 Gb/s, DP-16QAM 200 Gb/s, DP-64QAM 300 Gb/s |
| `requested-capacity` in GHz or MHz | The width of the media channel. Alone, the least width, and the twin chooses the band (see below). With an `mc-config/spectrum`, exactly the width of that. |
| `route-objective-function` | `MIN_WORK_ROUTE_LATENCY`, the twin's ranking (shortest fibre first) |
| `is-exclusive` | `true`: the twin's spectrum assignment is always exclusive |
| `include-link`, `exclude-link`, `include-node`, `exclude-node` | The lightpath's topology constraint, mirrored for the reverse lightpath |

**A width without a band.** ONF TR-547 v1.1 §6.2.12, use case 2c, constrains
the spectrum of a service in one of two ways: the explicit band, or the
capacity, "used to implicitly define the spectrum band" with the
`requested-capacity` of the service. The twin has no such request. It gives a
format one width of media channel: its channel spacing in whole slots, plus the
guard band. With the example configurations that is 50 GHz + 6.25 GHz =
56.25 GHz for every format.

- A width up to that is admitted, as a rate is. The twin chooses the band. The
  configuration reads back as it was sent (50 GHz), and the CEPs report the
  band the lightpath occupies (56.25 GHz).
- A wider one gets `400 invalid-value`, and the message names the width
  available. A width of 0 gets `400 invalid-value` too. Nothing is written to
  the twin.
- TR-547 requires GHz. The value is a uint64, so a width that is not a whole
  number of GHz can only be sent in MHz, which the adapter accepts too.
- TR-547 makes the two ways mutually exclusive. The adapter accepts both
  together when they agree, and answers `400` when they do not.

The adapter reads what the width follows from in the twin's
`/transparent/data` (`Config/rmsa/default_guardband_slots`,
`Config/spectrum/slot_width_ghz` and the `spacing_ghz` of each format in
`ModulationList`) for each such request, because the guard band can change
while the twin runs. When a twin does not report them, a width without a band
gets `501 operation-not-supported`, and the band has to be named.

Every other configuration member gets `501 operation-not-supported`, with
its path. These include the resilience constraints, `diversity-exclusion`,
`coroute-inclusion`, the cost, latency and risk characteristics,
`max-allowed-*`, `route-direction`, `schedule`, `service-level`, the other
route objectives, `is-exclusive false`, other layers and qualifiers, CWDM, and
more than one signal or media channel per lightpath. A service the twin
admitted without a member it ignores would not be the service the client
asked for.

The values the twin chose (the channel, the format, the launch power) are
state, and v2.1.3 reports them on the connection end points
(`otsi-termination`, `media-channel/occupied-spectrum`). v2.1.3 has no 64QAM,
so a DP-64QAM lightpath reports `selected-modulation` `UNDEFINED`. Each
lightpath is a top-level connection with one lower connection per node of
its route, from the route the twin admitted it on
(`/internal/services/{uuid}`). Connection and CEP UUIDs are name-based
(RFC 9562 §5.5) on the twin's, so they are stable across reads.

The v2.1.3 port directions differ from v2.6.0's. A SIP or node edge point
the twin reports as `SOURCE` is `INPUT`, and one it reports as `SINK` is
`OUTPUT`.

## 6. Path computation

`compute-p-2-p-path` and a POST of a `path-comp-service` ask the twin for
the candidate routes between two SIPs, best first. They take the same
routing and topology constraints as a connectivity service.
`optimize-p-2-ppath` computes the paths again with new constraints, which
gives them new UUIDs. `delete-p-2-p-path` deletes the service that holds the
path. `objective-function` and `optimization-constraint` are accepted with
their `local-id` and `name` only, because the twin has no objective of its own
to set. v2.1.3 has no `requested-capacity` in path computation. The `capacity`
of an end point gets `501`, as it does on a connectivity service.

## 7. Notifications

The twin publishes no change notifications. While a subscription is
`ACTIVE`, the adapter reads the twin every `ADAPTER_POLL_SECONDS` and compares
each object with the previous read. The comparison raises `OBJECT_CREATION`,
`OBJECT_DELETION` and `ATTRIBUTE_VALUE_CHANGE` notifications for topologies,
nodes, links, node edge points, SIPs, connectivity services, connections,
CEPs, path computation services and paths (`get-supported-notification-types`).
A change to state leaves only is attributed to `RESOURCE_OPERATION`. The
twin has no alarms or thresholds, so `ALARM_EVENT` and
`THRESHOLD_CROSSING_ALERT` are not supported. A change undone between two
reads raises nothing.

Subscriptions honour their filter (notification types, object types, layer
protocols, object identifiers) and `include-content`. Each subscription keeps
its last 1000 notifications, read with `get-notification-list` or in the
datastore, and streams new ones at its `notification-channel/stream-address`.
`get-notification-list` refuses a `time-period` with `501`, because v2.1.3
defines that leaf as a string with no format. Subscriptions live as long as
the adapter process.

## 8. RPCs

All 25 RPCs of the implemented modules are served. Each one reads or edits
the same datastore a RESTCONF client sees, so an RPC and a GET never disagree.
`create-connectivity-service` is a POST of a service whose members are the
input's constraint containers, flattened as the data tree holds them, with a
new UUID. `update-connectivity-service` is a merge of the same.
`…-id-or-name` inputs match an object's `uuid` or the value of any of its
names. `update-service-interface-point` succeeds only when it leaves the SIP
as it is, and answers `501` otherwise.

## 9. Transport and authentication (RFC 8040 §2)

T-API v2.1.3 defines no authentication, in its YANG or in its OpenAPI files,
and neither do its reference implementation agreement (ONF TR-547 v1.1) and
TR-527. TR-547 §2 makes RESTCONF the transport, so RFC 8040 §2 applies, and
through it RFC 7589 §7.

**With no settings the adapter does not conform to RFC 8040 §2**: it serves
HTTP to anyone. That is for local use, and the compose file then publishes
the port on this host only. `ADAPTER_API_TOKENS` over HTTP does not conform
either, as the tokens cross the network in the clear. The configurations
that conform, except for the points marked "not met" below, are HTTPS
(`ADAPTER_TLS_CERT_FILE`, `ADAPTER_TLS_KEY_FILE`) with client certificates
(`ADAPTER_TLS_CLIENT_CA_FILE`), with tokens, or with both.

| Requirement | | When, and how |
|---|---|---|
| TLS is supported, and RESTCONF is not served without it (§2.1, MUST) | met with HTTPS | The port serves HTTPS only. A configuration that is incomplete or wrong stops the start instead of serving HTTP. |
| TLS follows the recommendations of RFC 7525, now RFC 9325 (§2.1, SHOULD) | met with HTTPS | TLS 1.2 and 1.3. For TLS 1.2, the ECDHE suites with AES-GCM or ChaCha20-Poly1305. No renegotiation, compression or 0-RTT (§12). |
| The `https` scheme and an X.509v3 server certificate (§2.2, MUST) | met with HTTPS | On port 8213, not on the scheme's default port 443. |
| The client validates the server's certificate and identity (§2.3, §2.4, MUST) | the client's part | The certificate must name the address the client uses. |
| Clients are authenticated for every protected resource (§2.5, MUST) | met with client certificates or tokens | Everything but `/health`, the event streams and `/.well-known/host-meta` included. `/health` is not a RESTCONF resource. It tells the twin's URL, whether the adapter reaches it, and the number of subscriptions. |
| An unauthenticated client gets `401` with `access-denied` (§2.5, SHOULD) | met with client certificates or tokens | The handshake requests a client certificate without demanding one, so the answer is the `401`. |
| TLS client certificates are required (§2.5, SHOULD) | met with client certificates and no tokens | |
| Otherwise a registered HTTP authentication scheme (§2.5, MUST) | met with tokens | Bearer (RFC 6750) and Basic (RFC 7617). |
| Certificates and HTTP authentication combined (§2.5, MAY) | met with client certificates and tokens | Either one is enough. A certificate takes precedence. |
| The username of a client with a certificate is derived by RFC 7589 §7 (§2.5, MUST) | met with client certificates | See below. |
| Otherwise the HTTP authentication scheme provides the username (§2.5, MUST) | met with Basic only, not verified | The username is the one the client sends: the token is checked, and any name goes with it. A bearer token provides none. |
| The username is subject to the NETCONF access control model, NACM (§2.5; RFC 8341) | **not met** | There is no authorization. Every authenticated client may read and write everything, and the username is only logged. |

A `401` must carry a challenge (RFC 9110 §15.5.2). No registered scheme
stands for a TLS client certificate, so when only a certificate would do, the
challenge is `ClientCertificate`, a name that is not registered.

**RFC 7589 §7, the username of a certificate.** `ADAPTER_TLS_CERT_TO_NAME` is
the ordered cert-to-name list (a), with SHA-256 fingerprints, and `*` for an
entry of each configured CA. An entry matches the fingerprint of the
certificate itself, or of a CA in `ADAPTER_TLS_CLIENT_CA_FILE` that is in the
certificate's verified chain (b). All map types are implemented, with their
normalisation: `specified`, `san-rfc822-name`, `san-dns-name`,
`san-ip-address`, `san-any` and `common-name` (c). An entry that gives no
username, or one with characters RFC 6241 §2.2 excludes, is passed over. When
no entry is left, the adapter closes the TLS session before it reads a request
(d), even when tokens are configured as well. The username belongs to the
connection. No request header is taken as evidence of a certificate.

**RFC 7589 §5, path validation.** OpenSSL validates the client's certificate
chain (RFC 5280), and a certificate that fails ends the handshake, as a closed
connection without a TLS alert. Revocation is **not** checked: there is no
setting for a CRL, and no OCSP.

TR-548 v1.1 §5.10.2 recommends RFC 6750 bearer tokens for the WebSocket
streams of `tapi-streaming`, which the adapter does not implement (§ 1). The
event streams of `tapi-notification` take the same credentials as every
other resource, so a bearer token works there too.

## TeraFlowSDN

ETSI TeraFlowSDN merge request !524 makes TFS's `transport_api` driver send
standard v2.1.3 requests, with the driver's credentials, and report an error
status as a failure. The adapter provisions them. They include the default of
TFS's service handler, a `requested-capacity` of 50 GHz without a band (§ 5,
`tests/test_width.py`). The rest of this section is about the driver without
that merge request.

On TFS's `develop` branch, the driver
(`src/device/service/drivers/transport_api/`) builds its requests in three
places, and none of them is v2.1.3. The adapter refuses each with a `400`
that names the member at fault. `tests/test_tfs.py` reproduces each request,
checks each deviation separately, and checks that the standard form is
provisioned.

| TFS sends | v2.1.3 | Error | Standard form |
|---|---|---|---|
| `layer-protocol-name` on the service (lsp.json, `build_tapi_connectivity`) | no such member | `unknown-element` | `service-layer` |
| `layer-protocol-qualifier` on the service | no such member | `unknown-element` | on the end points only |
| `"direction:"` on each end point (`build_tapi_connectivity`) | not a member name | `unknown-element` | `direction` |
| end point `direction` copied from the service, `UNIDIRECTIONAL` (lsp.json) | a port direction | `invalid-value` | `INPUT` and `OUTPUT` |
| `route-objective-function` `"10000"` (lsp.json) or `UNSPECIFIED` (`build_tapi_connectivity`) | an enumeration without either | `invalid-value` | leave it out, or `MIN_WORK_ROUTE_LATENCY` |
| `connectivity-constraint` container in the data entry (`create_connectivity_service`) | the container exists only in the RPC input | `unknown-element` | its members directly in the entry, or the `create-connectivity-service` RPC |
| a fractional `requested-capacity` value, e.g. `"56.25"` GHz | a uint64 | `invalid-value` | `"56250"` MHz |
| numbers where the YANG has uint64 (frequencies, capacity) if `resource_data` holds integers | JSON strings (RFC 7951 §6.1) | `bad-element` | `"191334375"` |
| an unqualified `layer-protocol-qualifier` | an identity of tapi-photonic-media, so qualified | `invalid-value` | `tapi-photonic-media:PHOTONIC_LAYER_QUALIFIER_MC` |

The adapter accepts the rest of TFS's usage as is. That includes
`Content-Type: application/json`, HTTP Basic credentials (and, with ETSI merge
request !524, bearer tokens and client certificates), the DELETE URL of
`delete_connectivity_service`, `include-link` as a list of link UUIDs, and the
discovery in `config_getter`. When TFS reads services back, it looks for
`connectivity-constraint` in the data entry, where v2.1.3 has none, and
falls back to its defaults. The optical-slice and media-channel requests are
posted to a URL taken from the request data, without the driver's
credentials, and TFS counts them as successful whatever the answer.
