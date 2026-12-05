# Integrations

Third-party systems driven against the TwinLight digital twin. Each
subdirectory is self-contained: its own compose overlay, scripts and runbook.

| Integration | What it does |
|---|---|
| [onos/](onos/) | ONOS as a hierarchical orchestrator over the twin, via ODTN / T-API. ONOS discovers the twin as an open line system, provisions lightpaths across it, and receives the twin's RMSA/QoT verdict — including refusals. |
| [tapi-v2.1.3/](tapi-v2.1.3/) | A standalone RESTCONF server for ONF T-API v2.1.3 in front of the twin's v2.6.0, for ETSI TeraFlowSDN and other v2.1.3 clients. It implements the v2.1.3 YANG strictly and lists, in its [COMPLIANCE.md](tapi-v2.1.3/COMPLIANCE.md), what it refuses and how TeraFlowSDN's requests depart from v2.1.3. |

Nothing here is imported by `src/twinlight`, and nothing here may be. An
integration adapts to the twin's published interfaces; when it needs the twin to
behave differently, that is either a genuine standards gap to fix in the twin or
a quirk of the third-party system to absorb in the integration. `onos/` keeps
that distinction explicit in its
[COMPATIBILITY.md](onos/COMPATIBILITY.md).

All commands in these runbooks are written to be run **from the repository
root**, not from inside the integration directory — compose overlays resolve
their build contexts against the root. `tapi-v2.1.3/` has a standalone compose
file instead of an overlay, whose paths resolve against its own directory.
