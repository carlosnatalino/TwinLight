"""HTTPS and client certificates (RFC 8040 §2, RFC 7589 §7), over real TLS
connections: the adapter as ``python -m tapi213`` runs it, on a loopback
port, with certificates that openssl makes for each run."""

from __future__ import annotations

import base64
import contextlib
import importlib.util
import json
import logging
import os
import shutil
import socket
import ssl
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn
from support213 import (
    CC,
    CONTEXT,
    HEADERS,
    OPS,
    REPO,
    Bridge,
    error,
    rpc_input,
    services_body,
    unidirectional,
)
from tapi213 import tls as tls_module
from tapi213.__main__ import https_options
from tapi213.app import Settings, create_app
from tapi213.tls import (
    ANY_CA,
    CertToName,
    MapEntry,
    SettingsError,
    TlsSettings,
    map_username,
    parse_cert_to_name,
    server_context,
)
from tapi213.twin import TwinClient

ADAPTER = Path(__file__).resolve().parents[1]
DEV_PKI = ADAPTER.parent / "scripts" / "dev-pki.sh"
TOKEN = "s3cret-adapter-token"
#: Served without the twin, so most tests here need none.
API = "/restconf/operations"
TLS_VARIABLES = (
    "ADAPTER_TLS_CERT_FILE", "ADAPTER_TLS_KEY_FILE", "ADAPTER_TLS_CLIENT_CA_FILE", "ADAPTER_TLS_CERT_TO_NAME",
)


# -- certificates ------------------------------------------------------------------------------


def openssl(*args: str | Path) -> str:
    return subprocess.run(["openssl", *map(str, args)], check=True, capture_output=True, text=True).stdout


@dataclass(frozen=True)
class Cert:
    crt: Path
    key: Path

    @property
    def fingerprint(self) -> str:
        """As openssl prints it: uppercase, with colons."""
        return openssl("x509", "-in", self.crt, "-noout", "-fingerprint", "-sha256").strip().partition("=")[2]


class Pki:
    """``scripts/dev-pki.sh``'s output, and more certificates beside it."""

    def __init__(self, directory: Path) -> None:
        self.dir = directory
        subprocess.run([DEV_PKI, directory], check=True, capture_output=True)
        self.ca, self.server, self.client = (
            Cert(directory / f"{name}.crt", directory / f"{name}.key") for name in ("ca", "server", "client")
        )

    def issue(
        self, name: str, issuer: Cert | None, *, subject: str = "/CN=a client", san: str = "", ca: bool = False,
        usage: str = "clientAuth", extra: str = "",
    ) -> Cert:
        cert = Cert(self.dir / f"{name}.crt", self.dir / f"{name}.key")
        extensions = [f"basicConstraints=critical,CA:{str(ca).upper()}", "subjectKeyIdentifier=hash", extra]
        if not ca:
            extensions.append(f"extendedKeyUsage={usage}")
        if san:
            extensions.append(f"subjectAltName={san}")
        config = self.dir / f"{name}.cnf"
        config.write_text("\n".join(extensions))
        openssl("genpkey", "-algorithm", "EC", "-pkeyopt", "ec_paramgen_curve:P-256", "-out", cert.key)
        request = self.dir / f"{name}.csr"
        openssl("req", "-new", "-utf8", "-key", cert.key, "-subj", subject, "-out", request)
        signer = ["-signkey", cert.key] if issuer is None else ["-CA", issuer.crt, "-CAkey", issuer.key]
        openssl("x509", "-req", "-in", request, *signer, "-set_serial", str(time.time_ns()),
                "-days", "2", "-extfile", config, "-out", cert.crt)
        return cert


@pytest.fixture(scope="module")
def pki(tmp_path_factory: pytest.TempPathFactory) -> Pki:
    if shutil.which("openssl") is None:
        pytest.skip("openssl is not installed")
    return Pki(tmp_path_factory.mktemp("pki") / "pki")


@pytest.fixture(scope="module")
def stranger(pki: Pki) -> Cert:
    """A client certificate of a CA the adapter does not trust."""
    other = pki.issue("other-ca", None, subject="/CN=another CA", ca=True)
    return pki.issue("stranger", other, san="DNS:teraflowsdn")


def names(*entries: tuple[str, str] | tuple[str, str, str]) -> tuple[MapEntry, ...]:
    return tuple(MapEntry(*e) for e in entries)


@pytest.fixture(scope="module")
def server_only(pki: Pki) -> TlsSettings:
    return TlsSettings(str(pki.server.crt), str(pki.server.key))


