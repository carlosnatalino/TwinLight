"""The adapter's one client of the twin.

The twin is read through its public T-API v2.6.0 RESTCONF datastore, found
from its host-meta (RFC 6415, RFC 8040 §3.1) like any RESTCONF client
finds a server. Two things T-API v2.6.0 does not publish are read besides:

* ``/internal/services/{uuid}``, the route a lightpath was admitted on, which
  v2.1.3's ``connection`` objects need;
* from ``/transparent/data``, what the width of a media channel follows from
  (``TwinClient.media_channel_widths``), read for a write that asks for a
  width and leaves the band to the twin.

Every write is one ``PUT`` of the twin's ``tapi-common:context`` with
``If-Match``: the twin applies it all or nothing and keeps each entry sent
back unchanged as it is, so a v2.1.3 edit that turns into several twin
services (a bidirectional service is two lightpaths) is atomic, and an edit
racing another client's is retried on a fresh read rather than lost.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

import httpx

from tapi213.photonic import FORMAT_TO_MT

log = logging.getLogger("tapi213.twin")

YANG_JSON = "application/yang-data+json"
CONTEXT = "tapi-common:context"


class TwinUnavailableError(RuntimeError):
    """The twin could not be reached, or answered with a 5xx or a body the
    adapter cannot read: the adapter is a gateway, so its client gets 502."""


class TwinAuthError(RuntimeError):
    """The twin refused the adapter's credentials (401 or 403). Also a 502
    to the adapter's client, whose own credentials are not the issue."""


class TwinRefusedError(RuntimeError):
    """The twin refused a write with a 4xx RESTCONF error (other than 401,
    403 and 412): the request is wrong, or the network cannot carry it."""

    def __init__(self, status: int, errors: list[dict[str, Any]], text: str) -> None:
        self.status = status
        self.errors = errors
        first = errors[0] if errors else {}
        self.tag = str(first.get("error-tag") or "operation-failed")
        self.app_tag = first.get("error-app-tag")
        message = "; ".join(str(e.get("error-message", "")) for e in errors if e.get("error-message"))
        super().__init__(message or text or f"HTTP {status}")


class TwinConflictError(RuntimeError):
    """The twin's datastore changed between the adapter's read and its write
    (412): the edit is applied again to a fresh read."""


@dataclass
class Snapshot:
    """One read of the twin: its context (``content=all``) and the routes of
    its admitted lightpaths."""

    context: dict[str, Any]
    etag: str | None
    routes: dict[str, list[dict[str, Any]] | None] = field(default_factory=dict)
    taken: float = field(default_factory=time.monotonic)


def parse_host_meta(xrd: str) -> str:
    """The path of the ``restconf`` link of an RFC 6415 host-meta, or ""."""
    for link in ET.fromstring(xrd).iter("{http://docs.oasis-open.org/ns/xri/xrd-1.0}Link"):
        if link.get("rel") == "restconf":
            href = link.get("href", "")
            return (urlsplit(href).path if urlsplit(href).scheme else href).rstrip("/")
    return ""


def _errors(response: httpx.Response) -> list[dict[str, Any]]:
    try:
        body = response.json()
    except ValueError:
        return []
    errors = (body.get("ietf-restconf:errors") or {}).get("error") if isinstance(body, dict) else None
    if isinstance(errors, dict):
        errors = [errors]
    if not errors and isinstance(body, dict) and "detail" in body:
        return [{"error-message": str(body["detail"])}]
    return [e for e in errors or [] if isinstance(e, dict)]


