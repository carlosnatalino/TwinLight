#!/usr/bin/env bash
# A development PKI for the adapter's HTTPS and client certificates
# (README.md § HTTPS and client certificates), made with openssl: a CA, a
# server certificate and a client certificate. For development and tests
# only: the keys are unencrypted, and nothing is ever revoked.
#
#   integrations/tapi-v2.1.3/scripts/dev-pki.sh [OUTPUT_DIR]
#
# OUTPUT_DIR defaults to integrations/tapi-v2.1.3/pki, which git ignores. The
# script refuses to replace a PKI that is already there. It writes:
#
#   ca.crt, ca.key          the CA of both certificates below
#   server.crt, server.key  the adapter's (ADAPTER_TLS_CERT_FILE, _KEY_FILE)
#   client.crt, client.key  a client's, e.g. TeraFlowSDN's
#
# Environment:
#   SERVER_SAN  the names and addresses clients reach the adapter at, as an
#               openssl subjectAltName (default
#               DNS:localhost,DNS:tapi213-adapter,DNS:host.docker.internal,IP:127.0.0.1,IP:::1)
#   CLIENT_SAN  the client's identity, which becomes its RESTCONF username
#               (default DNS:teraflowsdn; or email:tfs@example.com)
#   DAYS        validity of all three (default 365)
set -euo pipefail

out="${1:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/pki}"
server_san="${SERVER_SAN:-DNS:localhost,DNS:tapi213-adapter,DNS:host.docker.internal,IP:127.0.0.1,IP:::1}"
client_san="${CLIENT_SAN:-DNS:teraflowsdn}"
days="${DAYS:-365}"

command -v openssl >/dev/null || { echo "openssl is not installed" >&2; exit 1; }
for name in ca server client; do
  if [[ -e "$out/$name.key" || -e "$out/$name.crt" ]]; then
    echo "$out already holds a PKI ($name): remove it, or name another directory" >&2
    exit 1
  fi
done

umask 077 # keys are for their owner only
mkdir -p "$out"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT

# openssl, quiet unless it fails.
ssl() { openssl "$@" 2>"$work/log" || { cat "$work/log" >&2; exit 1; }; }

new_key() { ssl genpkey -algorithm EC -pkeyopt ec_paramgen_curve:P-256 -out "$1"; }

cat > "$work/ca.cnf" <<EOF
[req]
distinguished_name = dn
x509_extensions = ext
prompt = no
[dn]
CN = TwinLight T-API v2.1.3 development CA
[ext]
basicConstraints = critical, CA:TRUE
keyUsage = critical, keyCertSign, cRLSign
subjectKeyIdentifier = hash
EOF
new_key "$work/ca.key"
ssl req -x509 -new -config "$work/ca.cnf" -key "$work/ca.key" -sha256 -days "$days" -out "$work/ca.crt"

# issue NAME COMMON_NAME EXTENDED_KEY_USAGE SUBJECT_ALT_NAME
issue() {
  cat > "$work/$1.cnf" <<EOF
[req]
distinguished_name = dn
prompt = no
[dn]
CN = $2
[ext]
basicConstraints = critical, CA:FALSE
keyUsage = critical, digitalSignature
extendedKeyUsage = $3
subjectKeyIdentifier = hash
authorityKeyIdentifier = keyid
subjectAltName = $4
EOF
  new_key "$work/$1.key"
  ssl req -new -config "$work/$1.cnf" -key "$work/$1.key" -sha256 -out "$work/$1.csr"
  ssl x509 -req -in "$work/$1.csr" -CA "$work/ca.crt" -CAkey "$work/ca.key" \
    -set_serial "0x$(openssl rand -hex 16 | sed 's/^./4/')" \
    -extfile "$work/$1.cnf" -extensions ext -sha256 -days "$days" -out "$work/$1.crt"
}
issue server "T-API v2.1.3 adapter" serverAuth "$server_san"
issue client "T-API v2.1.3 client" clientAuth "$client_san"

# Only now, so a failure leaves nothing half made.
for name in ca server client; do
  cp "$work/$name.key" "$work/$name.crt" "$out/"
  chmod 644 "$out/$name.crt"
done
chmod 755 "$out"

sha256() { openssl x509 -in "$1" -noout -fingerprint -sha256 | sed 's/.*=//'; }
echo "Development PKI in $out"
echo "  server certificate: $server_san"
echo "  client certificate: $client_san"
echo "SHA-256 fingerprints, for ADAPTER_TLS_CERT_TO_NAME:"
echo "  CA     $(sha256 "$out/ca.crt")"
echo "  client $(sha256 "$out/client.crt")"
