"""RESTCONF errors (RFC 8040 §7 and the ``yang-errors`` template of §8)."""

from __future__ import annotations

import json
from collections.abc import Mapping

from starlette.responses import Response

#: The media type of every RESTCONF body this adapter sends (RFC 8040 §11.3.2).
YANG_JSON = "application/yang-data+json"


class RestconfError(Exception):
    """An error a RESTCONF request earns: a status line and one ``error``.

    ``tag`` is the RFC 8040 §7 ``error-tag``; ``path`` the ``error-path``,
    an instance-identifier (RFC 7951 §6.11) naming the node in error;
    ``app_tag`` the ``error-app-tag`` RFC 7950 §15 defines for some errors
    (``instance-required``, ``too-few-elements``); ``info`` the
    ``error-info`` members RFC 6241 Appendix A gives a tag (``bad-element``
    for ``unknown-element``, say).
    """

    def __init__(
        self,
        status: int,
        tag: str,
        message: str,
        *,
        path: str | None = None,
        app_tag: str | None = None,
        info: Mapping[str, str] | None = None,
        error_type: str | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.tag = tag
        self.message = message
        self.path = path
        self.app_tag = app_tag
        self.info = dict(info) if info else None
        self.error_type = error_type or default_error_type(tag)
        self.headers = dict(headers) if headers else {}

    def body(self) -> dict[str, object]:
        error: dict[str, object] = {"error-type": self.error_type, "error-tag": self.tag}
        if self.app_tag:
            error["error-app-tag"] = self.app_tag
        if self.path:
            error["error-path"] = self.path
        error["error-message"] = self.message
        if self.info:
            error["error-info"] = self.info
        return {"ietf-restconf:errors": {"error": [error]}}

    def response(self, *, head: bool = False) -> Response:
        content = b"" if head else json.dumps(self.body()).encode()
        headers = dict(self.headers)
        if head:
            headers["content-length"] = str(len(json.dumps(self.body()).encode()))
        return Response(
            content=content, status_code=self.status, media_type=YANG_JSON, headers=headers,
        )


def default_error_type(tag: str) -> str:
    """RFC 6241 Appendix A: ``malformed-message`` is only ever ``rpc``;
    every other tag the adapter sends may be ``application``."""
    return "rpc" if tag == "malformed-message" else "application"


def protocol_error(status: int, tag: str, message: str, **kwargs: object) -> RestconfError:
    """An error in the request's protocol (its query, headers, method):
    RFC 6241's ``protocol`` layer."""
    return RestconfError(status, tag, message, error_type="protocol", **kwargs)  # type: ignore[arg-type]


def not_found(message: str, path: str | None = None) -> RestconfError:
    """RFC 8040 §7: a target resource that does not exist is ``404``
    ``invalid-value``."""
    return RestconfError(404, "invalid-value", message, path=path)


def unsupported(message: str, path: str | None = None) -> RestconfError:
    """A standard request the adapter, or the twin behind it, does not
    implement: ``501`` ``operation-not-supported`` (RFC 8040 §7)."""
    return RestconfError(501, "operation-not-supported", message, path=path)
