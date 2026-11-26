"""The machine agent: report local sessions to the hub, run what it sends back.

Outbound only. One thread reports this machine's sessions every few seconds;
the main loop long-polls the hub for commands (deliver a message, answer an
RPC) and posts each result. Nothing listens on this machine.
"""

from __future__ import annotations

import sys
import threading
import time

from . import VERSION, config, rpcs, sessions, transports
from .rpcs import METHODS, CommandError, rpc

REPORT_EVERY_S = 15
POLL_WAIT_S = 25


def log(text: str) -> None:
    # Under pythonw (the Windows scheduled task) there is no stderr at all.
    if sys.stderr is None:
        return
    try:
        sys.stderr.write("%s fleet-mesh agent: %s\n" % (time.strftime("%H:%M:%S"), text))
        sys.stderr.flush()
    except (OSError, ValueError):
        pass


def deliver(message: dict) -> dict:
    if not config.policy()["allow_messages"]:
        raise CommandError("this machine's policy does not accept fleet messages")
    session = sessions.find_live(message.get("to_session") or "")
    if session is None:
        raise CommandError("session is no longer running")
    drivers = transports.enabled()
    if not drivers:
        raise CommandError(
            "no delivery transport is enabled on this machine "
            "(install ccmsg, or run `fleet install-hooks`)"
        )
    try:
        drivers[0].deliver(session, message)
    except ValueError as exc:
        raise CommandError("refused: %s" % exc)
    return {"transport": drivers[0].name}


@rpc("ping")
def _ping(params: dict) -> dict:
    return {"pong": True, "version": VERSION}


def handle(cmd: dict) -> dict:
    try:
        if cmd.get("kind") == "deliver":
            return {"ok": True, "result": deliver(cmd.get("message") or {})}
        if cmd.get("kind") == "rpc":
            fn = METHODS.get(cmd.get("method"))
            if fn is None:
                raise CommandError("this agent does not support %r" % cmd.get("method"))
            return {"ok": True, "result": fn(cmd.get("params") or {})}
        raise CommandError("unknown command kind %r" % cmd.get("kind"))
    except CommandError as exc:
        return {"ok": False, "error": str(exc)}
    except Exception as exc:  # never let one command take the agent down
        return {"ok": False, "error": "%s: %s" % (type(exc).__name__, exc)}


class Agent:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.stop = threading.Event()

    def report_once(self) -> None:
        payload = {
            "version": VERSION,
            "platform": sys.platform,
            "transports": [d.name for d in transports.enabled()],
            "policy": {k: v for k, v in config.policy().items() if k.startswith("allow_")},
            "sessions": sessions.snapshot(),
        }
        for extra in rpcs.REPORT_EXTRAS:
            try:
                payload.update(extra() or {})
            except Exception as exc:
                log("report extra failed: %s" % exc)
        config.request(self.cfg, "POST", "/api/agent/report", payload, timeout=20)

    def _report_loop(self) -> None:
        failing = False
        while not self.stop.is_set():
            try:
                self.report_once()
                if failing:
                    log("hub reachable again")
                failing = False
            except Exception as exc:
                if not failing:
                    log("report failed: %s" % exc)
                failing = True
            self.stop.wait(REPORT_EVERY_S)

    def poll_once(self) -> int:
        reply = config.request(self.cfg, "POST", "/api/agent/poll", {"wait": POLL_WAIT_S},
                               timeout=POLL_WAIT_S + 15)
        commands = (reply or {}).get("commands") or []
        for cmd in commands:
            result = handle(cmd)
            result["id"] = cmd.get("id")
            config.request(self.cfg, "POST", "/api/agent/result", result, timeout=20)
        return len(commands)

    def run(self) -> None:
        log("machine %s -> hub %s" % (self.cfg.get("machine"), self.cfg.get("hub")))
        threading.Thread(target=self._report_loop, name="report", daemon=True).start()
        backoff = 2
        while not self.stop.is_set():
            try:
                self.poll_once()
                backoff = 2
            except config.HubError as exc:
                log("poll failed: %s" % exc)
                if exc.status == 401:
                    log("the hub rejected this machine's token; re-run `fleet enroll` if this persists")
                self.stop.wait(backoff)
                backoff = min(backoff * 2, 60)
            except Exception as exc:
                log("poll failed: %s: %s" % (type(exc).__name__, exc))
                self.stop.wait(backoff)
                backoff = min(backoff * 2, 60)


# Feature modules register their RPC methods (and report extras) on import.
from . import inventory, spawn, sync  # noqa: E402,F401
