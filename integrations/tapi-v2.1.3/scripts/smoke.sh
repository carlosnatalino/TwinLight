#!/usr/bin/env bash
# Smoke test of a running T-API v2.1.3 adapter, end to end through the twin
# behind it: discovery, the context, a connectivity service created with the
# create-connectivity-service RPC, read back as data, and deleted.
#
#   integrations/tapi-v2.1.3/scripts/smoke.sh [ADAPTER_URL]
#
# ADAPTER_URL defaults to http://localhost:8213. Needs curl and python3.
# Credentials, for an adapter that requires them:
#   ADAPTER_TOKEN                 one of its ADAPTER_API_TOKENS
#   ADAPTER_CA_FILE               the CA of its HTTPS certificate, unless the
#                                 system trusts it already
#   ADAPTER_CLIENT_CERT_FILE, ADAPTER_CLIENT_KEY_FILE
#                                 a client certificate and its key
# /health is asked for without a token or a client certificate.
# Leaves the twin as it found it, unless a step fails half way.
set -euo pipefail

url="${1:-${ADAPTER_URL:-http://localhost:8213}}"
url="${url%/}"
json="application/yang-data+json"
auth=()
if [[ -n "${ADAPTER_TOKEN:-}" ]]; then
  auth=(-H "Authorization: Bearer ${ADAPTER_TOKEN}")
fi

tls=()
if [[ -n "${ADAPTER_CA_FILE:-}" ]]; then
  tls=(--cacert "$ADAPTER_CA_FILE")
fi
if [[ -n "${ADAPTER_CLIENT_CERT_FILE:-}" ]]; then
  auth+=(--cert "$ADAPTER_CLIENT_CERT_FILE" --key "${ADAPTER_CLIENT_KEY_FILE:?is not set}")
fi

fail() { echo "FAIL: $*" >&2; exit 1; }
step() { echo "--- $*"; }

# curl wrapper: prints the body, fails on an unexpected status.
call() {
  local expect="$1"; shift
  local out status
  out="$(mktemp)"
  status="$(curl -sS -o "$out" -w '%{http_code}' ${tls[@]+"${tls[@]}"} ${auth[@]+"${auth[@]}"} \
    -H "Accept: $json" "$@")" || { rm -f "$out"; fail "curl $*"; }
  if [[ "$status" != "$expect" ]]; then
    echo "HTTP $status (expected $expect) for: $*" >&2
    cat "$out" >&2; echo >&2
    rm -f "$out"
    exit 1
  fi
  cat "$out"
  rm -f "$out"
}

py() { python3 -c "$1"; }

step "health"
for _ in $(seq 1 60); do
  if health="$(curl -fsS ${tls[@]+"${tls[@]}"} "$url/health" 2>&1)"; then break; fi
  problem="$health" health=""
  # A certificate that curl does not trust will not become trusted.
  [[ "$problem" == *"(60)"* ]] && break
  sleep 1
done
[[ -n "${health:-}" ]] || fail "no adapter at $url: $problem"
echo "$health"
echo "$health" | py 'import json,sys; h=json.load(sys.stdin); sys.exit(0 if h["twin-reachable"] else 1)' \
  || fail "the adapter does not reach its twin"

step "discovery (RFC 8040 §3.1)"
call 200 "$url/.well-known/host-meta" | grep -q 'rel="restconf" href="/restconf"' \
  || fail "host-meta does not name /restconf"
call 200 "$url/restconf" | py 'import json,sys; b=json.load(sys.stdin); assert b["ietf-restconf:restconf"]["yang-library-version"] == "2019-01-04"'
call 200 "$url/restconf/operations" \
  | py 'import json,sys; ops=json.load(sys.stdin)["ietf-restconf:operations"]; assert len(ops) == 25, len(ops); print(len(ops), "operations")'

step "context"
context="$(call 200 "$url/restconf/data/tapi-common:context")"
read -r sip_a sip_z < <(echo "$context" | py '
import json, sys
ctx = json.load(sys.stdin)["tapi-common:context"]
sips = [s["uuid"] for s in ctx["service-interface-point"]]
assert len(sips) >= 2, sips
print(len(sips), "SIPs;", len(ctx["tapi-topology:topology-context"]["topology"][0]["node"]), "nodes", file=sys.stderr)
print(sips[0], sips[1])
')

step "create-connectivity-service ($sip_a -> $sip_z)"
input="$(SIP_A="$sip_a" SIP_Z="$sip_z" py '
import json, os
print(json.dumps({"tapi-connectivity:input": {
    "end-point": [
        {"local-id": "a", "direction": "INPUT",
         "service-interface-point": {"service-interface-point-uuid": os.environ["SIP_A"]}},
        {"local-id": "z", "direction": "OUTPUT",
         "service-interface-point": {"service-interface-point-uuid": os.environ["SIP_Z"]}},
    ],
    "connectivity-constraint": {"requested-capacity": {"total-size": {"value": "100", "unit": "GBPS"}}},
}}))')"
created="$(call 200 -X POST -H "Content-Type: $json" --data "$input" \
  "$url/restconf/operations/tapi-connectivity:create-connectivity-service")"
uuid="$(echo "$created" | py 'import json,sys; print(json.load(sys.stdin)["tapi-connectivity:output"]["service"]["uuid"])')"
echo "service $uuid"

step "read it back"
service="$url/restconf/data/tapi-common:context/tapi-connectivity:connectivity-context/connectivity-service=$uuid"
call 200 "$service" | py '
import json, sys
(svc,) = json.load(sys.stdin)["tapi-connectivity:connectivity-service"]
assert svc["requested-capacity"]["total-size"] == {"value": "100", "unit": "GBPS"}, svc
print("operational-state", svc.get("operational-state"), "| connections", len(svc.get("connection", [])))
'

step "delete it"
call 204 -X DELETE "$service" >/dev/null
call 404 "$service" >/dev/null

echo "OK: the adapter at $url serves T-API v2.1.3 in front of its twin"