@pytest.fixture(scope="module")
def mutual(pki: Pki) -> TlsSettings:
    return TlsSettings(str(pki.server.crt), str(pki.server.key), str(pki.ca.crt))


# -- servers and clients -----------------------------------------------------------------------


@contextlib.contextmanager
def serving(tls: TlsSettings | None, *, twin: Any = None, http: Any = None, **settings: Any) -> Iterator[str]:
    """The adapter on a loopback port, as ``python -m tapi213`` serves it."""
    values = Settings(**{"twin_base_url": "http://127.0.0.1:9", "poll_seconds": 0.05, "tls": tls, **settings})
    options = https_options(values, tls) if tls else {"app": create_app(values)}
    if twin is not None:
        options["app"] = create_app(
            values, twin=TwinClient("http://testserver", transport=Bridge(twin), cache_seconds=0))
    if http is not None:
        options["http"] = http
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(log_level="warning", **options))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        deadline = time.monotonic() + 10
        while not server.started:
            assert time.monotonic() < deadline and thread.is_alive(), "uvicorn did not start"
            time.sleep(0.02)
        try:
            yield f"{'https' if tls else 'http'}://127.0.0.1:{port}"
        finally:
            server.should_exit = True
            thread.join(timeout=10)


def client_context(pki: Pki, cert: Cert | None = None) -> ssl.SSLContext:
    context = ssl.create_default_context(cafile=str(pki.ca.crt))
    if cert is not None:
        context.load_cert_chain(cert.crt, cert.key)
    return context


def client(pki: Pki, url: str, cert: Cert | None = None, **kwargs: Any) -> httpx.Client:
    return httpx.Client(base_url=url, verify=client_context(pki, cert), timeout=10, **kwargs)


def connect(url: str, context: ssl.SSLContext, **kwargs: Any) -> ssl.SSLSocket:
    raw = socket.create_connection(("127.0.0.1", httpx.URL(url).port or 0), timeout=10)
    return context.wrap_socket(raw, server_hostname="127.0.0.1", **kwargs)


def exchange(connection: ssl.SSLSocket, head: str = f"GET {API} HTTP/1.1") -> str:
    """The status line of one request, on a connection it leaves open."""
    connection.sendall(f"{head}\r\nHost: x\r\n\r\n".encode())
    answer = b""
    while b"\r\n" not in answer:
        received = connection.recv(65536)
        if not received:
            raise ConnectionError("the server closed the connection")
        answer += received
    return answer.split(b"\r\n", 1)[0].decode()


@pytest.fixture
def lines(caplog: pytest.LogCaptureFixture) -> Callable[[], list[str]]:
    """The adapter's log lines (its logger does not propagate)."""
    logging.getLogger("tapi213").addHandler(caplog.handler)
    caplog.set_level(logging.INFO, "tapi213")
    return lambda: [r.getMessage() for r in caplog.records if r.name == "tapi213"]


