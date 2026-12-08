

def test_a_network_finding_requires_a_state_that_means_one() -> None:
    """`is_network_finding` is true only for STALL/DEGRADED.

    Recorded as a test because the consequence is easy to miss: no client path sets either state
    today (F19), so this property is currently always false. If a live state is added, this is the
    assertion that has to be revisited deliberately.
    """
    from client.connectiondoctor_agent.verdict import AgentState

    def state(name: str) -> bool:
        return AgentState(state=name, label="l", server="s", updated_epoch=0.0).is_network_finding

    assert state("STALL") is True
    assert state("DEGRADED") is True
    for quiet in ("OK", "STOPPED", "STARTING", "CLOSED", "PENDING APPROVAL", "DENIED",
                  "NOT ENROLLED", "DEVICE REVOKED", "ERROR"):
        assert state(quiet) is False, quiet


def test_a_suppressed_run_does_not_become_a_network_finding() -> None:
    """The most important negative: our own silence must never read as a network finding."""
    from client.connectiondoctor_agent.verdict import AgentState

    stopped = AgentState(state="STOPPED", label="l", server="s", updated_epoch=0.0)
    assert stopped.is_network_finding is False
