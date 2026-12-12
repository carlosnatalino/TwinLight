"""HTTPS and TLS client certificates (opt-in; RFC 8040 §2, RFC 7589 §7).

* ``TlsSettings`` reads and checks the settings, and ``server_context`` turns
  them into an ``ssl.SSLContext``. Both raise ``SettingsError`` on anything
  wrong, so a bad certificate stops the start and never leaves the port on
  plain HTTP.
* ``CertToName`` derives the RESTCONF username from a client's certificate:
  RFC 7589 §7, the algorithm RFC 8040 §2.5 requires.
* ``client_certificate_protocol`` is uvicorn's HTTP protocol, with that
  username in the ASGI scope of every request of the connection. uvicorn does
  not expose the peer's certificate to the application.

The handshake verifies a certificate but does not demand one: a request
without credentials then gets RFC 8040 §2.5's ``401`` ``access-denied``
instead of a TLS alert, a token can stand in for a certificate, and
``/health`` stays open. A certificate that does not verify fails the
handshake.
"""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import logging
import os
import re
import ssl
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from uvicorn.protocols.http.httptools_impl import HttpToolsProtocol as _HttpProtocol
else:
    # What uvicorn itself selects: httptools, or h11 without it.
    from uvicorn.protocols.http.auto import AutoHTTPProtocol as _HttpProtocol

log = logging.getLogger("tapi213")

#: The member of the ASGI scope's ``state`` that holds the username of the
#: connection's client certificate. Only the server's protocol class writes
#: it; nothing a client sends reaches it.
CERTIFICATE_USERNAME = "tapi213.certificate-username"

#: In place of a fingerprint: any certificate the configured CAs verify.
ANY_CA = "*"

#: The map types of RFC 7589 §7 (c), by their names in RFC 7407's
#: ``ietf-x509-cert-to-name``, and the subjectAltName types each one reads
#: (as ``ssl.SSLSocket.getpeercert`` labels them).
_SAN_TYPES = {
    "san-rfc822-name": ("email",),
    "san-dns-name": ("DNS",),
    "san-ip-address": ("IP Address",),
    "san-any": ("email", "DNS", "IP Address"),
}
MAP_TYPES = ("specified", *_SAN_TYPES, "common-name")

DEFAULT_CERT_TO_NAME = f"{ANY_CA} san-any"

#: RFC 6241 §2.2: a username is made of the characters of XML's ``Char``.
_USERNAME = re.compile("[\t\n\r -퟿-�\U00010000-\U0010ffff]+")


class SettingsError(ValueError):
    """A setting the adapter cannot start with."""


# -- the settings ------------------------------------------------------------------------------


@dataclass(frozen=True)
class MapEntry:
    """One entry of the cert-to-name list (RFC 7589 §7 (a))."""

    fingerprint: str
    """SHA-256, lowercase hexadecimal, or ``ANY_CA``."""
    map_type: str
    username: str | None = None
    """The auxiliary data of ``specified``."""


def parse_cert_to_name(value: str) -> tuple[MapEntry, ...]:
    """``<fingerprint|*> <map type> [<username>]``, separated by ``;``."""
    entries = []
    for number, text in enumerate((t.strip() for t in value.split(";") if t.strip()), start=1):
        where = f"ADAPTER_TLS_CERT_TO_NAME, entry {number}"
        fingerprint, map_type, username, *_ = (*text.split(None, 2), "", "", "")
        if fingerprint != ANY_CA:
            fingerprint = fingerprint.replace(":", "").lower()
            if not re.fullmatch("[0-9a-f]{64}", fingerprint):
                raise SettingsError(f"{where}: {text.split()[0]!r} is neither a SHA-256 fingerprint nor {ANY_CA!r}")
        if map_type not in MAP_TYPES:
            raise SettingsError(f"{where}: map type {map_type!r} is not one of {', '.join(MAP_TYPES)}")
        if map_type == "specified" and not _USERNAME.fullmatch(username):
            raise SettingsError(f"{where}: map type 'specified' needs a username after it")
        if map_type != "specified" and username:
            raise SettingsError(f"{where}: only map type 'specified' takes a username, not {map_type!r}")
        entries.append(MapEntry(fingerprint, map_type, username or None))
    if not entries:
        raise SettingsError("ADAPTER_TLS_CERT_TO_NAME has no entry")
    return tuple(entries)