class TwinClient:
    """Reads and writes the twin; caches one snapshot for ``cache_seconds``."""

    def __init__(
        self,
        base_url: str,
        token: str | None = None,
        *,
        timeout: float = 120.0,
        cache_seconds: float = 1.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.token_configured = token is not None
        self.cache_seconds = cache_seconds
        self._client = httpx.AsyncClient(
            base_url=self.base_url,
            timeout=timeout,
            headers={
                "Accept": YANG_JSON,
                **({"Authorization": f"Bearer {token}"} if token else {}),
            },
            transport=transport,
        )
        self._data_root: str | None = None
        self._snapshot: Snapshot | None = None
        self._snapshot_lock = asyncio.Lock()
        # Routes by (service uuid, the service entry they were read for): a
        # route changes only when its lightpath is re-admitted, which changes
        # the entry.
        self._routes: dict[tuple[str, str], list[dict[str, Any]] | None] = {}
        self.last_problem: str | None = None

    async def aclose(self) -> None:
        await self._client.aclose()

    # -- transport -------------------------------------------------------------

    async def _request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        try:
            response = await self._client.request(method, path, **kwargs)
        except httpx.HTTPError as exc:
            self.last_problem = f"{method} {path}: {exc or type(exc).__name__}"
            raise TwinUnavailableError(self.last_problem) from exc
        if response.status_code in (401, 403) and not path.endswith("/health"):
            self.last_problem = (
                f"the twin refused the adapter's credentials (HTTP {response.status_code}): "
                + ("the token in TWINLIGHT_API_TOKEN is not one of the twin's"
                   if self.token_configured else "set TWINLIGHT_API_TOKEN for the adapter")
            )
            raise TwinAuthError(self.last_problem)
        if response.status_code >= 500:
            self.last_problem = f"{method} {path}: HTTP {response.status_code}"
            raise TwinUnavailableError(self.last_problem)
        self.last_problem = None
        return response

    async def data_root(self) -> str:
        """The twin's ``{+restconf}/data``, from its host-meta."""
        if self._data_root is None:
            response = await self._request("GET", "/.well-known/host-meta")
            if response.status_code == 404:
                root = ""
            elif response.status_code >= 400:
                raise TwinUnavailableError(f"GET /.well-known/host-meta: HTTP {response.status_code}")
            else:
                try:
                    root = parse_host_meta(response.text)
                except ET.ParseError as exc:
                    raise TwinUnavailableError(f"the twin's host-meta does not parse: {exc}") from exc
            self._data_root = f"{root}/data"
            log.info("twin RESTCONF data resource: %s%s", self.base_url, self._data_root)
        return self._data_root

    async def health(self) -> dict[str, Any]:
        response = await self._request("GET", "/health")
        if response.status_code >= 400:
            raise TwinUnavailableError(f"GET /health: HTTP {response.status_code}")
        return dict(response.json())

    # -- reads -----------------------------------------------------------------

    async def get_context(self, *, config_only: bool = False) -> tuple[dict[str, Any], str | None]:
        """The twin's ``tapi-common:context`` and its entity-tag."""
        path = f"{await self.data_root()}/{CONTEXT}"
        params = {"content": "config"} if config_only else None
        response = await self._request("GET", path, params=params)
        if response.status_code >= 400:
            raise TwinUnavailableError(f"GET {path}: HTTP {response.status_code}")
        try:
            body = response.json()
            context = body[CONTEXT]
        except (ValueError, KeyError, TypeError) as exc:
            raise TwinUnavailableError(f"GET {path}: not a tapi-common:context body") from exc
        if not isinstance(context, dict):
            raise TwinUnavailableError(f"GET {path}: tapi-common:context is not an object")
        return context, response.headers.get("etag")

    async def route(self, service_uuid: str, entry: dict[str, Any]) -> list[dict[str, Any]] | None:
        """The hops of a lightpath's admitted route, or None if it has none
        (``/internal/services/{uuid}``)."""
        key = (service_uuid, json.dumps(entry, sort_keys=True))
        if key in self._routes:
            return self._routes[key]
        response = await self._request("GET", f"/internal/services/{service_uuid}")
        if response.status_code == 404:
            hops = None
        elif response.status_code >= 400:
            raise TwinUnavailableError(
                f"GET /internal/services/{service_uuid}: HTTP {response.status_code}"
            )
        else:
            hops = response.json().get("hops") or None
        for old in [k for k in self._routes if k[0] == service_uuid]:
            del self._routes[old]
        self._routes[key] = hops
        return hops

    async def media_channel_widths(self) -> dict[str, int] | None:
        """The width in Hz of the media channel the twin gives each of its
        formats (by their v2.6.0 identities), or None if it does not report
        what that follows from.

        The twin rounds a format's channel spacing up to whole slots and adds
        its guard band (``rmsa.default_guardband_slots``). Read for each write
        that needs it, as the guard band can be changed while the twin runs.
        """
        guard, slot, formats = await asyncio.gather(*(
            self._transparent(*path) for path in (
                ("Config", "rmsa", "default_guardband_slots"),
                ("Config", "spectrum", "slot_width_ghz"),
                ("ModulationList",),
            )
        ))
        try:
            slot_hz = round(slot * 1e9)
            return {
                FORMAT_TO_MT.get(name, name): (
                    max(1, math.ceil(mode["spacing_ghz"] * 1e9 / slot_hz)) + guard
                ) * slot_hz
                for name, mode in formats.items()
            } or None
        except (TypeError, AttributeError, KeyError, ZeroDivisionError):
            return None

    async def _transparent(self, *path: str) -> Any:
        """A node of the twin's transparent data tree, or None."""
        response = await self._request(
            "GET", "/transparent/data/" + "/".join(path), headers={"Accept": "application/json"},
        )
        if response.status_code >= 500:
            raise TwinUnavailableError(f"GET {response.url.path}: HTTP {response.status_code}")
        if response.status_code >= 400:
            return None
        try:
            node = response.json()["twinlight-transparent:data"]
            for name in path:
                node = node[name]
        except (ValueError, KeyError, TypeError):
            return None
        return node

    async def snapshot(self) -> Snapshot:
        """The twin's state, read again once the cached read is older than
        ``cache_seconds``."""
        async with self._snapshot_lock:
            current = self._snapshot
            if current is not None and time.monotonic() - current.taken < self.cache_seconds:
                return current
            context, etag = await self.get_context()
            services = (context.get("tapi-connectivity:connectivity-context") or {}).get(
                "connectivity-service", [],
            )
            routes: dict[str, list[dict[str, Any]] | None] = {}
            routed = [s for s in services if isinstance(s, dict) and "uuid" in s]
            found = await asyncio.gather(*(self.route(s["uuid"], _routing_key(s)) for s in routed))
            for service, hops in zip(routed, found, strict=True):
                routes[service["uuid"]] = hops
            live = {s["uuid"] for s in routed}
            for old in [k for k in self._routes if k[0] not in live]:
                del self._routes[old]
            self._snapshot = Snapshot(context, etag, routes)
            return self._snapshot

    def invalidate(self) -> None:
        self._snapshot = None

    # -- writes ----------------------------------------------------------------

    async def put_context(self, context: dict[str, Any], if_match: str | None) -> None:
        """Replace the twin's context (its configuration); see the module
        docstring."""
        path = f"{await self.data_root()}/{CONTEXT}"
        headers = {"Content-Type": YANG_JSON}
        if if_match:
            headers["If-Match"] = if_match
        response = await self._request(
            "PUT", path, content=json.dumps({CONTEXT: context}), headers=headers,
        )
        self.invalidate()
        if response.status_code == 412:
            raise TwinConflictError(f"PUT {path}: the twin's datastore changed")
        if response.status_code >= 400:
            raise TwinRefusedError(response.status_code, _errors(response), response.text)


def _routing_key(service: dict[str, Any]) -> dict[str, Any]:
    """What a lightpath's route depends on: the service without its state."""
    return {
        k: v for k, v in service.items()
        if k not in ("operational-state", "lifecycle-state", "administrative-state")
    }
