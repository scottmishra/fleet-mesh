"""Run the hub locally for development: no TLS, localhost only, data in ./data.

    python hub/dev.py      # API http://127.0.0.1:8640, dashboard http://127.0.0.1:8641

The enrol token is the literal string "dev". Never use this entry point on a
machine other agents can reach.
"""

import asyncio
import os
from pathlib import Path

os.environ.setdefault("FLEETMESH_DATA", str(Path(__file__).resolve().parent.parent / "data"))
os.environ.setdefault("FLEETMESH_TLS", "0")
os.environ.setdefault("FLEETMESH_API_HOST", "127.0.0.1")
os.environ.setdefault("FLEETMESH_DASH_HOST", "127.0.0.1")
os.environ.setdefault("FLEETMESH_ENROLL_TOKEN", "dev")

import app  # noqa: E402

asyncio.run(app.serve())
