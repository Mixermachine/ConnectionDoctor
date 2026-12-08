"""The agent CLI's contract: exit codes, ASCII output, and refusals that are not failures.

A scheduler reads the exit code, so `2` (refused: closed/denied/not enrolled) and `3` (failed:
unreachable/sender died) must never be confused -- one means "an operator has not opened a window",
the other means "something is broken".
"""

from __future__ import annotations

import json

import pytest

from client.connectiondoctor_agent import cli
from client.connectiondoctor_agent.agent import AgentRun
from client.connectiondoctor_agent.verdict import AgentState


def test_list_and_parse_shape() -> None:
    parser = cli.build_parser()
    args = parser.parse_args(["run", "--server", "https://x", "--duration", "60",
                              "--mode", "audio", "--families", "v4"])
    assert args.duration == 60
    assert args.mode == ["audio"]


def test_enrol_without_a_token_is_refused_not_failed(capsys) -> None:
    code = cli.main(["enroll", "--server", "https://x", "--token", ""])
    assert code == cli.EXIT_REFUSED
    assert "token is required" in capsys.readouterr().out


def test_run_without_enrolment_is_refused_and_says_not_enrolled(tmp_path, monkeypatch,
                                                               capsys) -> None:
    from client.connectiondoctor_agent.credentials import CredentialError

    def no_token(*a, **k):
        raise CredentialError("not enrolled: no token")

    monkeypatch.setattr(cli, "load_token", no_token)
    code = cli.main(["run", "--server", "https://x", "--duration", "1",
                     "--state", str(tmp_path / "s.json")])
    assert code == cli.EXIT_REFUSED
    assert "NOT ENROLLED" in capsys.readouterr().out


@pytest.mark.parametrize("outcome,expected", [
    ("CLOSED", cli.EXIT_REFUSED),
    ("DENIED", cli.EXIT_REFUSED),
    ("ERROR", cli.EXIT_FAILED),
    ("STOPPED", cli.EXIT_OK),
])
def test_exit_codes_separate_refusal_from_failure(outcome, expected, tmp_path, monkeypatch,
                                                  capsys) -> None:
    monkeypatch.setattr(cli, "load_token", lambda **k: ("laptop", "tok"))

    class FakeAgent:
        def __init__(self, **kwargs) -> None:
            pass

        def run(self, *, modes, duration_s):
            return AgentRun(final=AgentState(state=outcome, notes=["detail"]), outcome=outcome)

        def publish(self, state=None):
            return state

    monkeypatch.setattr(cli, "Agent", FakeAgent)
    code = cli.main(["run", "--server", "https://x", "--duration", "1",
                     "--state", str(tmp_path / "s.json"),
                     "--verdict", str(tmp_path / "v.md"),
                     "--ledger", str(tmp_path / "l.jsonl")])
    assert code == expected


def test_status_reads_a_state_file(tmp_path, capsys) -> None:
    path = tmp_path / "state.json"
    path.write_text(json.dumps({"state": "CLOSED", "raw_state": "CLOSED", "age_s": 1.0,
                                "stale": False, "verdict": "", "layers": []}))
    assert cli.main(["status", "--state", str(path)]) == cli.EXIT_OK
    out = capsys.readouterr().out
    assert "state: CLOSED" in out


def test_status_flags_stale_explicitly(tmp_path, capsys) -> None:
    path = tmp_path / "state.json"
    path.write_text(json.dumps({"state": "STALE", "raw_state": "OK", "age_s": 9.0,
                                "stale": True, "verdict": "", "layers": []}))
    cli.main(["status", "--state", str(path)])
    out = capsys.readouterr().out
    assert "not a network reading" in out


def test_status_without_a_file_fails_clearly(tmp_path, capsys) -> None:
    assert cli.main(["status", "--state", str(tmp_path / "nope.json")]) == cli.EXIT_FAILED
    assert "no state file" in capsys.readouterr().out


def test_output_is_ascii_only(tmp_path, capsys) -> None:
    path = tmp_path / "state.json"
    path.write_text(json.dumps({"state": "OK", "raw_state": "OK", "age_s": 0.0, "stale": False,
                                "verdict": "A:path B:n/a", "layers": []}))
    cli.main(["status", "--state", str(path)])
    capsys.readouterr().out.encode("ascii")


def test_no_echo_becomes_a_request_field_not_a_local_override() -> None:
    """`--no-echo` must reach the server in the request, so the granted plan says `none`."""
    parser = cli.build_parser()
    args = parser.parse_args(["run", "--server", "https://x", "--no-echo"])
    modes = cli._modes_from(args)
    assert modes[0]["echo_policy"] == "none"
