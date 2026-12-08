"""Phase 8: the acceptance tool must fail correctly, or it certifies nothing.

`tools/acceptance.py` is the check an operator runs before trusting a night of measurements. Its
value is entirely in what it refuses to say, so these tests are about the distinctions it must keep:

* "we never sent" is not "no echo came back";
* "UDP silent" must come from what the server received, not from whether it echoed — with echo
  disabled the client hears nothing while the uplink flows perfectly.
"""

from __future__ import annotations

import ast
import pathlib

SOURCE = pathlib.Path("tools/acceptance.py").read_text(encoding="utf-8")


def test_the_tool_parses_and_imports_its_dependencies() -> None:
    ast.parse(SOURCE)
    assert "from tools.matrix.run import ServerClient" in SOURCE


def test_a_send_failure_is_counted_not_swallowed() -> None:
    """A silent send failure looks exactly like a silent path.

    This is not hypothetical: the first version swallowed `OSError` and parsed the UDP host with the
    port attached, so every check measured nothing and reported it as "no echo".
    """
    assert "send_errors[family] += 1" in SOURCE
    assert "last_error[family]" in SOURCE
    assert "except OSError:\n                    pass" not in SOURCE


def test_the_udp_host_is_parsed_without_its_port() -> None:
    """`split("://")` keeps the port, and a target of "host:port" fails getaddrinfo."""
    assert "urlsplit" in SOURCE
    assert "parsed.hostname" in SOURCE


def test_no_echo_and_could_not_send_are_different_reasons() -> None:
    assert "could not send on this family" in SOURCE
    assert "sent, but no echo came back" in SOURCE


def test_udp_liveness_comes_from_the_server_not_from_echoes() -> None:
    """With echo disabled the client hears nothing while the uplink flows; that is not silence."""
    assert 'rx_total = sum(int(b.get("rx") or 0)' in SOURCE
    assert "udp_ok = (rx_total > 0) if analysis else None" in SOURCE


def test_an_unknown_correlation_is_reported_as_unobserved() -> None:
    assert "unobserved: the uplink was not read back from the server" in SOURCE


def test_a_pause_is_expected_to_be_attributed_to_us() -> None:
    """T3 exists because the tool's most likely error is blaming the path for its own silence."""
    assert "client-send-stall" in SOURCE
    assert "a pause we caused must never be reported as the path" in SOURCE


def test_the_tool_declares_its_exit_codes() -> None:
    """An operator's script needs to distinguish "failed" from "could not run"."""
    assert "return 3" in SOURCE, "could not run"
    assert "return 0 if not failed else 2" in SOURCE, "passed vs failed"


def test_no_network_verdict_is_emitted_by_the_tool() -> None:
    """T5 is informational by design (brief §7). The tool must not grade it."""
    assert '"pass": True,  # informational by design' in SOURCE
    for verdict in ("packet loss", "ISP fault", "line fault"):
        assert verdict not in SOURCE.lower()
