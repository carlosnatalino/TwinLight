# Roadmap and known issues

Known issues in the current release and the changes planned to address them,
followed by features that are not implemented yet. Each issue says what you
will observe, how it affects you, and what to do about it in the meantime.

Two related documents cover what this one does not:

- [PHYSICS.md § Known limitations](PHYSICS.md#known-limitations) — modelling
  approximations that are accepted by design and not planned to change.
- [TAPI_COMPLIANCE.md](TAPI_COMPLIANCE.md) — the full assessment of where the
  twin does and does not conform to T-API v2.6.0.

Bug reports and feature requests are welcome as
[GitHub issues](https://github.com/carlosnatalino/TwinLight/issues).

---

## Known issues

### `gnpy.no_insert_edfas` has no effect

**Current behaviour:** the option is accepted in the YAML file and by
`--no-insert-edfas`, but nothing reads it. GNPy's `designed_network()` inserts
amplifiers regardless — 1068 of them on the CORONET CONUS scenario, which sets
the option to `true`.

**Planned:** either honour the option or remove it. Honouring it requires
deciding how a topology of bare, unamplified fiber spans should be propagated,
which is a modelling question rather than a configuration one.

**What to do now:** nothing — the option is safe to leave in place. Results are
those of a GNPy-designed, fully amplified network whatever its value.

---

## Not yet implemented

| Area | Status |
|------|--------|
| Soft-decision post-FEC BER | Post-FEC BER comes from a threshold model and a hard-decision block-code model; GMI and NGMI are reported but not mapped to a post-FEC BER, which needs per-code NGMI data |
| Multi-band (C+L and beyond) | C-band only; the spectrum grid is parameterised but the physics is not |
| Actual line load and modulation format under GNPy; EGN correction beyond the cross-channel term | The GNPy backend evaluates every channel on the fully loaded SI comb with GNPy's Gaussian-signal model (`gn_model_analytic`). The EGN backend follows the lightpaths actually lit and, by default, corrects their cross-channel NLI for their modulation format (closed form of Semrau *et al.* 2019); with `physics.nli_model: gn` it computes the plain GN model and agrees with GNPy within 0.05–0.25 dB at full load. Neither backend corrects the self-channel or multi-channel terms, which the full EGN model (Carena *et al.* 2014) does |
| Event-driven simulation clock | The transient layer is evaluated at wall-clock time |
| Soft failures in the web UI | Driven by the `twinlight-soft-failure` client only |
| RESTCONF features still missing | Plain-patch `PATCH` on the T-API containers, the context, the datastore and a path-comp-service (a connectivity-service takes it); with a recommendation in [TAPI_COMPLIANCE.md § 2.7](TAPI_COMPLIANCE.md#27-rfc-8040-and-rfc-7951-conformance-matrix). The optional query parameters, XML and YANG Patch are not offered |
| T-API notification, fault and virtual-network modules; OAM beyond read-only jobs | Not implemented; see [TAPI_COMPLIANCE.md](TAPI_COMPLIANCE.md) |
| TR-548 entity and alarm streams | Only the performance-measurement stream is offered; entity streams need a compacted log, and the twin has no alarms yet |
| Persistent, shared measurement log | The log is in-process and starts empty on restart (so the stream re-enters `ALIGNING`); it sits behind the `RecordLog` interface so a Valkey Streams backend can be added without touching the gNMI code |
| gNMI `Get` and `Set` | Return `UNIMPLEMENTED`; `Subscribe` serves the TR-548 measurement stream. The transparent controller's tree (`/transparent`) is the natural model for them to serve |
| Transparent controller: YANG module, locking, confirmed commit | The tree is described by a JSON schema (`/transparent/schema`), not YANG; the candidate is shared without a lock (use `If-Match`); there is no confirmed-commit rollback timer, since the twin keeps no clock for parameter changes |
| Transparent controller in the web UI | Driven through REST, `twinlight-transparent` or `TransparentClient` only |
| TLS and authorization | No TLS anywhere. Authentication is opt-in (`TWINLIGHT_API_TOKENS`) and all-or-nothing: any accepted token may use every REST path and gNMI; there are no per-token scopes. See [SECURITY.md](../SECURITY.md) |
