"""Extension points shared by the agent and the feature modules.

A feature module (inventory, sync, spawn) registers the RPC methods the hub may
call on this machine with `@rpc("name")`, and may add a callable to
REPORT_EXTRAS whose dict is merged into each report the agent sends the hub.
"""

from __future__ import annotations

METHODS = {}
REPORT_EXTRAS = []


class CommandError(Exception):
    """A refusal or failure to report back to the hub as-is."""


def rpc(name: str):
    def register(fn):
        METHODS[name] = fn
        return fn
    return register
