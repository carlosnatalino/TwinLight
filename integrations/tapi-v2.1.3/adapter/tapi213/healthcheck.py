"""The container's healthcheck: ``python -m tapi213.healthcheck`` succeeds
when the adapter answers ``/health``, over HTTP or HTTPS as it is set up."""

from __future__ import annotations

import os
import ssl
import sys
import urllib.request


def main() -> None:
    https = bool(os.getenv("ADAPTER_TLS_CERT_FILE", "").strip())
    # It asks its own loopback whether a server answers, sends no credentials
    # and acts on nothing it reads, so the certificate (which need not name
    # 127.0.0.1) is not verified.
    context = ssl._create_unverified_context() if https else None
    url = f"{'https' if https else 'http'}://127.0.0.1:{os.getenv('ADAPTER_PORT', '8213')}/health"
    with urllib.request.urlopen(url, timeout=4, context=context) as response:
        sys.exit(0 if response.status == 200 else 1)


if __name__ == "__main__":
    main()
