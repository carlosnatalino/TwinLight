"""The adapter's RESTCONF server (RFC 8040), serving T-API v2.1.3.

Resources:

``/.well-known/host-meta``
    the RESTCONF root, ``/restconf`` (§3.1).
``{+restconf}``, ``{+restconf}/yang-library-version``
    the API resource (§3.3).
``{+restconf}/data[/<api-path>]``
    the datastore and its data resources (§3.4, §3.5): GET, HEAD, OPTIONS,
    POST, PUT, PATCH (plain patch, §4.6.1) and DELETE, with the ``content``
    query parameter (§4.8.1), entity-tags and timestamps (§3.4.1, §3.5.1) and
    the conditional requests of RFC 9110 §13.
``{+restconf}/operations[/<module>:<rpc>]``
    the RPCs of the implemented modules (§3.3.2, §3.6).
``/streams/<name>``
    a notification subscription's event stream (§6.3, ``text/event-stream``).
``/health``
    the adapter's liveness and whether it reaches the twin (not RESTCONF).

The datastore also holds the IETF modules' state RFC 8040 asks of every
server: ``ietf-yang-library`` (RFC 8525 and its RFC 7895 ``modules-state``)
and ``ietf-restconf-monitoring:restconf-state`` (§9).
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import format_datetime, parsedate_to_datetime
from typing import Any
from urllib.parse import parse_qsl, quote

from fastapi import FastAPI, Request
from starlette.responses import JSONResponse, Response, StreamingResponse

from tapi213 import paths, yang
from tapi213.datastore import Datastore, View
from tapi213.errors import YANG_JSON, RestconfError, not_found, protocol_error
from tapi213.notifications import NotificationStore
from tapi213.rpcs import Rpcs
from tapi213.schema import Node, Schema, schema
from tapi213.tls import CERTIFICATE_USERNAME, SettingsError, TlsSettings
from tapi213.twin import TwinAuthError, TwinClient, TwinUnavailableError

log = logging.getLogger("tapi213")

RESTCONF_ROOT = "/restconf"
STREAM_ROOT = "/streams"
YANG_LIBRARY_REVISION = "2019-01-04"
_ACCEPTED_INPUT = frozenset({YANG_JSON, "application/json"})
_ACCEPTABLE_OUTPUT = frozenset({YANG_JSON, "application/yang-data", "application/json", "application/*", "*/*"})
_CONTENT_VALUES = ("config", "nonconfig", "all")
_IETF_TOP = {
    "ietf-yang-library:yang-library",
    "ietf-yang-library:modules-state",
    "ietf-restconf-monitoring:restconf-state",
}
UNSAFE = frozenset({"POST", "PUT", "PATCH", "DELETE"})


@dataclass
class Settings:
    twin_base_url: str = "http://twin:8080"
    twin_token: str | None = None
    api_tokens: tuple[str, ...] = ()
    cache_seconds: float = 1.0
    poll_seconds: float = 5.0
    http_timeout: float = 120.0
    log_level: str = "INFO"
    tls: TlsSettings | None = None

    @property
    def client_certificates(self) -> bool:
        return self.tls is not None and self.tls.client_ca_file is not None

    @classmethod
    def from_env(cls) -> Settings:
        tokens = tuple(t.strip() for t in os.getenv("ADAPTER_API_TOKENS", "").split(",") if t.strip())
        return cls(
            twin_base_url=os.getenv("TWIN_BASE_URL", cls.twin_base_url).rstrip("/"),
            twin_token=os.getenv("TWINLIGHT_API_TOKEN", "").strip() or None,
            api_tokens=tokens,
            cache_seconds=float(os.getenv("ADAPTER_CACHE_SECONDS", "1")),
            poll_seconds=float(os.getenv("ADAPTER_POLL_SECONDS", "5")),
            http_timeout=float(os.getenv("ADAPTER_HTTP_TIMEOUT", "120")),
            log_level=os.getenv("ADAPTER_LOG_LEVEL", "INFO").upper(),
            tls=TlsSettings.from_env(),
        )

    def __repr__(self) -> str:
        # Never the tokens (they are credentials), only whether there are any.
        return (
            f"Settings(twin_base_url={self.twin_base_url!r}, twin_token={'set' if self.twin_token else None}, "
            f"api_tokens={len(self.api_tokens)}, cache_seconds={self.cache_seconds}, "
            f"poll_seconds={self.poll_seconds}, http_timeout={self.http_timeout}, "
            f"log_level={self.log_level!r}, tls={self.tls!r})"
        )


# -- the IETF modules' data ---------------------------------------------------------------


def _module_entries(s: Schema) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    implemented: list[dict[str, Any]] = []
    imported: list[dict[str, Any]] = []
    for name, info in sorted(s.modules.items()):
        entry = {"name": name, "revision": info["revision"], "namespace": info["namespace"]}
        (implemented if info["implemented"] else imported).append(entry)
    implemented += [
        {"name": "ietf-yang-library", "revision": YANG_LIBRARY_REVISION,
         "namespace": "urn:ietf:params:xml:ns:yang:ietf-yang-library"},
        {"name": "ietf-restconf-monitoring", "revision": "2017-01-26",
         "namespace": "urn:ietf:params:xml:ns:yang:ietf-restconf-monitoring"},
    ]
    imported += [
        {"name": n, "revision": r, "namespace": f"urn:ietf:params:xml:ns:yang:{n}"}
        for n, r in (
            ("ietf-restconf", "2017-01-26"), ("ietf-datastores", "2018-02-14"),
            ("ietf-yang-types", "2013-07-15"), ("ietf-inet-types", "2013-07-15"),
        )
    ]
    return implemented, imported


def yang_library(s: Schema) -> dict[str, Any]:
    implemented, imported = _module_entries(s)
    content_id = hashlib.sha1(json.dumps([implemented, imported], sort_keys=True).encode()).hexdigest()
    return {
        "module-set": [{"name": "tapi-v2.1.3", "module": implemented, "import-only-module": imported}],
        "schema": [{"name": "tapi-v2.1.3", "module-set": ["tapi-v2.1.3"]}],
        "datastore": [
            {"name": "ietf-datastores:running", "schema": "tapi-v2.1.3"},
            {"name": "ietf-datastores:operational", "schema": "tapi-v2.1.3"},
        ],
        "content-id": content_id,
    }


def modules_state(s: Schema) -> dict[str, Any]:
    implemented, imported = _module_entries(s)
    return {
        "module-set-id": yang_library(s)["content-id"],
        "module": [
            *({**m, "conformance-type": "implement"} for m in implemented),
            *({**m, "conformance-type": "import"} for m in imported),
        ],
    }


#: RFC 8040 §9.1.2: the defaults capability is mandatory. The adapter
#: reports what its client or the twin set, RFC 6243's "explicit".
CAPABILITIES = ["urn:ietf:params:restconf:capability:defaults:1.0?basic-mode=explicit"]


def restconf_state(store: NotificationStore, base: str) -> dict[str, Any]:
    state: dict[str, Any] = {"capabilities": {"capability": list(CAPABILITIES)}}
    streams = [
        {
            "name": store.stream_name(uuid),
            "description": f"tapi-notification subscription {uuid}",
            "access": [{"encoding": "json", "location": f"{base}{store.stream_address(uuid)}"}],
        }
        for uuid in store.subscriptions
    ]
    if streams:
        state["streams"] = {"stream": streams}
    return state


# -- request checks -------------------------------------------------------------------------


def _header(request: Request, name: str) -> str | None:
    values = request.headers.getlist(name)
    return ", ".join(values) if values else None


def _media(value: str) -> str:
    return value.split(";", 1)[0].strip().lower()


def _acceptable(accept: str) -> bool:
    for item in accept.split(","):
        media, *params = (part.strip() for part in item.split(";"))
        if not media:
            continue
        q = next((p.split("=", 1)[1] for p in params if p.lower().startswith("q=")), "1")
        try:
            if float(q) == 0:
                continue
        except ValueError:
            continue
        if media.lower() in _ACCEPTABLE_OUTPUT:
            return True
    return False


def _query(request: Request, *, data: bool) -> str:
    """The ``content`` of a request; refuses any other query parameter
    (RFC 8040 §4.8: "MUST" be 400 ``invalid-value``)."""
    pairs = parse_qsl(request.url.query, keep_blank_values=True)
    names = [n for n, _ in pairs]
    content = "all"
    for name, value in pairs:
        if names.count(name) > 1:
            raise protocol_error(400, "invalid-value", f"query parameter {name!r} is given more than once")
        if name != "content":
            raise protocol_error(400, "invalid-value", f"query parameter {name!r} is not supported by this server")
        if request.method not in ("GET", "HEAD") or not data:
            raise protocol_error(
                400, "invalid-value",
                "query parameter 'content' is only for a GET or HEAD of the datastore or a data resource",
            )
        if value not in _CONTENT_VALUES:
            raise protocol_error(400, "invalid-value", f"content={value!r} is not one of config, nonconfig, all")
        content = value
    return content


def _check_media(request: Request, body: bytes) -> None:
    accept = _header(request, "accept")
    if accept and accept.strip() and not _acceptable(accept):
        raise protocol_error(406, "invalid-value", f"cannot answer in {accept!r}: this server encodes {YANG_JSON}")
    if body:
        content_type = _header(request, "content-type")
        if content_type is None or _media(content_type) not in _ACCEPTED_INPUT:
            raise protocol_error(
                415, "invalid-value",
                f"a request body is {YANG_JSON}"
                + (f", not {content_type!r}" if content_type else "; it has no Content-Type")
                + (" (YANG Patch, RFC 8072, is not supported)" if content_type and "yang-patch" in content_type else ""),
            )


def _parse_body(body: bytes) -> Any:
    def no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for key, value in pairs:
            if key in out:
                raise ValueError(f"member {key!r} appears twice")
            out[key] = value
        return out

    try:
        return json.loads(body, object_pairs_hook=no_duplicates)
    except ValueError as exc:
        raise RestconfError(400, "malformed-message", f"the body is not JSON: {exc}") from exc


# -- validators ------------------------------------------------------------------------------


def _etag(tag: str) -> str:
    return f'"{tag}"'


def _http_date(when: float) -> str:
    return format_datetime(datetime.fromtimestamp(when, UTC), usegmt=True)


def _tags(value: str) -> tuple[bool, list[tuple[bool, str]]]:
    if value.strip() == "*":
        return True, []
    out = []
    for item in value.split(","):
        item = item.strip()
        weak = item.startswith("W/")
        item = item[2:] if weak else item
        if len(item) >= 2 and item[0] == item[-1] == '"':
            out.append((weak, item[1:-1]))
    return False, out


def _date(request: Request, name: str) -> float | None:
    value = _header(request, name)
    if value is None:
        return None
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    stamp = when.timestamp()
    return None if stamp > datetime.now(UTC).timestamp() else stamp


def _precondition_failed(message: str) -> RestconfError:
    return protocol_error(412, "operation-failed", message)


def check_write(request: Request, view: View, exists: bool) -> None:
    """RFC 9110 §13.2.2, for a write: ``If-Match`` names the current tag of
    the configuration or of the whole datastore; ``If-Unmodified-Since`` is
    the configuration's time (edit collision prevention, RFC 8040 §3.4.1)."""
    current = {view.config_validator.tag, view.full.tag}
    if_match = _header(request, "if-match")
    if if_match is not None:
        any_tag, tags = _tags(if_match)
        if not exists:
            raise _precondition_failed("If-Match: the target resource does not exist")
        if not (any_tag or any(not weak and tag in current for weak, tag in tags)):
            raise _precondition_failed(
                f"If-Match: the datastore changed; its entity-tag is now {_etag(view.config_validator.tag)} "
                f"(configuration) or {_etag(view.full.tag)}",
            )
    elif exists and (date := _date(request, "if-unmodified-since")) is not None:
        if int(view.config_validator.modified) > date:
            raise _precondition_failed(
                f"If-Unmodified-Since: the configuration was modified at "
                f"{_http_date(view.config_validator.modified)}",
            )
    if_none_match = _header(request, "if-none-match")
    if if_none_match is not None and exists:
        any_tag, tags = _tags(if_none_match)
        if any_tag:
            raise _precondition_failed("If-None-Match: *: the target resource exists")
        if any(tag in current for _weak, tag in tags):
            raise _precondition_failed("If-None-Match: the entity-tag matches the current one")


