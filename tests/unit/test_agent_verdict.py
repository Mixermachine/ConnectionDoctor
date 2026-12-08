"""The verdict file is what a user believes at 2am, so its honesty rules are tested, not assumed.

The dangerous state is `STALE`: an agent that has stopped updating keeps displaying its last good
reading, and during a stall the last good reading is exactly what a user wants to believe.
"""

from __future__ import annotations

import json

import pytest

from client.connectiondoctor_agent.verdict import (
    NON_NETWORK_STATES,
    STALE_AFTER_S,
    AgentState,
    Layer,
    read_state,
    render_markdown,
    write_state,
)


def test_an_unknown_state_is_refused() -> None:
    with pytest.raises(ValueError):
        AgentState(state="PROBABLY_FINE")


def test_a_fresh_state_is_not_stale() -> None:
    state = AgentState(state="OK", updated_epoch=1000.0)
    assert state.is_stale(now=1002.0) is False
    assert state.displayed_state(now=1002.0) == "OK"


def test_an_old_state_displays_as_stale_not_as_its_last_reading() -> None:
    """A frozen agent must not keep asserting a healthy state."""
    state = AgentState(state="OK", updated_epoch=1000.0)
    assert state.is_stale(now=1000.0 + STALE_AFTER_S + 0.1) is True
    assert state.displayed_state(now=1006.0) == "STALE"
    assert state.as_dict(now=1006.0)["raw_state"] == "OK", "the last reading is kept for context"


def test_a_stopped_agent_is_not_stale() -> None:
    """A deliberate stop is not a fault, and must not look like one."""
    state = AgentState(state="STOPPED", updated_epoch=1000.0)
    assert state.is_stale(now=9999.0) is False


def test_the_markdown_leads_with_stale_and_says_it_is_not_a_reading() -> None:
    state = AgentState(state="OK", updated_epoch=1000.0, label="laptop")
    text = render_markdown(state, now=1010.0)
    assert text.splitlines()[0].startswith("# ConnectionDoctor - STALE")
    assert "not a network reading" in text
    assert "must not be read as current" in text


# ---------------------------------------------------------------------------------------
# States that are not network findings
# ---------------------------------------------------------------------------------------

@pytest.mark.parametrize("state_name", sorted(NON_NETWORK_STATES))
def test_admission_and_credential_states_are_labelled_as_such(state_name: str) -> None:
    state = AgentState(state=state_name, updated_epoch=1000.0)
    text = render_markdown(state, now=1000.5)
    assert "not about the network" in text
    assert "connectivity fault" in text
    assert state.is_network_finding is False


def test_a_closed_server_looks_like_a_closed_server() -> None:
    text = render_markdown(AgentState(state="CLOSED"), now=1000.5)
    assert "CLOSED" in text


def test_a_revoked_device_says_revoked_and_never_cannot_connect() -> None:
    text = render_markdown(AgentState(state="DEVICE REVOKED"), now=1000.5).lower()
    assert "revoked" in text
    assert "cannot connect" not in text


def test_a_stall_is_a_network_finding_and_a_closed_server_is_not() -> None:
    assert AgentState(state="STALL").is_network_finding is True
    assert AgentState(state="CLOSED").is_network_finding is False


# ---------------------------------------------------------------------------------------
# Files
# ---------------------------------------------------------------------------------------

def test_state_is_written_atomically_and_reads_back(tmp_path) -> None:
    path = tmp_path / "state.json"
    write_state(path, AgentState(state="OK", label="laptop", updated_epoch=1000.0), now=1000.0)
    payload = read_state(path)
    assert payload is not None
    assert payload["label"] == "laptop"
    assert payload["state"] == "OK"
    assert not list(tmp_path.glob("*.tmp")), "a reader must never see a half-written file"


def test_a_truncated_state_file_reads_as_none_rather_than_crashing(tmp_path) -> None:
    path = tmp_path / "state.json"
    path.write_text('{"state": "O')
    assert read_state(path) is None


def test_the_state_carries_per_layer_age(tmp_path) -> None:
    """One fresh layer must not make a stale layer look current."""
    state = AgentState(
        state="DEGRADED",
        layers=[Layer(name="server", state="ok", age_s=0.2),
                Layer(name="ws", state="timeout", age_s=42.0)],
        updated_epoch=1000.0,
    )
    payload = state.as_dict(now=1000.0)
    ages = {layer["name"]: layer["age_s"] for layer in payload["layers"]}
    assert ages["ws"] == 42.0


def test_provisional_is_visible_in_the_verdict_file() -> None:
    state = AgentState(
        state="STALL",
        verdict="A:path B:beyond-gateway C:family-common up:silent down:unobserved mode:hard-down",
        provisional=True,
        updated_epoch=1000.0,
    )
    text = render_markdown(state, now=1000.2)
    assert "mode:hard-down" in text
    assert "provisional" in text
    assert "loss" not in text.lower()


def test_the_payload_serialises() -> None:
    payload = AgentState(state="OK").as_dict(now=1000.0)
    json.dumps(payload)
    for key in ("state", "raw_state", "stale", "age_s", "updated_epoch", "layers", "verdict"):
        assert key in payload


def test_the_verdict_file_is_ascii_only() -> None:
    """It gets pasted into tickets and printed on consoles that are not UTF-8.

    An em dash in generated output crashed a Windows terminal earlier in this project; a file that
    cannot be printed is a file that cannot be sent to an ISP.
    """
    state = AgentState(state="STALL", label="laptop", verdict="A:path B:beyond-gateway",
                       layers=[Layer("echo", "silent", 0.1)], updated_epoch=1000.0)
    text = render_markdown(state, now=1000.2)
    text.encode("ascii")  # raises if anything non-ASCII slipped in
