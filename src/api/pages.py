"""Server-rendered status page.

Deliberately not a JavaScript app: the admin console is Phase 5 and the client UI is Phase 3b, but a
deployed service that returns a bare 404 at `/` looks broken, and "is it up?" is the first question
anyone asks of a diagnostic tool.

Three constraints shaped this:

* **No JavaScript at all.** The CSP is `default-src 'self'` with no `unsafe-inline`, so anything
  dynamic has to be rendered here, and a page that is correct on load and needs no fetch is also a
  page that works when the network is the thing being diagnosed.
* **No secrets.** The page shows state, never a token, key, or the contents of a session.
* **It must not overstate.** A mode that is off is not shown as clean, and `closed` is rendered as
  `CLOSED` in words, not implied by a colour.
"""

from __future__ import annotations

import html
from typing import Any

from config.settings import settings

_STATE_COPY = {
    "closed": ("CLOSED", "No grant is active. Nothing will be measured until an operator arms one."),
    "armed": ("ARMED", "A grant is active and session requests are accepted."),
    "killed": ("KILLED", "The kill switch has been used. Re-arm to accept work again."),
}


def _fmt_uptime(seconds: float) -> str:
    total = int(seconds)
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    if days:
        return f"{days}d {hours:02d}:{minutes:02d}:{secs:02d}"
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


def _echo_summary(echo: Any) -> str:
    """The return path, stated honestly.

    Three states matter and must not collapse into one another: no sender at all (the downlink is
    not implemented or not wired), a sender that has sent nothing (the return path has never been
    exercised -- not "clean"), and a sender with traffic.
    """
    if not echo:
        return "not configured"
    sent = int(echo.get("echo_tx", 0))
    dropped = int(echo.get("echo_tx_dropped", 0))
    suppressed = int(echo.get("echo_suppressed", 0))
    families = ", ".join(echo.get("families") or []) or "none"
    if sent == 0 and dropped == 0 and suppressed == 0:
        return f"idle on {html.escape(families)} -- never exercised"
    return (
        f"{sent:,} sent, {dropped:,} dropped, {suppressed:,} suppressed "
        f"on {html.escape(families)}"
    )


def render_status_page(state: dict[str, Any]) -> str:
    admission = str(state.get("admission_state", "closed"))
    label, explanation = _STATE_COPY.get(admission, (admission.upper(), ""))
    components = state.get("components", {}) or {}
    receive = components.get("receive", {}) or {}
    receiver = receive.get("receiver") or {}
    writer = components.get("writer", {}) or {}

    instruments = receive.get("instruments") or []
    families = []
    for instrument in instruments:
        family = html.escape(str(instrument.get("family", "?")))
        ok = bool(instrument.get("rxq_available"))
        clock = html.escape(str(instrument.get("rx_clock_source", "unknown")))
        families.append(
            f'<li><span class="k">{family}</span>'
            f'<span class="v mono">{clock}</span>'
            f'<span class="pill {"ok" if ok else "warn"}">'
            f'{"drops visible" if ok else "drops unknown"}</span></li>'
        )
    if not families:
        families.append('<li><span class="k">--</span><span class="v">no socket bound</span></li>')

    rows = [
        ("Version", html.escape(str(state.get("version", "unknown")))),
        ("Uptime", _fmt_uptime(float(state.get("uptime_s", 0.0)))),
        ("UDP ingest", f"port {settings.udp_port}, {html.escape(receiver.get('mode', 'unknown'))} mode"),
        ("HTTP API", f"port {settings.api_port}, internal only (Traefik fronts it on 443)"),
        ("Datagrams", f"{int(receiver.get('datagrams', 0)):,}"),
        ("Kernel drops", f"{int(state.get('rxq_dropped', 0)):,}"),
        ("Ring drops", f"{int(state.get('ring_dropped', 0)):,}"),
        ("Writer", f"{int(writer.get('written', 0)):,} rows, "
                   f"{int(writer.get('errors', 0))} errors, depth {int(writer.get('depth', 0))}"),
        ("Downlink echo", _echo_summary(receiver.get("echo"))),
    ]
    table = "\n".join(
        f'<tr><th scope="row">{html.escape(k)}</th><td class="mono">{v}</td></tr>' for k, v in rows
    )

    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>ConnectionDoctor - {html.escape(label)}</title>
<link rel="stylesheet" href="/static/style.css">
</head>
<body>
<main>
  <header>
    <p class="eyebrow">ConnectionDoctor</p>
    <h1>Network diagnostic server</h1>
    <p class="state state-{html.escape(admission)}"><strong>{html.escape(label)}</strong>
      <span>{html.escape(explanation)}</span></p>
  </header>

  <section aria-labelledby="health">
    <h2 id="health">Instrument</h2>
    <table>
      <caption class="sr-only">Server and instrument state</caption>
      <tbody>
{table}
      </tbody>
    </table>
  </section>

  <section aria-labelledby="families">
    <h2 id="families">Address families</h2>
    <ul class="families">
{chr(10).join(families)}
    </ul>
    <p class="note">A family marked <em>drops unknown</em> means the platform has no kernel drop
    counter. That is reported as unknown, never as zero.</p>
  </section>

  <section aria-labelledby="endpoints">
    <h2 id="endpoints">Endpoints</h2>
    <ul class="links">
      <li><a href="/health">/health</a> - liveness, no I/O, no auth</li>
      <li><a href="/api/status">/api/status</a> - this page, as JSON</li>
    </ul>
    <p class="note">Measurement, the admin console and the client UI arrive in later phases. This
    page exists so that a deployed server never answers <code>404</code> at its own root.</p>
  </section>
</main>
</body>
</html>
"""