def read_outcome(request: Request, tag: str, modified: float) -> Response | None:
    """A 304 or 412 instead of a GET's 2xx (RFC 9110 §13.2.2), or None."""
    if_match = _header(request, "if-match")
    if if_match is not None:
        any_tag, tags = _tags(if_match)
        if not (any_tag or any(not weak and t == tag for weak, t in tags)):
            raise _precondition_failed(f"If-Match: the representation changed; its entity-tag is now {_etag(tag)}")
    elif (date := _date(request, "if-unmodified-since")) is not None and int(modified) > date:
        raise _precondition_failed(f"If-Unmodified-Since: modified at {_http_date(modified)}")
    if_none_match = _header(request, "if-none-match")
    headers = {"ETag": _etag(tag), "Last-Modified": _http_date(modified)}
    if if_none_match is not None:
        any_tag, tags = _tags(if_none_match)
        if any_tag or any(t == tag for _weak, t in tags):
            return Response(status_code=304, headers=headers)
    elif (date := _date(request, "if-modified-since")) is not None and int(modified) <= date:
        return Response(status_code=304, headers=headers)
    return None


# -- authentication (opt-in, RFC 8040 §2.5) ---------------------------------------------------


@dataclass(frozen=True)
class Client:
    """An authenticated client: the mechanism, and the RESTCONF username it
    provided. A bearer token provides none (RFC 6750)."""

    mechanism: str
    username: str | None = None

    def __str__(self) -> str:
        return f"{self.username!r} ({self.mechanism})" if self.username else f"a client with a {self.mechanism}"


