"""Core flow against a real hub: sessions, send, deliver, reply, wait."""

import json
import threading
import urllib.error
import urllib.request

import pytest

from fleetmesh import config


def get(url):
    with urllib.request.urlopen(url, timeout=10) as r:
        return r.status, r.read().decode()


def test_sessions_lists_every_machine(fleet):
    giga, pi = fleet
    code, out, _ = giga.cli("sessions")
    assert code == 0
    assert "planner" in out and "rover" in out
    assert "phantom" not in out and "1 session(s) hidden" in out
    assert "Working on rover" in out
    code, out, _ = giga.cli("sessions", "--json", "--machine", "pi51")
    names = {s["name"] for s in json.loads(out)[0]["sessions"]}
    assert names == {"rover", "builder", "phantom"}


def test_send_deliver_reply_wait(fleet):
    giga, pi = fleet
    planner, rover = giga.session_ids["planner"], pi.session_ids["rover"]

    code, out, err = giga.cli("send", "--to", "pi51/rover", "--type", "query",
                              "--body", "what is the battery level?", as_session=planner)
    assert code == 0, err
    msgid = out.split()[1]
    assert "sent %s -> pi51/rover [query]" % msgid in out

    # Nothing reaches the session until pi51's agent picks the delivery up.
    assert pi.hook("UserPromptSubmit", rover) == ""
    assert pi.pump() == 1
    injected = pi.hook("UserPromptSubmit", rover)
    assert "fleet-mesh query from giga/planner" in injected
    assert "what is the battery level?" in injected
    assert "reply --to-msg %s" % msgid in injected
    assert pi.hook("UserPromptSubmit", rover) == "", "mail is injected once"
    assert "delivered" in giga.cli("status", msgid)[1] and "via mailbox" in giga.cli("status", msgid)[1]

    # The sender blocks in `wait`; the reply comes back through the hub.
    result = {}
    giga.use()
    waiter = threading.Thread(target=lambda: result.update(r=giga.cli("wait", "--reply-to", msgid,
                                                                      "--timeout", "20")))
    waiter.start()
    import time
    time.sleep(1.0)
    cfg = pi.cfg  # reply as pi51 without re-pointing the process environment
    reply = config.request(cfg, "POST", "/api/messages/%s/reply" % msgid,
                           {"body": "87 percent", "from": {"session_id": rover, "name": "rover"}})
    waiter.join(timeout=25)
    code, out, err = result["r"]
    assert code == 0, err
    assert "fleet-mesh response from pi51/rover" in out and "87 percent" in out

    # It was read by `wait`, so it is not also injected into the asking session.
    assert giga.pump() == 0
    assert giga.hook("UserPromptSubmit", planner) == ""
    assert "answered" in giga.cli("status", msgid)[1]
    assert reply["to"]["machine"] == "giga"


def test_reply_without_waiter_is_injected(fleet):
    giga, pi = fleet
    planner, rover = giga.session_ids["planner"], pi.session_ids["rover"]
    _, out, _ = giga.cli("send", "--to", "pi51/rover", "--body", "fyi: deploy at 5", as_session=planner)
    msgid = out.split()[1]
    pi.pump()
    code, out, err = pi.cli("reply", "--to-msg", msgid, "--body", "noted", as_session=rover)
    assert code == 0, err
    assert giga.pump() == 1
    injected = giga.hook("UserPromptSubmit", planner)
    assert "fleet-mesh response from pi51/rover" in injected and "noted" in injected
    assert "in reply to %s" % msgid in injected


