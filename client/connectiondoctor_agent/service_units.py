"""Running the agent unattended: one instance at a time, and a unit file per OS.

Two properties matter more than convenience:

* **One instance.** Two agents on the same machine produce two sessions, two ledgers and two verdict
  files, and the second one silently overwrites the first one's state. The lock is advisory and
  process-scoped: a stale lock file from a killed process must not block the next run, so the lock is
  held on an open handle, not on the file's existence.
* **No root.** Every unit below runs as the logged-in user. A diagnostic agent that needs root would
  be installed on fewer machines, and it does not need root: it opens sockets above 1024 and reads a
  token from the user's own keyring.

The unit files are generated, not hand-copied, so they cannot drift from the command line the agent
actually accepts.
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

SERVICE_NAME = "connectiondoctor-agent"


# ---------------------------------------------------------------------------------------
# Single instance
# ---------------------------------------------------------------------------------------

class InstanceLock:
    """An advisory lock held on an open file handle.

    Deliberately not "does the file exist": a killed process leaves the file behind, and a tool that
    then refuses to start is worse than no lock at all.
    """

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self._handle: Any = None

    def acquire(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # Binary mode and a guaranteed byte: `msvcrt.locking` locks a byte RANGE, so locking an empty
        # file fails with EACCES on Windows even when nobody holds it.
        handle = open(self.path, "a+b")
        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write(b"\0")
            handle.flush()
        handle.seek(0)
        try:
            if os.name == "nt":  # pragma: no cover - platform specific
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            handle.close()
            return False
        self._handle = handle
        try:
            # Record the holder for the human who finds a stale-looking file. The lock is the open
            # handle; the pid is only a courtesy.
            handle.seek(0)
            handle.truncate()
            handle.write((str(os.getpid()) + "\n").encode())
            handle.flush()
        except OSError:
            pass
        return True

    def release(self) -> None:
        if self._handle is None:
            return
        try:
            if os.name == "nt":  # pragma: no cover
                import msvcrt

                msvcrt.locking(self._handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(self._handle.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        self._handle.close()
        self._handle = None

    def __enter__(self) -> "InstanceLock":
        if not self.acquire():
            raise RuntimeError(f"another agent instance holds {self.path}")
        return self

    def __exit__(self, *exc: object) -> None:
        self.release()


# ---------------------------------------------------------------------------------------
# Unit files
# ---------------------------------------------------------------------------------------

@dataclass(slots=True)
class UnitSpec:
    server: str
    label: str = "agent"
    duration_s: int = 600
    interval_s: int = 1800
    state_dir: str = ""
    workdir: str = ""

    def resolved_workdir(self) -> str:
        return self.workdir or str(Path.home() / ".connectiondoctor")

    def resolved_state(self) -> str:
        base = self.state_dir or self.resolved_workdir()
        return str(Path(base) / "state.json")


def _run_command(spec: UnitSpec) -> list[str]:
    """The one command line every unit runs. Generated, so it cannot drift from the CLI."""
    return [
        sys.executable,
        "-m",
        "client.connectiondoctor_agent.cli",
        "run",
        "--server",
        spec.server,
        "--duration",
        str(spec.duration_s),
        "--state",
        spec.resolved_state(),
        "--verdict",
        str(Path(spec.resolved_workdir()) / "verdict.md"),
        "--ledger",
        str(Path(spec.resolved_workdir()) / "send.jsonl"),
    ]


def systemd_unit(spec: UnitSpec) -> str:
    command = " ".join(f'"{part}"' if " " in part else part for part in _run_command(spec))
    return f"""[Unit]
Description=ConnectionDoctor measurement agent
Documentation=https://github.com/Mixermachine/ConnectionDoctor
# The agent must not start before the network is up, or the first run measures the boot.
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
# Runs as the logged-in user: no root, no system-wide install.
ExecStart={command}
WorkingDirectory={spec.resolved_workdir()}
# Restart the measurement after `interval_s`, not immediately: a tight loop would hammer the server.
Restart=no
Nice=5
IOSchedulingClass=best-effort
IOSchedulingPriority=4

[Install]
WantedBy=default.target
"""


def systemd_timer(spec: UnitSpec) -> str:
    return f"""[Unit]
Description=ConnectionDoctor measurement agent timer

[Timer]
OnBootSec=5min
OnUnitActiveSec={spec.interval_s}s
Persistent=true
RandomizedDelaySec=120

[Install]
WantedBy=timers.target
"""


def launchd_plist(spec: UnitSpec) -> str:
    args = "".join(
        f"        <string>{part}</string>\n" for part in _run_command(spec)
    )
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>de.9d3.connectiondoctor.agent</string>
    <key>ProgramArguments</key>
    <array>
{args}    </array>
    <key>WorkingDirectory</key>
    <string>{spec.resolved_workdir()}</string>
    <key>StartInterval</key>
    <integer>{spec.interval_s}</integer>
    <key>RunAtLoad</key>
    <true/>
    <key>ProcessType</key>
    <string>Background</string>
    <key>StandardOutPath</key>
    <string>{spec.resolved_workdir()}/agent.log</string>
    <key>StandardErrorPath</key>
    <string>{spec.resolved_workdir()}/agent.err.log</string>
</dict>
</plist>
"""


def windows_task_xml(spec: UnitSpec) -> str:
    """Task Scheduler XML: runs as the current user, no elevation, no service account."""
    command = _run_command(spec)
    arguments = " ".join(f'"{part}"' if " " in part else part for part in command[1:])
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.4" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>ConnectionDoctor measurement agent (runs as the logged-in user, no elevation)</Description>
  </RegistrationInfo>
  <Triggers>
    <TimeTrigger>
      <StartBoundary>2026-01-01T00:00:00</StartBoundary>
      <Repetition>
        <Interval>PT{max(1, spec.interval_s // 60)}M</Interval>
        <StopAtDurationEnd>false</StopAtDurationEnd>
      </Repetition>
      <Enabled>true</Enabled>
    </TimeTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <StartWhenAvailable>true</StartWhenAvailable>
    <ExecutionTimeLimit>PT{max(1, spec.duration_s // 60 + 5)}M</ExecutionTimeLimit>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>{command[0]}</Command>
      <Arguments>{arguments}</Arguments>
      <WorkingDirectory>{spec.resolved_workdir()}</WorkingDirectory>
    </Exec>
  </Actions>
</Task>
"""


def generate(spec: UnitSpec) -> dict[str, str]:
    """Every unit file, keyed by the filename a user would install."""
    return {
        "connectiondoctor-agent.service": systemd_unit(spec),
        "connectiondoctor-agent.timer": systemd_timer(spec),
        "de.9d3.connectiondoctor.agent.plist": launchd_plist(spec),
        "connectiondoctor-agent.xml": windows_task_xml(spec),
    }