def token_client(request: Request, tokens: tuple[str, ...]) -> Client | None:
    """The client of a request that presents one of ``tokens``: as a bearer
    token, or as the password of HTTP Basic authentication (TeraFlowSDN's
    transport_api driver sends a username and a password)."""
    header = request.headers.get("authorization", "")
    scheme, _, credentials = header.partition(" ")
    presented: str | None = None
    client = Client("bearer token")
    if scheme.lower() == "bearer":
        presented = credentials.strip()
    elif scheme.lower() == "basic":
        try:
            username, _, presented = base64.b64decode(credentials.strip(), validate=True).decode().partition(":")
            client = Client("HTTP Basic token", username or None)
        except (ValueError, UnicodeDecodeError):
            presented = None
    if not presented:
        return None
    if any(hmac.compare_digest(presented.encode(), t.encode()) for t in tokens):
        return client
    return None


def certificate_client(request: Request) -> Client | None:
    """The client of a connection that presented a verified certificate. The
    server's protocol class put its username in the scope
    (``tls.client_certificate_protocol``). No header is evidence of a
    certificate."""
    username = request.scope.get("state", {}).get(CERTIFICATE_USERNAME)
    return Client("client certificate", username) if username is not None else None


def challenge(settings: Settings) -> RestconfError:
    """The ``401`` of a request without valid credentials. Its
    ``WWW-Authenticate`` is mandatory (RFC 9110 §15.5.2), but no registered
    scheme stands for a TLS client certificate, hence a name of its own when
    only a certificate would do."""
    accepted = []
    if settings.client_certificates:
        accepted.append("a TLS client certificate")
    if settings.api_tokens:
        accepted.append("a bearer token, or Basic with the token as password")
        schemes = 'Bearer realm="tapi-v2.1.3", Basic realm="tapi-v2.1.3"'
    else:
        schemes = 'ClientCertificate realm="tapi-v2.1.3"'
    return protocol_error(
        401, "access-denied", f"this adapter requires credentials: {', or '.join(accepted)}",
        headers={"WWW-Authenticate": schemes},
    )


