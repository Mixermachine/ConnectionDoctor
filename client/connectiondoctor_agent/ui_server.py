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
            body = json.dumps(self._state(), sort_keys=True).encode()
            self._send(200, body, "application/json")
            return
        found = self._static(path)
        if found is None:
            self._send(404, b"not found", "text/plain; charset=utf-8")
            return
        body, content_type = found
        self._send(200, body, content_type)

    def do_HEAD(self) -> None:  # noqa: N802 - stdlib signature
        self.do_GET()


class UIServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address: tuple[str, int], state_path: Path | str) -> None:
        super().__init__(address, UIHandler)
        self.state_path = str(state_path)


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