@dataclass(frozen=True)
class TlsSettings:
    cert_file: str
    key_file: str
    client_ca_file: str | None = None
    cert_to_name: tuple[MapEntry, ...] = (MapEntry(ANY_CA, "san-any"),)

    @classmethod
    def from_env(cls) -> TlsSettings | None:
        """The TLS settings, or None when there are none: plain HTTP. Part of
        a configuration is an error, never less security than it asks for."""
        cert, key, client_ca, names = (
            os.getenv(name, "").strip()
            for name in (
                "ADAPTER_TLS_CERT_FILE", "ADAPTER_TLS_KEY_FILE",
                "ADAPTER_TLS_CLIENT_CA_FILE", "ADAPTER_TLS_CERT_TO_NAME",
            )
        )
        if bool(cert) != bool(key):
            present, absent = ("CERT", "KEY") if cert else ("KEY", "CERT")
            raise SettingsError(f"ADAPTER_TLS_{present}_FILE is set without ADAPTER_TLS_{absent}_FILE: HTTPS needs both")
        if client_ca and not cert:
            raise SettingsError(
                "ADAPTER_TLS_CLIENT_CA_FILE is set without ADAPTER_TLS_CERT_FILE and ADAPTER_TLS_KEY_FILE: "
                "client certificates need HTTPS",
            )
        if names and not client_ca:
            raise SettingsError("ADAPTER_TLS_CERT_TO_NAME is set without ADAPTER_TLS_CLIENT_CA_FILE")
        if not cert:
            return None
        return cls(cert, key, client_ca or None, parse_cert_to_name(names or DEFAULT_CERT_TO_NAME))


def _check_readable(name: str, path: str) -> None:
    """``ssl`` names neither the file nor the setting when it cannot read one."""
    try:
        with open(path, "rb") as file:
            file.read(1)
    except OSError as exc:
        whom = f" (the adapter runs as uid {os.getuid()})" if isinstance(exc, PermissionError) else ""
        raise SettingsError(f"{name}: cannot read {path!r}: {exc.strerror}{whom}") from exc


def server_context(tls: TlsSettings) -> ssl.SSLContext:
    """The server's TLS: version 1.2 or later, with the TLS 1.2 suites RFC
    9325 §4.2 recommends (Python's default depends on how it was built), and
    clients' certificates verified against the configured CAs alone."""
    _check_readable("ADAPTER_TLS_CERT_FILE", tls.cert_file)
    _check_readable("ADAPTER_TLS_KEY_FILE", tls.key_file)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.set_ciphers("ECDHE+AESGCM:ECDHE+CHACHA20")
    # A connection has one client for as long as it lives.
    context.options |= ssl.OP_NO_RENEGOTIATION

    def encrypted() -> str:  # instead of a prompt on the terminal
        raise SettingsError(f"ADAPTER_TLS_KEY_FILE: {tls.key_file!r} is encrypted; the adapter needs a key without a passphrase")

    try:
        context.load_cert_chain(tls.cert_file, tls.key_file, password=encrypted)
    except ssl.SSLError as exc:
        if exc.reason == "KEY_VALUES_MISMATCH":
            problem = f"the key {tls.key_file!r} is not the key of the certificate {tls.cert_file!r}"
        else:
            problem = f"{tls.cert_file!r} and {tls.key_file!r} are not a PEM certificate and its PEM key ({exc.reason or exc})"
        raise SettingsError(f"ADAPTER_TLS_CERT_FILE, ADAPTER_TLS_KEY_FILE: {problem}") from exc

    if tls.client_ca_file is not None:
        _check_readable("ADAPTER_TLS_CLIENT_CA_FILE", tls.client_ca_file)
        try:
            context.load_verify_locations(cafile=tls.client_ca_file)
        except ssl.SSLError as exc:
            raise SettingsError(
                f"ADAPTER_TLS_CLIENT_CA_FILE: {tls.client_ca_file!r} holds no PEM certificate ({exc.reason or exc})",
            ) from exc
        if not context.get_ca_certs():
            raise SettingsError(f"ADAPTER_TLS_CLIENT_CA_FILE: {tls.client_ca_file!r} holds no CA certificate")
        context.verify_mode = ssl.CERT_OPTIONAL
        # An intermediate CA may be the one trusted, without its root.
        context.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
        # A resumed session is not verified again and has no certificate
        # chain, so no tickets. (Python has no switch for TLS 1.2's
        # resumption by session ID: see CertToName.username.)
        context.num_tickets = 0
        context.options |= ssl.OP_NO_TICKET
    return context


# -- RFC 7589 §7 -------------------------------------------------------------------------------


def fingerprint(der: bytes) -> str:
    return hashlib.sha256(der).hexdigest()


def _normalized(kind: str, value: str) -> str | None:
    """A subjectAltName as a username: RFC 7589 §7 (c), B to D."""
    if kind == "email":
        local, at, host = value.rpartition("@")
        return f"{local}@{host.lower()}" if at and local and host else None
    if kind == "DNS":
        return value.lower()
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return None
    return str(address) if address.version == 4 else address.packed.hex()