# -- the application ------------------------------------------------------------------------------


def _configure_logging(level: str) -> None:
    """The adapter's own log lines, beside uvicorn's: uvicorn configures its
    loggers only, so ``tapi213`` gets a handler of its own."""
    log.setLevel(level)
    if not log.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(levelname)s:     %(name)s: %(message)s"))
        log.addHandler(handler)
        log.propagate = False


def create_app(settings: Settings | None = None, *, twin: TwinClient | None = None) -> FastAPI:
    """The adapter's ASGI application. Without ``settings`` it is the factory
    of a plain uvicorn command line, which would serve HTTP whatever
    ``ADAPTER_TLS_*`` asks for, so it refuses to start then."""
    if settings is None:
        settings = Settings.from_env()
        if settings.tls is not None:
            raise SettingsError("ADAPTER_TLS_CERT_FILE is set: start the adapter with `python -m tapi213` to serve HTTPS")
    mechanisms = (["client certificate"] if settings.client_certificates else []) + (
        ["token"] if settings.api_tokens else [])
    _configure_logging(settings.log_level)
    s = schema()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        client = twin or TwinClient(
            settings.twin_base_url, settings.twin_token,
            timeout=settings.http_timeout, cache_seconds=settings.cache_seconds,
        )
        store = NotificationStore(STREAM_ROOT)
        datastore = Datastore(s, client, store)
        app.state.twin = client
        app.state.store = store
        app.state.datastore = datastore
        app.state.rpcs = Rpcs(s, datastore)
        poller = asyncio.create_task(_poll(datastore, store, settings.poll_seconds))
        log.info(
            "T-API v2.1.3 adapter up; twin=%s twin-credentials=%s transport=%s client-authentication=%s",
            settings.twin_base_url, "bearer token" if settings.twin_token else "none",
            "https" if settings.tls else "http", " or ".join(mechanisms) or "off",
        )
        try:
            yield
        finally:
            poller.cancel()
            await client.aclose()

    app = FastAPI(
        title="TwinLight T-API v2.1.3 adapter",
        description="RFC 8040 RESTCONF server for ONF T-API v2.1.3, in front of TwinLight's v2.6.0.",
        version="1.0.0",
        lifespan=lifespan,
        docs_url=None, redoc_url=None, openapi_url=None,
    )

    @app.middleware("http")
    async def authenticate(request: Request, call_next: Any) -> Response:
        """Opt-in: with ``ADAPTER_TLS_CLIENT_CA_FILE`` or
        ``ADAPTER_API_TOKENS`` set, every request but ``/health`` comes from a
        client with a certificate or a token, whichever of them is set up."""
        if not mechanisms or request.scope["path"] == "/health":
            response: Response = await call_next(request)
            return response
        client = certificate_client(request) if settings.client_certificates else None
        client = client or token_client(request, settings.api_tokens)
        if client is None:
            return challenge(settings).response(head=request.method == "HEAD")
        response = await call_next(request)
        if request.method in UNSAFE:
            path = quote(request.scope["path"], safe="/:=,")
            log.info("%s %s by %s: %d", request.method, path, client, response.status_code)
        return response

    async def restconf_error(request: Request, exc: Exception) -> Response:
        assert isinstance(exc, RestconfError)
        return exc.response(head=request.method == "HEAD")

    async def twin_error(request: Request, exc: Exception) -> Response:
        # A gateway whose upstream is down or refuses its credentials.
        return RestconfError(
            502, "operation-failed", f"the twin behind this adapter is not available: {exc}",
        ).response(head=request.method == "HEAD")

    async def internal_error(request: Request, exc: Exception) -> Response:
        log.exception("unexpected error on %s %s", request.method, request.url.path, exc_info=exc)
        return RestconfError(
            500, "operation-failed", f"the adapter failed: {type(exc).__name__}",
        ).response(head=request.method == "HEAD")

    app.add_exception_handler(RestconfError, restconf_error)
    app.add_exception_handler(TwinUnavailableError, twin_error)
    app.add_exception_handler(TwinAuthError, twin_error)
    app.add_exception_handler(Exception, internal_error)

    @app.get("/health", include_in_schema=False)
    async def health(request: Request) -> JSONResponse:
        client: TwinClient = request.app.state.twin
        reachable, problem = True, None
        try:
            await client.health()
            await client.get_context()
        except (TwinUnavailableError, TwinAuthError) as exc:
            reachable, problem = False, str(exc)
        return JSONResponse({
            "status": "ok" if reachable else "degraded",
            "twin": client.base_url,
            "twin-reachable": reachable,
            "twin-error": problem,
            "subscriptions": len(request.app.state.store.subscriptions),
        })

    @app.get("/.well-known/host-meta", include_in_schema=False)
    async def host_meta() -> Response:
        xrd = (
            '<XRD xmlns="http://docs.oasis-open.org/ns/xri/xrd-1.0">\n'
            f'  <Link rel="restconf" href="{RESTCONF_ROOT}"/>\n'
            "</XRD>\n"
        )
        return Response(xrd, media_type="application/xrd+xml")

    async def api_resource(request: Request) -> Response:
        _check_media(request, b"")
        _query(request, data=False)
        if request.method == "OPTIONS":
            return Response(status_code=200, headers={"Allow": "GET, HEAD, OPTIONS"})
        body = {"ietf-restconf:restconf": {
            "data": {}, "operations": {}, "yang-library-version": YANG_LIBRARY_REVISION,
        }}
        return _json(body, request)

    app.add_api_route(RESTCONF_ROOT, api_resource, methods=["GET", "HEAD", "OPTIONS"], include_in_schema=False)

    async def library_version(request: Request) -> Response:
        _check_media(request, b"")
        _query(request, data=False)
        if request.method == "OPTIONS":
            return Response(status_code=200, headers={"Allow": "GET, HEAD, OPTIONS"})
        return _json({"ietf-restconf:yang-library-version": YANG_LIBRARY_REVISION}, request)

    app.add_api_route(
        f"{RESTCONF_ROOT}/yang-library-version", library_version,
        methods=["GET", "HEAD", "OPTIONS"], include_in_schema=False,
    )

    async def operations(request: Request) -> Response:
        _check_media(request, b"")
        _query(request, data=False)
        if request.method == "OPTIONS":
            return Response(status_code=200, headers={"Allow": "GET, HEAD, OPTIONS"})
        rpcs: Rpcs = request.app.state.rpcs
        return _json({"ietf-restconf:operations": {n: [None] for n in rpcs.names}}, request)

    app.add_api_route(
        f"{RESTCONF_ROOT}/operations", operations, methods=["GET", "HEAD", "OPTIONS"], include_in_schema=False,
    )

    async def operation(request: Request) -> Response:
        name = request.path_params["name"]
        rpcs: Rpcs = request.app.state.rpcs
        if name not in rpcs.names:
            raise not_found(f"no operation {name!r} in this server")
        if request.method == "OPTIONS":
            return Response(status_code=200, headers={"Allow": "OPTIONS, POST"})
        if request.method != "POST":
            raise protocol_error(
                405, "operation-not-supported", "an operation resource is invoked with POST (RFC 8040 §3.6)",
                headers={"Allow": "OPTIONS, POST"},
            )
        raw = await request.body()
        _check_media(request, raw)
        _query(request, data=False)
        input_node, output_node = s.rpc(name)
        module = name.split(":", 1)[0]
        value: dict[str, Any] = {}
        if raw:
            body = _parse_body(raw)
            if not isinstance(body, dict) or set(body) - {f"{module}:input"} or len(body) != 1:
                raise RestconfError(
                    400, "invalid-value",
                    f"the body of an operation is its input, {{\"{module}:input\": {{…}}}} (RFC 8040 §3.6.1)",
                )
            if input_node is None:
                raise RestconfError(400, "invalid-value", f"{name} takes no input")
            value = yang.check(s, input_node, body[f"{module}:input"], "input", f"/{name}/input")
        if input_node is not None:
            yang.constraints(input_node, value, f"/{name}/input", config_only=False)
        out = await rpcs.invoke(name, value)
        if output_node is None or out is None:
            return Response(status_code=204)
        return _json({f"{module}:output": out}, request)

    app.add_api_route(
        f"{RESTCONF_ROOT}/operations/{{name}}", operation,
        methods=["GET", "HEAD", "OPTIONS", "POST", "PUT", "PATCH", "DELETE"], include_in_schema=False,
    )

    async def data(request: Request) -> Response:
        raw_path = request.scope.get("raw_path") or request.url.path.encode()
        prefix = f"{RESTCONF_ROOT}/data".encode()
        api_path = raw_path.split(b"?", 1)[0][len(prefix):].decode("latin-1").lstrip("/")
        body_bytes = await request.body()
        _check_media(request, body_bytes)
        content = _query(request, data=True)
        datastore: Datastore = request.app.state.datastore
        first = api_path.split("/", 1)[0].split("=", 1)[0]
        if first in _IETF_TOP or first.split(":", 1)[0] in ("ietf-yang-library", "ietf-restconf-monitoring"):
            return await _ietf(request, api_path, content)
        target = paths.parse(s, api_path)
        method = request.method
        if method == "OPTIONS":
            return Response(status_code=200, headers=_allow(target))
        if method in ("GET", "HEAD"):
            return await _read(request, datastore, target, content)
        allowed = _allow(target)["Allow"].split(", ")
        if method not in allowed:
            raise protocol_error(405, "operation-not-supported", f"{method} is not allowed on this resource",
                                 headers=_allow(target))
        body = _parse_body(body_bytes) if body_bytes else None
        if method in ("POST", "PUT", "PATCH") and body is None:
            raise RestconfError(400, "invalid-value", f"a {method} carries the resource in its body (RFC 8040 §4)")
        if method == "DELETE" and body is not None:
            raise RestconfError(400, "invalid-value", "a DELETE carries no body")

        def check(view: View, exists: bool) -> None:
            if not exists and method in ("PATCH", "DELETE"):
                raise not_found(f"no such resource: {target.instance_identifier()}", target.instance_identifier())
            check_write(request, view, exists)

        created = await datastore.edit(method, target, body, check)
        if method == "POST":
            new = _created_target(s, target, body)
            return Response(status_code=201, headers={"Location": str(request.base_url).rstrip("/") + paths.location(RESTCONF_ROOT, new)})
        if method == "PUT" and created:
            return Response(status_code=201)
        return Response(status_code=204)

    data_methods = ["GET", "HEAD", "OPTIONS", "POST", "PUT", "PATCH", "DELETE"]
    app.add_api_route(f"{RESTCONF_ROOT}/data", data, methods=data_methods, include_in_schema=False)
    app.add_api_route(f"{RESTCONF_ROOT}/data/{{path:path}}", data, methods=data_methods, include_in_schema=False)

    async def _ietf(request: Request, api_path: str, content: str) -> Response:
        if request.method == "OPTIONS":
            return Response(status_code=200, headers={"Allow": "GET, HEAD, OPTIONS"})
        if request.method not in ("GET", "HEAD"):
            raise protocol_error(405, "operation-not-supported", "the IETF modules' data is state",
                                 headers={"Allow": "GET, HEAD, OPTIONS"})
        if content == "config":
            raise not_found("content=config: the IETF modules' data is config false")
        store: NotificationStore = request.app.state.store
        tops = {
            "ietf-yang-library:yang-library": yang_library(s),
            "ietf-yang-library:modules-state": modules_state(s),
            "ietf-restconf-monitoring:restconf-state": restconf_state(store, str(request.base_url).rstrip("/")),
        }
        steps = [p for p in api_path.split("/") if p]
        if steps[0] not in tops:
            raise RestconfError(400, "unknown-element", f"{steps[0]!r} is not a node of this server")
        value: Any = tops[steps[0]]
        member = steps[0]
        for step in steps[1:]:
            if not isinstance(value, dict) or step not in value:
                raise not_found(f"no such resource: /{api_path}")
            value, member = value[step], f"{steps[0].split(':')[0]}:{step}"
        return _json({member: value}, request)

    async def _read(request: Request, datastore: Datastore, target: paths.Target, content: str) -> Response:
        view = await datastore.view()
        node = target.node
        if content == "config" and node is not None and node.config is False:
            raise not_found(
                "content=config: the target is config false, so it has no configuration data; "
                "use content=nonconfig or content=all",
                target.instance_identifier(),
            )
        validator = view.config_validator if content == "config" else view.full
        if target.is_datastore:
            members: dict[str, Any] = dict(yang.filter_content(s.root, view.tree, content) or {})
            if content != "config":
                store: NotificationStore = request.app.state.store
                base = str(request.base_url).rstrip("/")
                members.update({
                    "ietf-yang-library:yang-library": yang_library(s),
                    "ietf-yang-library:modules-state": modules_state(s),
                    "ietf-restconf-monitoring:restconf-state": restconf_state(store, base),
                })
            body: dict[str, Any] = {"ietf-restconf:data": members}
        else:
            assert node is not None
            value = _find(view.tree, target)
            if target.steps[-1].keys is not None:
                value = [value]
            selected = yang.filter_content(node, value, content)
            if selected is None:
                selected = _empty_of(node, value, target)
            body = {target.member(): selected}
        outcome = read_outcome(request, validator.tag, validator.modified)
        if outcome is not None:
            return outcome
        return _json(body, request, headers={
            "ETag": _etag(validator.tag), "Last-Modified": _http_date(validator.modified),
        })

    async def stream(request: Request) -> Response:
        name = request.path_params["name"]
        store: NotificationStore = request.app.state.store
        uuid = next((u for u in store.subscriptions if store.stream_name(u) == name), None)
        if uuid is None:
            raise not_found(f"no event stream {name!r}")
        accept = _header(request, "accept") or "text/event-stream"
        if "text/event-stream" not in accept and "*/*" not in accept:
            raise protocol_error(406, "invalid-value", "an event stream is text/event-stream (RFC 8040 §6.4)")
        if request.url.query:
            raise protocol_error(400, "invalid-value", "this server's streams take no query parameters")
        queue = store.listen(uuid)

        async def events() -> AsyncIterator[bytes]:
            try:
                yield b": tapi-notification stream\n\n"
                while True:
                    try:
                        event = await asyncio.wait_for(queue.get(), timeout=15)
                    except TimeoutError:
                        yield b": keep-alive\n\n"
                        continue
                    if not event:
                        return
                    message = {"ietf-restconf:notification": {
                        "eventTime": event.get("event-time-stamp"),
                        "tapi-notification:notification": event,
                    }}
                    yield f"data: {json.dumps(message)}\n\n".encode()
            finally:
                store.unlisten(uuid, queue)

        return StreamingResponse(events(), media_type="text/event-stream")

    app.add_api_route(f"{STREAM_ROOT}/{{name}}", stream, methods=["GET"], include_in_schema=False)
    return app