def test_ambiguous_and_missing_targets_are_refused(fleet):
    giga, pi = fleet
    code, _, err = giga.cli("send", "--to", "builder", "--body", "x", as_session=giga.session_ids["planner"])
    assert code == 2 and "ambiguous" in err
    assert "giga/builder" in err and "pi51/builder" in err
    code, out, _ = giga.cli("send", "--to", "pi51/builder", "--body", "x",
                            as_session=giga.session_ids["planner"])
    assert code == 0 and "pi51/builder" in out
    code, _, err = giga.cli("send", "--to", "pi51/nobody", "--body", "x")
    assert code == 2 and "no running session matches" in err
    code, _, err = giga.cli("send", "--to", "mars/rover", "--body", "x")
    assert code == 2 and "no machine named" in err
    code, _, err = giga.cli("send", "--to", "giga/planner", "--body", "x",
                            as_session=giga.session_ids["planner"])
    assert code == 2 and "sending session itself" in err


def test_session_that_died_fails_delivery(fleet):
    giga, pi = fleet
    _, out, _ = giga.cli("send", "--to", "pi51/rover", "--type", "query", "--body", "still there?",
                         as_session=giga.session_ids["planner"])
    msgid = out.split()[1]
    for f in (pi.home / "sessions").glob("*.json"):
        f.unlink()
    assert pi.pump() == 1
    status = giga.cli("status", msgid)[1]
    assert "failed" in status and "no longer running" in status
    code, _, err = giga.cli("wait", "--reply-to", msgid, "--timeout", "5")
    assert code == 1 and "not delivered" in err


def test_queued_until_agent_polls_and_no_transport(tmp_path, hub, fleet):
    from conftest import Machine
    giga, pi = fleet
    bare = Machine(tmp_path, hub, "bare", mailbox=False)   # no hooks installed, no ccmsg
    bare.add_session("lonely")
    bare.report()
    _, out, _ = giga.cli("send", "--to", "bare/lonely", "--body", "hello",
                         as_session=giga.session_ids["planner"])
    msgid = out.split()[1]
    assert "queued" in giga.cli("status", msgid)[1]
    assert bare.pump() == 1
    status = giga.cli("status", msgid)[1]
    assert "failed" in status and "no delivery transport" in status


def test_session_start_hook_announces_the_machine(fleet):
    giga, _ = fleet
    text = giga.hook("SessionStart", giga.session_ids["planner"])
    assert "This machine is `giga`" in text


def test_auth_and_port_separation(fleet, hub):
    giga, _ = fleet
    with pytest.raises(config.HubError) as e:
        config.request(dict(giga.cfg, token="wrong"), "GET", "/api/sessions")
    assert e.value.status == 401
    with pytest.raises(config.HubError) as e:
        config.request(giga.cfg, "POST", "/api/enroll", {"name": "evil", "enroll_token": "nope"}, auth=False)
    assert e.value.status == 403

    # The dashboard is served only on the dashboard port...
    status, body = get(hub.dash_url + "/")
    assert status == 200 and "Fleet" in body
    data = json.loads(get(hub.dash_url + "/dash/data")[1])
    assert {m["name"] for m in data["machines"]} == {"giga", "pi51"}
    for path in ("/", "/dash/data"):
        with pytest.raises(urllib.error.HTTPError) as e:
            get(hub.url + path)
        assert e.value.code == 404
    # ...and the API is not reachable through it, even with a valid token.
    req = urllib.request.Request(hub.dash_url + "/api/sessions",
                                 headers={"Authorization": "Bearer " + giga.cfg["token"]})
    with pytest.raises(urllib.error.HTTPError) as e:
        urllib.request.urlopen(req, timeout=10)
    assert e.value.code == 404


def test_plain_http_refused_off_localhost():
    with pytest.raises(config.HubError) as e:
        config.request({"hub": "http://192.0.2.10:8640", "token": "t"}, "GET", "/api/sessions")
    assert "refusing plain http" in str(e.value)


def test_install_hooks_is_idempotent_and_removable(fleet):
    giga, _ = fleet
    giga.cli("install-hooks")
    settings = json.loads((giga.home / "settings.json").read_text())
    assert len(settings["hooks"]["UserPromptSubmit"]) == 1
    giga.cli("install-hooks", "--remove")
    settings = json.loads((giga.home / "settings.json").read_text())
    assert "UserPromptSubmit" not in settings.get("hooks", {})
