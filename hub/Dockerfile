# fleet-mesh hub. Build context is this directory (hub/).
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    FLEETMESH_DATA=/data \
    # Inside the container "localhost only" would mean "this container only":
    # the Teleport sidecar and the published 127.0.0.1 port both arrive over the
    # container's network interface. Who can reach the dashboard is decided by
    # the port mapping in deploy/compose.hub.yaml, not by this bind address.
    FLEETMESH_DASH_HOST=0.0.0.0

WORKDIR /app

# Dependencies first, so editing the code does not reinstall them.
COPY requirements.txt .
RUN pip install --no-cache-dir --root-user-action=ignore -r requirements.txt

COPY . .

# Unprivileged: the hub only listens on high ports and writes to /data. The
# directory is created and chowned before VOLUME so a fresh named volume
# inherits the ownership (Docker copies it from the image on first mount).
RUN useradd --uid 10001 --no-create-home --home-dir /app --shell /usr/sbin/nologin fleetmesh \
    && mkdir -p /data \
    && chown fleetmesh:fleetmesh /data
USER fleetmesh
VOLUME /data

EXPOSE 8640 8641

# python:3.12-slim has no curl. /healthz is answered on the dashboard listener
# over plain HTTP, so the check needs neither a token nor the TLS fingerprint.
HEALTHCHECK --interval=15s --timeout=5s --start-period=20s --start-interval=2s --retries=3 \
    CMD ["python", "-c", "import sys, urllib.request; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8641/healthz', timeout=3).status == 200 else 1)"]

CMD ["python", "main.py"]