def _json(body: Any, request: Request, *, headers: dict[str, str] | None = None) -> Response:
    content = json.dumps(body).encode()
    if request.method == "HEAD":
        return Response(
            status_code=200, media_type=YANG_JSON,
            headers={**(headers or {}), "content-length": str(len(content))},
        )
    return Response(content=content, status_code=200, media_type=YANG_JSON, headers=headers)


def _allow(target: paths.Target) -> dict[str, str]:
    """The methods a resource supports (RFC 9110 §10.2.1), and its patch
    media type (RFC 5789 §3.1)."""
    node = target.node
    if target.is_datastore:
        return {"Allow": "GET, HEAD, OPTIONS, POST, PUT, PATCH", "Accept-Patch": YANG_JSON}
    assert node is not None
    if node.config is False or target.whole_list:
        return {"Allow": "GET, HEAD, OPTIONS"}
    methods = ["GET", "HEAD", "OPTIONS"]
    if node.kind == "container" or (node.kind == "list" and not target.whole_list):
        methods.append("POST")
    methods += ["PUT", "PATCH", "DELETE"]
    return {"Allow": ", ".join(methods), "Accept-Patch": YANG_JSON}


def _find(tree: dict[str, Any], target: paths.Target) -> Any:
    """The target's value; a list with no entries says so."""
    try:
        return paths.find(tree, target)
    except RestconfError:
        node = target.node
        if node is not None and target.whole_list and _exists(tree, target.parent()):
            raise not_found(f"{node.name} has no entries", target.instance_identifier()) from None
        raise


