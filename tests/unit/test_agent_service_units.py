"""Unattended running: one instance, no root, and units that cannot drift from the CLI.

The lock is tested for the failure that matters: a killed process leaves the lock FILE behind, and a
tool that refuses to start because of a leftover file is worse than no lock at all.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time

import pytest

from client.connectiondoctor_agent.service_units import (
    InstanceLock,
    UnitSpec,
    generate,
    launchd_plist,
    systemd_timer,
    systemd_unit,
    windows_task_xml,
)


# ---------------------------------------------------------------------------------------
# Single instance
# ---------------------------------------------------------------------------------------

def test_a_second_instance_cannot_take_the_lock(tmp_path) -> None:
    first = InstanceLock(tmp_path / "agent.lock")
    assert first.acquire() is True
    second = InstanceLock(tmp_path / "agent.lock")
    assert second.acquire() is False, "two agents would write two verdict files"
    first.release()
    assert second.acquire() is True, "the lock must be reusable once released"
    second.release()


def test_a_leftover_lock_file_does_not_block_a_new_run(tmp_path) -> None:
    """A killed process leaves the file. The lock is held on a handle, not on existence."""
    path = tmp_path / "agent.lock"
    path.write_text("99999")  # a previous, dead instance
    lock = InstanceLock(path)
    assert lock.acquire() is True
    lock.release()


def test_the_lock_records_the_holder(tmp_path) -> None:
    """The pid is a courtesy for whoever finds the file; the lock is the open handle.

    Read after release: on Windows a locked byte range cannot be read from another handle, which is
    exactly what a byte-range lock is for.
    """
    path = tmp_path / "agent.lock"
    lock = InstanceLock(path)
    assert lock.acquire() is True
    lock.release()
    assert path.read_text().strip() == str(os.getpid())


def test_the_context_manager_refuses_a_second_holder(tmp_path) -> None:
    path = tmp_path / "agent.lock"
    with InstanceLock(path):
        with pytest.raises(RuntimeError, match="another agent instance"):
            with InstanceLock(path):
                pass


# ---------------------------------------------------------------------------------------
# Units
# ---------------------------------------------------------------------------------------

SPEC = UnitSpec(server="https://doctor.9d3.de", label="owner-laptop", duration_s=600,
                interval_s=1800)


def test_every_unit_runs_as_the_user_not_root() -> None:
    assert "User=root" not in systemd_unit(SPEC)
    assert "LeastPrivilege" in windows_task_xml(SPEC), "no elevation"
    assert "InteractiveToken" in windows_task_xml(SPEC), "the logged-in user, not a service account"


def test_the_units_carry_the_real_command_line() -> None:
    """Generated from the CLI, so a renamed flag breaks the unit rather than the install."""
    for unit in (systemd_unit(SPEC), launchd_plist(SPEC), windows_task_xml(SPEC)):
        assert "client.connectiondoctor_agent.cli" in unit
        assert "--server" in unit
        assert "https://doctor.9d3.de" in unit


def test_the_systemd_unit_waits_for_the_network() -> None:
    """Starting before the network is up measures the boot, not the connection."""
    unit = systemd_unit(SPEC)
    assert "After=network-online.target" in unit
    assert "Wants=network-online.target" in unit


def test_the_timer_does_not_hammer_the_server() -> None:
    timer = systemd_timer(SPEC)
    assert "OnUnitActiveSec=1800s" in timer
    assert "RandomizedDelaySec" in timer, "many clients must not synchronise their runs"


def test_the_windows_task_ignores_a_second_instance() -> None:
    assert "<MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>" in windows_task_xml(SPEC)


def test_the_windows_task_survives_battery_power() -> None:
    """A laptop on battery is exactly when a measurement is interesting."""
    xml = windows_task_xml(SPEC)
    assert "<DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>" in xml
    assert "<StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>" in xml


def test_generate_returns_an_installable_file_for_each_platform() -> None:
    units = generate(SPEC)
    assert set(units) == {
        "connectiondoctor-agent.service",
        "connectiondoctor-agent.timer",
        "de.9d3.connectiondoctor.agent.plist",
        "connectiondoctor-agent.xml",
    }
    for name, content in units.items():
        assert content.strip(), f"{name} is empty"
        content.encode("utf-8")


def test_the_state_and_ledger_paths_are_under_the_workdir() -> None:
    units = generate(SPEC)
    workdir = SPEC.resolved_workdir()
    assert workdir in units["connectiondoctor-agent.service"]
    assert str(SPEC.resolved_state()).startswith(workdir)


# ---------------------------------------------------------------------------------------
# The real lock, across processes
# ---------------------------------------------------------------------------------------

def test_a_child_process_cannot_take_a_held_lock(tmp_path) -> None:
    """The lock must work between processes, not just between objects in one."""
    path = tmp_path / "agent.lock"
    script = (
        "import sys;"
        "from client.connectiondoctor_agent.service_units import InstanceLock;"
        "lock = InstanceLock(sys.argv[1]);"
        "sys.exit(0 if lock.acquire() else 7)"
    )
    with InstanceLock(path):
        result = subprocess.run(
            [sys.executable, "-c", script, str(path)], capture_output=True, timeout=60
        )
        assert result.returncode == 7, "a second process took the lock while it was held"

    time.sleep(0.1)
    free = subprocess.run([sys.executable, "-c", script, str(path)], capture_output=True,
                          timeout=60)
    assert free.returncode == 0, "the lock was not released for the next process"
