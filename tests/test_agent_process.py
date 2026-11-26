"""The agent as a real process: comes online, delivers, answers an RPC."""


def test_real_agent_delivers(fleet):
    giga, pi = fleet
    pi.start_agent()
    _, out, _ = giga.cli("send", "--to", "pi51/rover", "--body", "ping from the planner",
                         as_session=giga.session_ids["planner"])
    msgid = out.split()[1]
    import time
    deadline = time.time() + 10
    while time.time() < deadline and "delivered" not in giga.cli("status", msgid)[1]:
        time.sleep(0.2)
    assert "delivered" in giga.cli("status", msgid)[1]
    assert "ping from the planner" in pi.hook("UserPromptSubmit", pi.session_ids["rover"])