def _exists(tree: dict[str, Any], target: paths.Target) -> bool:
    try:
        paths.find(tree, target)
    except RestconfError:
        return False
    return True


def _empty_of(node: Node, value: Any, target: paths.Target) -> Any:
    """What a ``content`` filter leaves of the target when it selects nothing
    below it: the target itself, with its keys (RFC 8040 §4.8.1)."""
    if target.steps[-1].keys is not None and node.kind == "list":
        entry = value[0] if isinstance(value, list) and value else {}
        return [{k: entry[k] for k in node.keys if k in entry}]
    if node.kind == "list":
        return []
    return {}


def _created_target(s: Schema, target: paths.Target, body: Any) -> paths.Target:
    """The resource a POST created: the target's child its body names."""
    member = next(iter(body))
    parent = target.node or s.root
    child = parent.child(member) if parent.kind != "root" else s.root.children.get(member)
    assert child is not None
    keys: tuple[Any, ...] | None = None
    value = body[member]
    if child.kind == "list":
        entry = value[0]
        keys = tuple(entry[k] for k in child.keys)
    elif child.kind == "leaf-list":
        keys = (value[0],)
    return paths.Target((*target.steps, paths.Step(child, keys)))


async def _poll(datastore: Datastore, store: NotificationStore, interval: float) -> None:
    """Read the twin every ``interval`` seconds while a subscription is
    active, and raise the notifications the differences call for."""
    while True:
        try:
            if store.active:
                view = await datastore.view(fresh=True)
                store.observe(view.tree["tapi-common:context"])
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - the poller outlives a twin outage
            log.warning("notification poll failed: %s", exc)
        await asyncio.sleep(interval)