def map_username(entry: MapEntry, certificate: Mapping[str, Any]) -> str | None:
    """The username one entry gives a certificate (as ``getpeercert`` returns
    it), or None: there is none, or RFC 6241 §2.2 does not allow it."""
    name: str | None = None
    if entry.map_type == "specified":
        name = entry.username
    elif entry.map_type == "common-name":
        # The most specific one, should the subject have several.
        names = [v for rdn in certificate.get("subject", ()) for k, v in rdn if k == "commonName"]
        name = names[-1] if names else None
    else:
        types = _SAN_TYPES[entry.map_type]
        first = next(((k, v) for k, v in certificate.get("subjectAltName", ()) if k in types), None)
        name = _normalized(*first) if first else None
    return name if name and _USERNAME.fullmatch(name) else None


class CertToName:
    """The ordered cert-to-name list, over the CAs the server trusts."""

    def __init__(self, entries: Iterable[MapEntry], trusted: Iterable[bytes]) -> None:
        self.entries = tuple(entries)
        self.trusted = frozenset(fingerprint(der) for der in trusted)
        self._known: dict[str, str | None] = {}

    def derive(self, leaf: str, issuers: Iterable[str], certificate: Mapping[str, Any]) -> str | None:
        """The username of a verified certificate. ``leaf`` is its
        fingerprint, ``issuers`` those of the rest of its chain. An entry
        matches the certificate itself, or a CA of its chain that the server
        trusts (b); one that gives no username is passed over (d)."""
        matching = {ANY_CA, leaf, *(self.trusted.intersection(issuers))}
        return next(
            (name for e in self.entries if e.fingerprint in matching and (name := map_username(e, certificate))),
            None,
        )

    def username(self, connection: ssl.SSLObject) -> str | None:
        """The username of the client at the other end of ``connection``,
        which presented a certificate; None when the list gives it none."""
        der = connection.getpeercert(binary_form=True)
        assert der is not None
        leaf = fingerprint(der)
        if connection.session_reused:
            # TLS 1.2, by session ID. The session began with a full handshake
            # in this process, and the chain is known from then only.
            return self._known.get(leaf)
        try:
            certificate = connection.getpeercert() or {}
        except ValueError:  # a name that is not text
            certificate = {}
        name = self.derive(leaf, _issuers(connection), certificate)
        self._known[leaf] = name
        return name


def _issuers(connection: ssl.SSLObject) -> list[str]:
    """The fingerprints of the verified chain above the peer's certificate.
    ``ssl`` publishes the chain from Python 3.13 on; 3.12 has the same method
    on the object beneath."""
    if hasattr(connection, "get_verified_chain"):
        chain: list[bytes] = connection.get_verified_chain()
    else:
        import _ssl

        beneath: Any = connection._sslobj  # type: ignore[attr-defined]
        chain = [c.public_bytes(_ssl.ENCODING_DER) for c in beneath.get_verified_chain() or ()]
    return [fingerprint(der) for der in chain[1:]]


# -- the server --------------------------------------------------------------------------------


def client_certificate_protocol(names: CertToName) -> type[asyncio.Protocol]:
    """uvicorn's HTTP protocol class, for a server that verifies client
    certificates.

    There is one instance per connection. uvicorn copies its ``app_state``
    into the scope of each request of that connection, and hands it to the
    WebSocket protocol on an upgrade, so a username set there belongs to the
    connection and to nothing else.
    """

    class ClientCertificateProtocol(_HttpProtocol):
        refused = False

        def connection_made(  # type: ignore[override]  # as uvicorn's own
            self, transport: asyncio.Transport,
        ) -> None:
            super().connection_made(transport)
            connection = transport.get_extra_info("ssl_object")
            if connection is None or connection.getpeercert(binary_form=True) is None:
                return
            name = names.username(connection)
            if name is None:
                # RFC 7589 §7 (d): "the TLS session MUST be terminated".
                self.refused = True
                log.warning(
                    "connection from %s closed: no entry of ADAPTER_TLS_CERT_TO_NAME gives its client certificate "
                    "a username (SHA-256 fingerprint %s)",
                    self.client[0] if self.client else "?",
                    fingerprint(connection.getpeercert(binary_form=True)),
                )
                transport.close()
                return
            self.app_state = {**self.app_state, CERTIFICATE_USERNAME: name}

        def data_received(self, data: bytes) -> None:
            if not self.refused:
                super().data_received(data)

    return ClientCertificateProtocol
