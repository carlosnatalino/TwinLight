"""Run the adapter: ``python -m tapi213``, HTTP or HTTPS as its settings say.

Without the ``ADAPTER_TLS_*`` settings this is the uvicorn command line it
has always been, ``UVICORN_*`` variables included. With them, uvicorn gets
the TLS context and the protocol class that its command line has no options
for. ``ADAPTER_HOST`` and ``ADAPTER_PORT`` are the address it listens on.
"""

from __future__ import annotations

import os
import sys
from typing import Any

import uvicorn

from tapi213.app import Settings, create_app
from tapi213.tls import (
    CertToName,
    SettingsError,
    TlsSettings,
    client_certificate_protocol,
    server_context,
)


def https_options(settings: Settings, tls: TlsSettings) -> dict[str, Any]:
    """What ``uvicorn.run`` needs to serve HTTPS. Reads every file, so one
    that is wrong raises ``SettingsError`` before anything listens."""
    context = server_context(tls)
    options: dict[str, Any] = {
        "app": create_app(settings),
        "ssl_context_factory": lambda _config, _default: context,
        "proxy_headers": True,
        "server_header": False,
    }
    if tls.client_ca_file is not None:
        trusted = context.get_ca_certs(binary_form=True)
        options["http"] = client_certificate_protocol(CertToName(tls.cert_to_name, trusted))
    return options


def main() -> None:
    host, port = os.getenv("ADAPTER_HOST", "127.0.0.1"), os.getenv("ADAPTER_PORT", "8213")
    try:
        settings = Settings.from_env()
        options = https_options(settings, settings.tls) if settings.tls is not None else None
    except SettingsError as exc:
        sys.exit(f"ERROR:    tapi213: {exc}")
    if options is None:
        uvicorn.main([
            "tapi213.app:create_app", "--factory", "--host", host, "--port", port,
            "--proxy-headers", "--no-server-header",
        ])
    else:
        uvicorn.run(host=host, port=int(port), **options)


if __name__ == "__main__":
    main()
