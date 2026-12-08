"""`connectiondoctor-agent` — enrol, run, status.

Exit codes are part of the contract, because a scheduler or a user checks them:

* ``0``  the run finished (whatever it found; a stall is a successful measurement)
* ``2``  refused: not enrolled, admission closed, request denied. **Not a network error.**
* ``3``  failed: the server was unreachable, or the sender died.

Output is ASCII-only and written through one helper, because this runs on Windows consoles whose
encoding is cp1252 and an em dash in a status line has already crashed this project once.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from client.connectiondoctor_agent.agent import Agent, AgentConfig
from client.connectiondoctor_agent.credentials import CredentialError, enroll, load_token
from client.connectiondoctor_agent.sender import SenderConfig, engine_factory
from client.connectiondoctor_agent.session import SessionClient
from client.connectiondoctor_agent.verdict import read_state

EXIT_OK = 0
EXIT_REFUSED = 2
EXIT_FAILED = 3

REFUSALS = {"CLOSED", "DENIED", "NOT ENROLLED", "DEVICE REVOKED", "PENDING APPROVAL", "EXPIRED"}


def _emit(line: str = "") -> None:
    """Print ASCII-safely. The console encoding must not be able to kill a diagnostic tool."""
    try:
        print(line)
    except UnicodeEncodeError:
        print(line.encode("ascii", "replace").decode("ascii"))


def _modes_from(args: argparse.Namespace) -> list[dict[str, Any]]:
    modes: list[dict[str, Any]] = []
    # `mode` may be None when the parser default is applied later; defaulting here as well keeps the
    # helper usable on its own, which is how it is tested.
    for name in (args.mode or ["audio"]):
        entry: dict[str, Any] = {"name": name}
        if args.families:
            entry["families"] = list(args.families)
        if args.no_echo:
            entry["echo_policy"] = "none"
        modes.append(entry)
    return modes


def cmd_enroll(args: argparse.Namespace) -> int:
    token = args.token or ""
    if not token:
        _emit("a token is required: mint one with `python -m src.cli client-create --label <label>`")
        return EXIT_REFUSED
    try:
        identity, backend = enroll(
            args.server, token, label=args.label, prefer_keyring=not args.no_keyring
        )
    except CredentialError as exc:
        _emit(f"enrolment failed: {exc}")
        return EXIT_REFUSED
    _emit(f"enrolled as {identity.label!r} (scope {identity.scope or 'unknown'})")
    _emit(f"token stored in: {backend}")
    if backend == "file":
        _emit("note: the OS keyring was unavailable; the token is in a 0600 file on POSIX, and")
        _emit("      under the user profile (protected by its ACLs) on Windows.")
    return EXIT_OK


def cmd_run(args: argparse.Namespace) -> int:
    try:
        label, token = load_token()
    except CredentialError as exc:
        _emit(f"NOT ENROLLED: {exc}")
        return EXIT_REFUSED

    config = AgentConfig(
        server=args.server,
        label=label,
        state_path=Path(args.state),
        verdict_path=Path(args.verdict),
        state_interval_s=args.state_interval,
        families=tuple(args.families or ("v4", "v6")),
    )
    sender_config = SenderConfig(
        host=args.udp_host,
        port_v4=args.udp_port,
        port_v6=args.udp_port,
        families=config.families,
        rate_hz=args.rate,
        pkt_size=args.pkt_size,
        echo=not args.no_echo,
        demo_drop_s=args.demo_drop,
        ledger_path=args.ledger,
    )
    from client.connectiondoctor_agent.platform import Awake, raise_priority

    priority = raise_priority(enabled=not args.no_priority)
    with Awake(enabled=args.keep_awake) as awake:
        agent = Agent(
            config=config,
            client=SessionClient(args.server, token),
            sender_factory=engine_factory(sender_config),
            on_tick=lambda state: None,
        )
        run = agent.run(modes=_modes_from(args), duration_s=args.duration)
    run.final.counters = dict(run.final.counters or {})
    run.final.counters["keep_awake"] = awake.status.as_dict()
    run.final.counters["priority"] = priority.as_dict()
    run.final.notes = list(run.final.notes) + [awake.status.line()]
    if priority.requested and not priority.granted:
        run.final.notes = list(run.final.notes) + [
            f"sender priority not raised ({priority.detail}): a send stall may be scheduling"
        ]
    agent.publish(run.final)

    # Post-run: compose a verdict from the evidence, using the same pipeline as the matrix. Without
    # this the agent reports that it ran, which is not the same as reporting what happened.
    if run.final.session_id is not None:
        try:
            import time as _time

            from client.connectiondoctor_agent.analysis import analyse_run
            from tools.matrix.analyze import load_ledger

            # The writer flushes on an interval, so the final second's bucket may not be committed
            # yet. Reading immediately produced a small deficit that the ladder correctly called
            # `path` -- a verdict manufactured by our own flush timing.
            _time.sleep(1.5)
            analysis = SessionClient(args.server, token).session_analysis(run.final.session_id)
            result = analyse_run(
                ledger=load_ledger(args.ledger),
                server_analysis=analysis,
                families=config.families,
            )
            run.final.verdict = result.verdict_text
            run.final.provisional = result.provisional
            run.final.notes = list(run.final.notes) + list(result.notes)
            agent.publish(run.final)
        except Exception as exc:
            run.final.notes = list(run.final.notes) + [
                f"the run finished but its evidence could not be analysed: {type(exc).__name__}: {exc}"
            ]
            agent.publish(run.final)

    try:
        from client.connectiondoctor_agent.wifi import collect as collect_wifi

        wifi_sample = collect_wifi()
        run.final.counters = dict(run.final.counters or {})
        run.final.counters["wifi"] = wifi_sample.as_dict()
        run.final.notes = list(run.final.notes) + [wifi_sample.line()]
        agent.publish(run.final)
    except Exception as exc:  # telemetry must never fail a run
        run.final.notes = list(run.final.notes) + [f"wi-fi telemetry failed: {exc}"]

    try:
        from client.connectiondoctor_agent.calibrate import calibrate

        floor = calibrate(resolution_samples=500, roundtrip_samples=50)
        run.final.counters = dict(run.final.counters or {})
        run.final.counters["timer_floor"] = floor.as_dict()
        run.final.notes = list(run.final.notes) + [floor.summary_line()]
        agent.publish(run.final)
    except Exception as exc:  # calibration must never fail a run
        run.final.notes = list(run.final.notes) + [f"timing floor not measured: {exc}"]

    _emit(f"state: {run.final.state}")
    if run.final.verdict:
        _emit(f"verdict: {run.final.verdict}")
    for note in run.final.notes:
        _emit(f"  - {note}")
    _emit(f"wrote {config.state_path} and {config.verdict_path}")

    if run.outcome in REFUSALS:
        return EXIT_REFUSED
    if run.outcome == "ERROR":
        return EXIT_FAILED
    return EXIT_OK


def cmd_ui(args: argparse.Namespace) -> int:
    from client.connectiondoctor_agent.ui_server import demo_server, fixtures, serve, url_for

    if args.demo is not None:
        if args.demo:
            server = demo_server(args.demo, port=args.ui_port)
        else:
            server = demo_server(port=args.ui_port)
        _emit("demo fixtures: " + ", ".join(fixtures()))
        _emit("rotate with /state.json?fixture=<name>")
    else:
        server = serve(args.state, port=args.ui_port)
    url = url_for(server)
    _emit(f"UI on {url} (loopback only; Ctrl-C to stop)")
    if args.open:
        import webbrowser

        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        _emit("")
        _emit("stopped")
    finally:
        server.server_close()
    return EXIT_OK


def cmd_calibrate(args: argparse.Namespace) -> int:
    from client.connectiondoctor_agent.calibrate import calibrate

    floor = calibrate()
    if args.json:
        _emit(json.dumps(floor.as_dict(), indent=2, sort_keys=True))
        return EXIT_OK
    _emit(floor.summary_line())
    _emit(f"sub-millisecond resolvable: {'yes' if floor.sub_millisecond else 'NO'}")
    for note in floor.notes:
        _emit(f"  - {note}")
    return EXIT_OK


def cmd_status(args: argparse.Namespace) -> int:
    payload = read_state(args.state)
    if payload is None:
        _emit(f"no state file at {args.state}")
        return EXIT_FAILED
    _emit(f"state: {payload.get('state')} (raw {payload.get('raw_state')}, "
          f"age {payload.get('age_s')}s)")
    if payload.get("stale"):
        _emit("STALE: the agent has stopped updating; this is not a network reading")
    if payload.get("verdict"):
        _emit(f"verdict: {payload['verdict']}")
    for layer in payload.get("layers") or []:
        _emit(f"  {layer['name']}: {layer['state']} ({layer['age_s']}s)")
    if args.json:
        _emit(json.dumps(payload, indent=2, sort_keys=True))
    return EXIT_OK


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="connectiondoctor-agent", description="ConnectionDoctor measurement agent"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    enroll_p = sub.add_parser("enroll", help="store a device token")
    enroll_p.add_argument("--server", required=True)
    enroll_p.add_argument("--token", default="")
    enroll_p.add_argument("--label", default="agent")
    enroll_p.add_argument("--no-keyring", action="store_true")
    enroll_p.set_defaults(func=cmd_enroll)

    run_p = sub.add_parser("run", help="run one measurement session")
    run_p.add_argument("--server", required=True)
    run_p.add_argument("--duration", type=int, default=600)
    run_p.add_argument("--mode", action="append", default=None,
                       help="mode name (repeatable); default audio")
    run_p.add_argument("--families", nargs="+", default=None, choices=["v4", "v6"])
    run_p.add_argument("--rate", type=float, default=50.0)
    run_p.add_argument("--pkt-size", type=int, default=160)
    run_p.add_argument("--no-echo", action="store_true")
    run_p.add_argument("--udp-host", default=None)
    run_p.add_argument("--udp-port", type=int, default=8443)
    run_p.add_argument("--demo-drop", type=float, default=0.0,
                       help="suppress sending for N seconds (gate instrument)")
    run_p.add_argument("--state", default="state.json")
    run_p.add_argument("--verdict", default="verdict.md")
    run_p.add_argument("--ledger", default="send.jsonl")
    run_p.add_argument("--state-interval", type=float, default=1.0)
    run_p.add_argument("--keep-awake", action="store_true",
                       help="ask the OS not to sleep for the duration of the run")
    run_p.add_argument("--no-priority", action="store_true",
                       help="do not raise the sender's thread priority")
    run_p.set_defaults(func=cmd_run)

    cal_p = sub.add_parser("calibrate", help="measure this machine's timing floor")
    cal_p.add_argument("--json", action="store_true")
    cal_p.set_defaults(func=cmd_calibrate)

    ui_p = sub.add_parser("ui", help="serve the local UI (loopback only)")
    ui_p.add_argument("--state", default="state.json")
    ui_p.add_argument("--ui-port", type=int, default=8765)
    ui_p.add_argument("--open", action="store_true", help="open the default browser")
    ui_p.add_argument(
        "--demo",
        nargs="?",
        const="",
        default=None,
        metavar="FIXTURE",
        help="render a checked-in fixture instead of a live state file, so the UI can be reviewed "
             "with no agent, no session and no network",
    )
    ui_p.set_defaults(func=cmd_ui)

    status_p = sub.add_parser("status", help="print the last state")
    status_p.add_argument("--state", default="state.json")
    status_p.add_argument("--json", action="store_true")
    status_p.set_defaults(func=cmd_status)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if getattr(args, "mode", None) is None and args.command == "run":
        args.mode = ["audio"]
    if getattr(args, "udp_host", None) is None and args.command == "run":
        from urllib.parse import urlparse

        args.udp_host = urlparse(args.server).hostname or "127.0.0.1"
    return int(args.func(args))


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
