"""The local UI: a loopback-only page that renders `state.json` and nothing else.

Three constraints, each of which is a refusal:

* **Loopback only.** The bind address is checked, not defaulted: this page shows a device's diagnostic
  state and must never be reachable from the network. A non-loopback host is refused at startup rather
  than warned about.
* **It renders state, it does not measure.** The page reads one JSON file. It cannot start a session,
  cannot change a verdict, and holds no token -- so a browser tab cannot become a control surface for
  the instrument (D24: the UI process is separate from the senders).
* **No network dependencies.** No CDN, no external fonts, no build step, `default-src 'self'`. A
  diagnostic page that fails to load when the network is broken would be useless precisely when it is
  needed.
"""

from __future__ import annotations

import json
import mimetypes
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

DEFAULT_UI_PORT = 8765
UI_DIR = Path(__file__).with_name("ui")
FIXTURE_DIR = UI_DIR / "fixtures"
"""Checked-in states, one per screen of plan §4.9.

They exist so the UI can be built and reviewed with no server, no session and no network -- and so a
regression in the renderer shows up as a diff in `docs/ui/` rather than as a surprise during a call.
"""

CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
    "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)

ALLOWED_SUFFIXES = {".html", ".css", ".js", ".svg", ".json", ".png", ".ico"}


def is_loopback(host: str) -> bool:
    return host in ("127.0.0.1", "::1", "localhost")


class UIHandler(BaseHTTPRequestHandler):
    server_version = "ConnectionDoctorUI"
    sys_version = ""

    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003 - stdlib signature
        # Quiet by default: a diagnostic tool must not fill a console with request logs.
        return

    # -- helpers ---------------------------------------------------------------
    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Content-Security-Policy", CSP)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _state(self) -> dict[str, Any]:
        demo = getattr(self.server, "demo_fixture", None)
        if demo:
            return _fixture(demo)
        path = getattr(self.server, "state_path", None)
        if not path:
            return {"state": "STARTING", "notes": ["no state file configured"]}
        try:
            with open(path, encoding="utf-8") as handle:
                return json.load(handle)
        except FileNotFoundError:
            return {"state": "STARTING", "notes": ["the agent has not written a state file yet"]}
        except (OSError, ValueError) as exc:
            return {"state": "ERROR", "notes": [f"state file unreadable: {exc}"]}

    def _static(self, name: str) -> tuple[bytes, str] | None:
        if not name or name == "/":
            name = "index.html"
        candidate = (UI_DIR / name.lstrip("/")).resolve()
        # Traversal guard: the resolved path must stay inside the UI directory.
        if UI_DIR.resolve() not in candidate.parents and candidate != UI_DIR.resolve():
            return None
        if candidate.suffix.lower() not in ALLOWED_SUFFIXES or not candidate.is_file():
            return None
        content_type = mimetypes.guess_type(str(candidate))[0] or "application/octet-stream"
        if candidate.suffix == ".js":
            content_type = "text/javascript"
        return candidate.read_bytes(), content_type

    # -- routes ----------------------------------------------------------------
    def do_GET(self) -> None:  # noqa: N802 - stdlib signature
        path = urlparse(self.path).path
        if path == "/state.json":
            from urllib.parse import parse_qs

            wanted = parse_qs(urlparse(self.path).query).get("fixture", [None])[0]
            state = _fixture(wanted) if (wanted and getattr(self.server, "demo_fixture", None))                 else self._state()
            body = json.dumps(state, sort_keys=True).encode()
            self._send(200, body, "application/json")
            return
        found = self._static(path)
        if found is None:
            self._send(404, b"not found", "text/plain; charset=utf-8")
            return
        body, content_type = found
        if path in ("/", "/index.html") and content_type.startswith("text/html"):
            # The no-JS summary is rendered here, from the same state the script would fetch, so the
            # page is correct rather than blank when scripting is off.
            body = _inject_summary(body, self._state())
        self._send(200, body, content_type)

    def do_HEAD(self) -> None:  # noqa: N802 - stdlib signature
        self.do_GET()


class UIServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(
        self, address: tuple[str, int], state_path: Path | str, *, demo_fixture: str | None = None
    ) -> None:
        super().__init__(address, UIHandler)
        self.state_path = str(state_path)
        self.demo_fixture = demo_fixture


def fixtures() -> list[str]:
    """The fixture names, in screen order, so `--demo` can rotate through them."""
    if not FIXTURE_DIR.is_dir():
        return []
    return sorted(path.stem for path in FIXTURE_DIR.glob("*.json"))


def _fixture(name: str) -> dict[str, Any]:
    if name not in fixtures():
        return {"state": "ERROR", "notes": [f"no such fixture: {name}"]}
    with open(FIXTURE_DIR / f"{name}.json", encoding="utf-8") as handle:
        return json.load(handle)


def render_no_js(state: dict[str, Any]) -> str:
    """A server-rendered summary of the current state, for a page with JavaScript disabled.

    This is also what the committed snapshots are made of: it is the part of the page that exists
    without a browser, and a diff in it is a change a reviewer can actually read.
    """
    import html as _html

    verdict = state.get("verdict") or "no verdict yet"
    rows = [
        ("state", str(state.get("state") or "unobserved")),
        ("server", str(state.get("server") or "unobserved")),
        ("device", str(state.get("label") or "unobserved")),
        ("verdict", str(verdict)),
    ]
    lines = [f"<tr><th>{_html.escape(k)}</th><td>{_html.escape(v)}</td></tr>" for k, v in rows]
    notes = "".join(f"<li>{_html.escape(str(n))}</li>" for n in state.get("notes") or [])
    return (
        '<section id="no-js-summary">'
        "<h2>Current state</h2>"
        f"<table>{''.join(lines)}</table>"
        f"<ul>{notes}</ul>"
        "<p>This summary is rendered by the local server, so it is correct with JavaScript disabled. "
        "The live view refines it.</p>"
        "</section>"
    )


def serve(
    state_path: Path | str,
    *,
    host: str = "127.0.0.1",
    port: int = DEFAULT_UI_PORT,
) -> UIServer:
    """Start the UI server. Refuses a non-loopback bind instead of warning about it."""
    if not is_loopback(host):
        raise ValueError(
            f"refusing to bind the UI to {host!r}: it must be loopback only, because it shows this "
            "device's diagnostic state"
        )
    if not os.path.isdir(UI_DIR):
        raise FileNotFoundError(f"UI assets missing at {UI_DIR}")
    return UIServer((host, port), state_path)


def serve_in_thread(
    state_path: Path | str, *, host: str = "127.0.0.1", port: int = DEFAULT_UI_PORT
) -> tuple[UIServer, threading.Thread]:
    server = serve(state_path, host=host, port=port)
    thread = threading.Thread(target=server.serve_forever, daemon=True, name="ui-server")
    thread.start()
    return server, thread


def url_for(server: UIServer) -> str:
    host, port = server.server_address[0], server.server_address[1]
    return f"http://{host}:{port}/"


SUMMARY_MARKER = b"<!-- no-js-summary -->"


def _inject_summary(body: bytes, state: dict[str, Any]) -> bytes:
    if SUMMARY_MARKER not in body:
        return body
    return body.replace(SUMMARY_MARKER, render_no_js(state).encode("utf-8"))


def demo_server(
    fixture: str | None = None, *, host: str = "127.0.0.1", port: int = DEFAULT_UI_PORT
) -> UIServer:
    """A UI with no agent and no session behind it, for review and for the snapshots.

    `--demo` with no fixture name picks the first screen; the caller can rotate with
    `/state.json?fixture=...`.
    """
    if not is_loopback(host):
        raise ValueError(
            f"refusing to bind the UI to {host!r}: it must be loopback only, because it shows this "
            "device's diagnostic state"
        )
    names = fixtures()
    if not names:
        raise FileNotFoundError(f"no fixtures in {FIXTURE_DIR}")
    if fixture and fixture not in names:
        raise ValueError(f"no such fixture: {fixture!r}; available: {', '.join(names)}")
    return UIServer((host, port), "", demo_fixture=fixture or names[0])