@pytest.fixture(autouse=True)
def _no_ambient_tls(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for name in TLS_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    handlers = list(logging.getLogger("tapi213").handlers)
    yield
    logging.getLogger("tapi213").handlers = handlers


# -- HTTPS ---------------------------------------------------------------------------------------


class TestHttps:
    def test_a_server_certificate_alone_authenticates_nobody(self, pki: Pki, server_only: TlsSettings) -> None:
        with serving(server_only) as url, client(pki, url) as http:
            assert http.get(API).status_code == 200
            assert http.get("/health").status_code == 200

    def test_the_client_can_verify_the_server(self, server_only: TlsSettings) -> None:
        """RFC 8040 §2.3, §2.4: a client that does not trust the CA stops."""
        with serving(server_only) as url, pytest.raises(httpx.ConnectError, match="CERTIFICATE_VERIFY_FAILED"):
            httpx.get(url + API)

    def test_the_port_does_not_speak_http(self, server_only: TlsSettings) -> None:
        with serving(server_only) as url, pytest.raises(httpx.TransportError):
            httpx.get(url.replace("https", "http") + "/health")

    def test_tls_1_2_or_later(self, pki: Pki, server_only: TlsSettings) -> None:
        offered = server_context(server_only)
        assert offered.minimum_version == ssl.TLSVersion.TLSv1_2
        assert all(c["name"].startswith(("TLS_", "ECDHE-")) and c["aead"] for c in offered.get_ciphers())
        with serving(server_only) as url:
            for version in (ssl.TLSVersion.TLSv1_2, ssl.TLSVersion.TLSv1_3):
                context = client_context(pki)
                context.minimum_version = context.maximum_version = version
                with connect(url, context) as connection:
                    assert exchange(connection).endswith("200 OK")

    def test_tokens_over_https(self, pki: Pki, server_only: TlsSettings) -> None:
        with serving(server_only, api_tokens=(TOKEN,)) as url, client(pki, url) as http:
            denied = http.get(API)
            assert denied.status_code == 401
            assert error(denied)["error-tag"] == "access-denied"
            assert denied.headers["www-authenticate"].startswith("Bearer ")
            assert http.get(API, headers={"Authorization": f"Bearer {TOKEN}"}).status_code == 200
            assert http.get(API, auth=("tfs", TOKEN)).status_code == 200
            assert http.get("/health").status_code == 200


# -- client certificates ---------------------------------------------------------------------------


class TestClientCertificates:
    def test_a_certificate_authenticates(self, pki: Pki, mutual: TlsSettings) -> None:
        with serving(mutual) as url, client(pki, url, pki.client) as http:
            for _ in range(3):  # on one kept-alive connection
                assert http.get(API).status_code == 200

    def test_no_certificate_is_401(self, pki: Pki, mutual: TlsSettings) -> None:
        with serving(mutual) as url, client(pki, url) as http:
            for response in (http.get(API), http.get(CONTEXT), http.get("/.well-known/host-meta"),
                             http.get("/streams/tapi-notification-x"), http.delete(CC), http.get("/nope")):
                assert response.status_code == 401
                assert error(response)["error-tag"] == "access-denied"
                assert "certificate" in error(response)["error-message"]
                assert "www-authenticate" in response.headers
            # No token is configured, so none can be right.
            for value in ("Bearer x", "Bearer", "Basic " + base64.b64encode(b"a:").decode()):
                assert http.get(API, headers={"Authorization": value}).status_code == 401

    def test_health_needs_no_certificate(self, pki: Pki, mutual: TlsSettings) -> None:
        with serving(mutual) as url, client(pki, url) as http:
            assert http.get("/health").status_code == 200
            assert http.get("/health/x").status_code == 401
            # The path is the request's, whatever its Host field holds.
            assert http.get(API, headers={"Host": "x/health?"}).status_code == 401

    @pytest.mark.parametrize("version", [ssl.TLSVersion.TLSv1_2, ssl.TLSVersion.TLSv1_3])
    def test_a_certificate_of_another_ca_fails_the_handshake(
        self, pki: Pki, mutual: TlsSettings, stranger: Cert, version: ssl.TLSVersion,
    ) -> None:
        with serving(mutual, api_tokens=(TOKEN,)) as url:
            context = client_context(pki, stranger)
            context.maximum_version = version
            # The server drops the connection. Under TLS 1.3 the client's side
            # of the handshake is over by then, and its first read fails.
            with pytest.raises(OSError), connect(url, context) as connection:
                exchange(connection, f"GET {API} HTTP/1.1\r\nAuthorization: Bearer {TOKEN}")
            with client(pki, url, pki.client) as http:
                assert http.get(API).status_code == 200

    def test_a_server_certificate_is_not_a_clients(self, pki: Pki, mutual: TlsSettings) -> None:
        """Its extended key usage is ``serverAuth`` only."""
        with (serving(mutual) as url, pytest.raises(OSError),
              connect(url, client_context(pki, pki.server)) as connection):
            exchange(connection)

    def test_a_claim_in_a_header_is_nothing(self, pki: Pki, mutual: TlsSettings) -> None:
        claims = {
            "X-Client-Cert": base64.b64encode(pki.client.crt.read_bytes()).decode(),
            "X-SSL-Client-Verify": "SUCCESS", "X-SSL-Client-S-DN": "CN=T-API v2.1.3 client",
            "Client-Cert": ":" + base64.b64encode(pki.client.crt.read_bytes()).decode() + ":",
            "X-Forwarded-Client-Cert": "By=x;Subject=y", "X-Forwarded-User": "teraflowsdn",
            tls_module.CERTIFICATE_USERNAME: "teraflowsdn", "X-Forwarded-Proto": "https",
        }
        with serving(mutual) as url, client(pki, url) as http:
            assert http.get(API, headers=claims).status_code == 401

    def test_either_a_certificate_or_a_token(
        self, pki: Pki, mutual: TlsSettings, lines: Callable[[], list[str]],
    ) -> None:
        bearer = {"Authorization": f"Bearer {TOKEN}"}
        with serving(mutual, api_tokens=(TOKEN,)) as url:
            with client(pki, url) as http:
                assert http.get(API).status_code == 401
                assert http.get(API).headers["www-authenticate"].startswith("Bearer ")
                assert http.get(API, headers={"Authorization": "Bearer wrong"}).status_code == 401
                assert http.post(f"{API}/nope", headers=bearer).status_code == 404
                assert http.post(f"{API}/nope", auth=("tfs\n", TOKEN)).status_code == 404
            with client(pki, url, pki.client) as http:
                assert http.get(API).status_code == 200
                # RFC 8040 §2.5: with a certificate, the username is its own.
                assert http.post(f"{API}/nope", auth=("admin", TOKEN)).status_code == 404
                assert http.get(API, headers={"Authorization": "Bearer wrong"}).status_code == 200
        assert [line for line in lines() if line.startswith("POST")] == [
            f"POST {API}/nope by a client with a bearer token: 404",
            f"POST {API}/nope by 'tfs\\n' (HTTP Basic token): 404",
            f"POST {API}/nope by 'teraflowsdn' (client certificate): 404",
        ]
        assert TOKEN not in "".join(lines())

    def test_an_identity_belongs_to_its_connection(
        self, pki: Pki, mutual: TlsSettings, lines: Callable[[], list[str]],
    ) -> None:
        """Three connections open at once, their requests interleaved."""
        other = pki.issue("second", pki.ca, san="DNS:second.example")
        with (serving(mutual) as url, connect(url, client_context(pki, pki.client)) as first,
              connect(url, client_context(pki)) as anonymous, connect(url, client_context(pki, other)) as second):
            post = f"POST {API}/nope HTTP/1.1"
            for _ in range(3):
                assert " 404 " in exchange(first, post)
                assert " 401 " in exchange(anonymous, post)
                assert " 404 " in exchange(second, post)
        users = [line.split("'")[1] for line in lines() if line.startswith("POST")]
        assert users == ["teraflowsdn", "second.example"] * 3

    def test_under_uvicorns_other_http_implementation(self, pki: Pki, mutual: TlsSettings) -> None:
        """uvicorn runs on h11 where httptools is not installed."""
        from uvicorn.protocols.http import auto
        from uvicorn.protocols.http.h11_impl import H11Protocol

        spec = importlib.util.spec_from_file_location("tls_on_h11", tls_module.__file__)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(auto, "AutoHTTPProtocol", H11Protocol)
            patch.setitem(sys.modules, "tls_on_h11", module)
            spec.loader.exec_module(module)
        protocol = module.client_certificate_protocol(CertToName(mutual.cert_to_name, ()))
        assert issubclass(protocol, H11Protocol)
        with serving(mutual, http=protocol) as url:
            with client(pki, url, pki.client) as http:
                assert [http.get(API).status_code for _ in range(2)] == [200, 200]
            with client(pki, url) as http:
                assert http.get(API).status_code == 401

    def test_a_websocket_upgrade_is_no_way_in(self, pki: Pki, mutual: TlsSettings) -> None:
        """The adapter serves no WebSocket: an upgrade is refused."""
        upgrade = (
            "GET /streams/tapi-notification-x HTTP/1.1\r\nConnection: Upgrade\r\nUpgrade: websocket\r\n"
            "Sec-WebSocket-Version: 13\r\nSec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ=="
        )
        for cert in (None, pki.client):
            with serving(mutual) as url, connect(url, client_context(pki, cert)) as connection:
                assert " 403 " in exchange(connection, upgrade)


def test_the_stream_of_a_certificate_client(
    twin: Any, pki: Pki, mutual: TlsSettings, lines: Callable[[], list[str]],
) -> None:
    """A subscription, its event stream and a service, end to end over TLS."""
    with serving(mutual, twin=twin) as url, client(pki, url, pki.client) as http:
        context = http.get(CONTEXT).json()["tapi-common:context"]
        sips = {n["value"].removeprefix("trx "): sip["uuid"]
                for sip in context["service-interface-point"] for n in sip.get("name", [])}
        created = http.post(
            f"{OPS}/tapi-notification:create-notification-subscription-service", headers=HEADERS,
            content=rpc_input("tapi-notification", {"subscription-filter": {
                "requested-object-types": ["CONNECTIVITY_SERVICE"]}}),
        )
        assert created.status_code == 200, created.text
        state = http.get("/restconf/data/ietf-restconf-monitoring:restconf-state").json()
        (stream,) = state["ietf-restconf-monitoring:restconf-state"]["streams"]["stream"]
        location = stream["access"][0]["location"]
        assert location.startswith(f"{url}/streams/")

        with client(pki, url) as anonymous:
            refused = anonymous.get(location, headers={"Accept": "text/event-stream"})
            assert refused.status_code == 401
            assert error(refused)["error-tag"] == "access-denied"

        time.sleep(0.3)  # the poller's baseline, before the change
        with http.stream("GET", location, headers={"Accept": "text/event-stream"}) as response:
            assert response.status_code == 200
            posted = http.post(CC, content=services_body(unidirectional("svc-1", sips["A"], sips["C"])),
                               headers=HEADERS)
            assert posted.status_code == 201, posted.text
            assert posted.headers["location"].startswith(url)
            event = next(json.loads(line.removeprefix("data: "))
                         for line in response.iter_lines() if line.startswith("data: "))
        notification = event["ietf-restconf:notification"]["tapi-notification:notification"]
        assert notification["target-object-identifier"] == "svc-1"
    assert f"POST {CC} by 'teraflowsdn' (client certificate): 201" in lines()


# -- RFC 7589 §7: the username --------------------------------------------------------------------


#: As ``getpeercert`` returns it, its names in the order of the certificate.
CERTIFICATE = {
    "subject": ((("organizationName", "ACME"),), (("commonName", "outer"),), (("commonName", "Jürgen"),)),
    "subjectAltName": (
        ("URI", "urn:x"), ("DNS", "TFS.Example.ORG"), ("email", "Joe.Doe@EXAMPLE.org"), ("email", "b@x"),
        ("IP Address", "2001:DB8:0:0:0:0:0:1"), ("IP Address", "192.0.2.1"),
    ),
}


class TestUsername:
    @pytest.mark.parametrize(("entry", "certificate", "username"), [
        (("*", "specified", "Tfs Controller"), {}, "Tfs Controller"),
        (("*", "san-rfc822-name"), CERTIFICATE, "Joe.Doe@example.org"),
        (("*", "san-dns-name"), CERTIFICATE, "tfs.example.org"),
        (("*", "san-ip-address"), CERTIFICATE, "20010db8000000000000000000000001"),
        (("*", "san-ip-address"), {"subjectAltName": (("IP Address", "192.0.2.1"),)}, "192.0.2.1"),
        (("*", "san-any"), CERTIFICATE, "tfs.example.org"),
        (("*", "common-name"), CERTIFICATE, "Jürgen"),
        (("*", "san-any"), {"subjectAltName": (("URI", "urn:x"),)}, None),
        (("*", "san-any"), {"subject": CERTIFICATE["subject"]}, None),
        (("*", "san-rfc822-name"), {"subjectAltName": (("email", "no-host"),)}, None),
        (("*", "san-ip-address"), {"subjectAltName": (("IP Address", "<invalid>"),)}, None),
        (("*", "common-name"), {"subjectAltName": CERTIFICATE["subjectAltName"]}, None),
        # RFC 6241 §2.2: the characters of XML only.
        (("*", "san-dns-name"), {"subjectAltName": (("DNS", "a\0b"),)}, None),
        (("*", "common-name"), {"subject": ((("commonName", ""),),)}, None),
    ])
    def test_map_types(self, entry: Any, certificate: dict[str, Any], username: str | None) -> None:
        assert map_username(MapEntry(*entry), certificate) == username

    def test_the_first_entry_that_gives_a_name(self) -> None:
        der, other = b"trusted CA", "ee" * 32
        ca = tls_module.fingerprint(der)
        leaf = "aa" * 32
        dns = {"subjectAltName": (("DNS", "tfs"),)}

        def derive(*entries: Any, issuers: tuple[str, ...] = (ca,)) -> str | None:
            return CertToName(names(*entries), [der]).derive(leaf, issuers, dns)

        assert derive((other, "specified", "x"), (leaf, "specified", "the leaf"), ("*", "san-any")) == "the leaf"
        assert derive((ca, "specified", "its CA"), (leaf, "specified", "the leaf")) == "its CA"
        # (d): an entry without a name for this certificate is passed over.
        assert derive((leaf, "san-ip-address"), ("*", "san-any")) == "tfs"
        assert derive((other, "specified", "x")) is None
        # (b) 2: a CA counts only if this server trusts it and it is in the chain.
        assert derive((other, "specified", "x"), issuers=(other, ca)) is None
        assert derive((ca, "specified", "its CA"), issuers=()) is None

    @pytest.mark.parametrize(("map_type", "username"), [
        ("specified tfs", "tfs"),
        ("san-rfc822-name", "Joe.Doe@example.org"),
        ("san-dns-name", "tfs.example.org"),
        ("san-ip-address", "20010db8000000000000000000000001"),
        ("san-any", "Joe.Doe@example.org"),
        ("common-name", "Jürgen"),
    ])
    def test_over_the_wire(
        self, pki: Pki, mutual: TlsSettings, map_type: str, username: str, lines: Callable[[], list[str]],
    ) -> None:
        name = f"wire-{map_type.split()[0]}"
        cert = pki.issue(name, pki.ca, subject="/O=ACME/CN=Jürgen",
                         san="URI:urn:x,email:Joe.Doe@EXAMPLE.org,DNS:TFS.Example.ORG,IP:2001:db8::1")
        settings = TlsSettings(mutual.cert_file, mutual.key_file, mutual.client_ca_file,
                               parse_cert_to_name(f"{ANY_CA} {map_type}"))
        with serving(settings) as url, client(pki, url, cert) as http:
            assert http.post(f"{API}/nope").status_code == 404
        assert f"POST {API}/nope by {username!r} (client certificate): 404" in lines()

    @pytest.mark.parametrize("tokens", [(), (TOKEN,)])
    def test_no_username_closes_the_connection(
        self, pki: Pki, mutual: TlsSettings, tokens: tuple[str, ...], lines: Callable[[], list[str]],
    ) -> None:
        """RFC 7589 §7 (d): "the TLS session MUST be terminated". A token does
        not make up for it, nor is ``/health`` served on it."""
        nameless = pki.issue(f"nameless-{len(tokens)}", pki.ca, subject="/CN=only a common name")
        with serving(mutual, api_tokens=tokens) as url:
            for path in (API, "/health"):
                with client(pki, url, nameless) as http, pytest.raises(httpx.TransportError):
                    http.get(path, headers={"Authorization": f"Bearer {TOKEN}"})
            with client(pki, url, pki.client) as http:
                assert http.get(API).status_code == 200
        (warning, *_) = [line for line in lines() if "closed" in line]
        assert "ADAPTER_TLS_CERT_TO_NAME" in warning
        assert nameless.fingerprint.replace(":", "").lower() in warning

    @pytest.mark.parametrize("version", [ssl.TLSVersion.TLSv1_2, ssl.TLSVersion.TLSv1_3])
    def test_a_ca_of_the_chain(self, pki: Pki, version: ssl.TLSVersion, lines: Callable[[], list[str]]) -> None:
        """Entries by CA fingerprint, where the CA file holds two
        intermediates without their root; and on a resumed session, which has
        no chain of its own."""
        tag = version.name
        one, two = (pki.issue(f"{n}-{tag}", pki.ca, subject=f"/CN={n}", ca=True) for n in ("one", "two"))
        bundle = pki.dir / f"bundle-{tag}.crt"
        bundle.write_text(one.crt.read_text() + two.crt.read_text())
        of_one, of_two = (pki.issue(f"of-{ca.crt.stem}", ca) for ca in (one, two))
        settings = TlsSettings(str(pki.server.crt), str(pki.server.key), str(bundle), parse_cert_to_name(
            f"{pki.ca.fingerprint} specified root; {one.fingerprint} specified operators; "
            f"{two.fingerprint.lower()} specified guests"))
        with serving(settings) as url:
            for cert in (of_one, of_two):
                context, session = client_context(pki, cert), None
                context.maximum_version = version
                for _ in range(2):
                    with connect(url, context, session=session) as connection:
                        assert " 404 " in exchange(connection, f"POST {API}/nope HTTP/1.1")
                        session = connection.session
                        resumed = connection.session_reused
                assert resumed is (version == ssl.TLSVersion.TLSv1_2)
            # The root is in no file of this server, so its other certificates
            # are strangers.
            with pytest.raises(OSError), connect(url, client_context(pki, pki.client)) as connection:
                exchange(connection)
        users = [line.split("'")[1] for line in lines() if line.startswith("POST")]
        assert users == ["operators"] * 2 + ["guests"] * 2


# -- settings --------------------------------------------------------------------------------------


class TestSettings:
    @pytest.fixture
    def env(self, pki: Pki, monkeypatch: pytest.MonkeyPatch) -> Callable[..., Settings]:
        def read(**values: str | Path) -> Settings:
            for name, value in values.items():
                monkeypatch.setenv(f"ADAPTER_TLS_{name}", str(value))
            return Settings.from_env()

        return read

    def test_none(self, env: Callable[..., Settings]) -> None:
        # As the compose file passes what is not set.
        assert env(CERT_FILE="", KEY_FILE="", CLIENT_CA_FILE="", CERT_TO_NAME="").tls is None

    def test_all(self, pki: Pki, env: Callable[..., Settings]) -> None:
        settings = env(CERT_FILE=pki.server.crt, KEY_FILE=pki.server.key)
        assert settings.tls == TlsSettings(str(pki.server.crt), str(pki.server.key))
        assert not settings.client_certificates
        settings = env(CLIENT_CA_FILE=pki.ca.crt)
        assert settings.client_certificates and settings.tls is not None
        assert settings.tls.cert_to_name == names(("*", "san-any"))
        settings = env(CERT_TO_NAME=f" {pki.client.fingerprint}  specified  TFS one ;* common-name; ")
        assert settings.tls is not None
        assert settings.tls.cert_to_name == names(
            (pki.client.fingerprint.replace(":", "").lower(), "specified", "TFS one"), ("*", "common-name"))

    @pytest.mark.parametrize(("values", "problem"), [
        ({"CERT_FILE": "x"}, "without ADAPTER_TLS_KEY_FILE"),
        ({"KEY_FILE": "x"}, "without ADAPTER_TLS_CERT_FILE"),
        ({"CLIENT_CA_FILE": "x"}, "client certificates need HTTPS"),
        ({"CERT_TO_NAME": "* san-any"}, "without ADAPTER_TLS_CLIENT_CA_FILE"),
        ({"CERT_FILE": "x", "KEY_FILE": "x", "CERT_TO_NAME": "* san-any"}, "without ADAPTER_TLS_CLIENT_CA_FILE"),
    ])
    def test_part_of_a_configuration(
        self, env: Callable[..., Settings], values: dict[str, str], problem: str,
    ) -> None:
        with pytest.raises(SettingsError, match=problem):
            env(**values)

    @pytest.mark.parametrize(("value", "problem"), [
        (";", "no entry"),
        ("san-any", "entry 1: 'san-any' is neither"),
        ("* san-any; ab:cd san-any", "entry 2: 'ab:cd' is neither"),
        ("*", "map type ''"),
        ("* san-uri", "map type 'san-uri' is not one of"),
        ("* specified", "needs a username"),
        ("* san-any tfs", "only map type 'specified'"),
    ])
    def test_cert_to_name(self, value: str, problem: str) -> None:
        with pytest.raises(SettingsError, match=problem.replace("*", r"\*")):
            parse_cert_to_name(value)

    def test_files(self, pki: Pki, tmp_path: Path) -> None:
        cert, key, ca = str(pki.server.crt), str(pki.server.key), str(pki.ca.crt)
        missing, junk, encrypted = str(tmp_path / "missing"), tmp_path / "junk", tmp_path / "encrypted.key"
        junk.write_text("not a certificate")
        openssl("pkey", "-in", key, "-aes128", "-passout", "pass:x", "-out", encrypted)
        for tls, problem in (
            (TlsSettings(missing, key), "ADAPTER_TLS_CERT_FILE: cannot read .*missing.*: No such file"),
            (TlsSettings(cert, missing), "ADAPTER_TLS_KEY_FILE: cannot read .*missing"),
            (TlsSettings(cert, str(tmp_path)), "ADAPTER_TLS_KEY_FILE: cannot read .*Is a directory"),
            (TlsSettings(cert, str(pki.client.key)), "client.key.* is not the key of the certificate .*server.crt"),
            (TlsSettings(str(junk), key), "are not a PEM certificate and its PEM key"),
            (TlsSettings(cert, str(junk)), "are not a PEM certificate and its PEM key"),
            (TlsSettings(cert, str(encrypted)), "is encrypted"),
            (TlsSettings(cert, key, missing), "ADAPTER_TLS_CLIENT_CA_FILE: cannot read"),
            (TlsSettings(cert, key, str(junk)), "ADAPTER_TLS_CLIENT_CA_FILE: .* holds no PEM certificate"),
            (TlsSettings(cert, key, "/dev/null"), "ADAPTER_TLS_CLIENT_CA_FILE: .* holds no PEM certificate"),
            (TlsSettings(cert, key, cert), "ADAPTER_TLS_CLIENT_CA_FILE: .* holds no CA certificate"),
        ):
            with pytest.raises(SettingsError, match=problem):
                server_context(tls)
        assert server_context(TlsSettings(cert, key, ca)).verify_mode == ssl.CERT_OPTIONAL

    @pytest.mark.skipif(os.geteuid() == 0, reason="root reads every file")
    def test_a_key_the_adapter_may_not_read(self, pki: Pki, tmp_path: Path) -> None:
        key = tmp_path / "server.key"
        key.touch(mode=0o000)
        with pytest.raises(SettingsError, match=f"Permission denied .the adapter runs as uid {os.getuid()}"):
            server_context(TlsSettings(str(pki.server.crt), str(key)))

    def test_the_bare_factory_refuses_https(self, pki: Pki, env: Callable[..., Settings]) -> None:
        """``uvicorn tapi213.app:create_app --factory`` would serve HTTP."""
        env(CERT_FILE=pki.server.crt, KEY_FILE=pki.server.key)
        with pytest.raises(SettingsError, match="python -m tapi213"):
            create_app()


# -- python -m tapi213, the image's command, and its healthcheck ------------------------------------


class TestCommand:
    def run(self, module: str, port: int, **values: str | Path) -> subprocess.Popen[str]:
        environment = {k: v for k, v in os.environ.items() if not k.startswith(("ADAPTER_", "TWIN"))}
        environment |= {k: str(v) for k, v in values.items()}
        environment |= {"ADAPTER_PORT": str(port), "TWIN_BASE_URL": "http://127.0.0.1:9"}
        return subprocess.Popen([sys.executable, "-m", module], cwd=ADAPTER, env=environment,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)

    @pytest.fixture
    def port(self) -> int:
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            return int(probe.getsockname()[1])

    @pytest.mark.parametrize("kind", ["http", "https", "https with a client CA"])
    def test_it_serves_and_is_healthy(self, pki: Pki, port: int, kind: str) -> None:
        values: dict[str, str | Path] = {}
        if kind != "http":
            values = {"ADAPTER_TLS_CERT_FILE": pki.server.crt, "ADAPTER_TLS_KEY_FILE": pki.server.key}
        if kind.endswith("CA"):
            values["ADAPTER_TLS_CLIENT_CA_FILE"] = pki.ca.crt
        assert self.run("tapi213.healthcheck", port, **values).wait(timeout=20) != 0
        server = self.run("tapi213", port, **values)
        try:
            deadline = time.monotonic() + 20
            while self.run("tapi213.healthcheck", port, **values).wait(timeout=20) != 0:
                assert time.monotonic() < deadline and server.poll() is None
                time.sleep(0.1)
            scheme = kind.split()[0]
            with client(pki, f"{scheme}://127.0.0.1:{port}") as http:
                assert http.get(API).status_code == (401 if kind.endswith("CA") else 200)
                assert "server" not in http.get("/health").headers
        finally:
            server.terminate()
            output, _ = server.communicate(timeout=20)
        assert f"Uvicorn running on {scheme}://127.0.0.1:{port}" in output
        assert f"transport={scheme} " in output

    def test_invalid_settings_stop_it(self, pki: Pki, port: int) -> None:
        server = self.run("tapi213", port, ADAPTER_TLS_CERT_FILE=pki.server.crt, ADAPTER_TLS_KEY_FILE=pki.client.key)
        output, _ = server.communicate(timeout=20)
        assert server.returncode == 1
        assert output.startswith("ERROR:    tapi213: ADAPTER_TLS_CERT_FILE, ADAPTER_TLS_KEY_FILE: the key ")
        assert "Traceback" not in output


# -- scripts/dev-pki.sh --------------------------------------------------------------------------------


def test_the_development_pki(tmp_path: Path, pki: Pki) -> None:
    assert (pki.server.key.stat().st_mode & 0o777) == 0o600
    again = subprocess.run([DEV_PKI, pki.dir], capture_output=True, text=True, check=False)
    assert again.returncode != 0 and "already holds a PKI" in again.stderr
    subprocess.run([DEV_PKI, tmp_path / "pki"], check=True, capture_output=True,
                   env={**os.environ, "SERVER_SAN": "DNS:adapter.example,IP:10.0.0.1", "CLIENT_SAN": "email:a@b.example"})
    for name, san in (("server", "DNS:adapter.example, IP Address:10.0.0.1"), ("client", "email:a@b.example")):
        assert san in openssl("x509", "-in", tmp_path / "pki" / f"{name}.crt", "-noout", "-text")


def test_its_default_directory_is_ignored_by_git() -> None:
    if shutil.which("git") is None or not (REPO / ".git").exists():
        pytest.skip("not a git checkout")
    path = DEV_PKI.parents[1] / "pki" / "server.key"
    assert subprocess.run(["git", "check-ignore", "-q", path], cwd=REPO, check=False).returncode == 0
