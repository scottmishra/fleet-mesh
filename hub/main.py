"""Entry point: `python main.py`. Kept separate from app.py so route modules
can `import app` and get the one real module, not a second copy of __main__."""

import asyncio

import app

if __name__ == "__main__":
    if app.API_PORT == app.DASH_PORT:
        raise SystemExit("FLEETMESH_API_PORT and FLEETMESH_DASH_PORT must differ")
    asyncio.run(app.serve())
