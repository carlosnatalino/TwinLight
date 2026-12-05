# TwinLight's T-API v2.1.3 adapter: a RESTCONF server (RFC 8040) for ONF
# T-API v2.1.3 clients such as ETSI TeraFlowSDN, in front of a twin that
# speaks v2.6.0. A component of its own: it reaches the twin over HTTP only,
# and runs wherever that is reachable (see ../README.md).
#
# Pure Python with no GNPy dependency, so unlike the twin's image it builds
# natively on arm64 and amd64; the platform is left unpinned.
FROM python:3.12-slim

# A long-running server that needs no privilege, and writes nothing to disk:
# the files below stay root-owned and read-only to it.
RUN useradd --create-home --shell /usr/sbin/nologin adapter

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# The package carries its compiled schema, tapi213/schema/tapi-v2.1.3.json.
COPY tapi213/ tapi213/

USER adapter
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    TWIN_BASE_URL=http://twin:8080 \
    ADAPTER_PORT=8213

EXPOSE 8213

# /health answers 200 while the adapter runs; its body says whether the twin
# is reachable ("status": "ok" or "degraded"), which the container's health
# does not depend on: a twin restart must not restart the adapter.
HEALTHCHECK --interval=10s --timeout=5s --retries=6 --start-period=10s \
    CMD python -c "import os,sys,urllib.request; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:%s/health' % os.environ['ADAPTER_PORT'], timeout=4).status == 200 else 1)"

# A factory: the settings are read from the environment when the server starts.
CMD ["sh", "-c", "exec uvicorn tapi213.app:create_app --factory --host 0.0.0.0 --port \"$ADAPTER_PORT\" --proxy-headers --no-server-header"]
