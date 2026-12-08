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


CONSOLE_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>ConnectionDoctor &mdash; admin console</title>
<link rel="stylesheet" href="/static/style.css">
<link rel="stylesheet" href="/static/console.css">
</head>
<body>
<a class="skip-link" href="#main">Skip to content</a>
<p id="announcer" class="sr-only" role="status" aria-live="polite" aria-atomic="true"></p>

<!-- Access gate. This is not authentication: it keeps data off a page you have not unlocked, and the
     copy says so. Every request is authorised by the server with a bearer header, which is the only
     thing that protects anything here. -->
<div id="access" class="access">
<div class="access-card glass" role="region" aria-labelledby="access-title">
<h1 id="access-title">ConnectionDoctor <span class="muted">admin console</span></h1>
<p class="muted">
Enter the admin token to load console data. It is kept in this browser tab only, sent as an
Authorization header, and never placed in a URL. There is no server session: this gate keeps data off a
page you have not unlocked, and the server refuses every request that does not carry a valid token.
</p>
<form class="access-form" id="access-form">
<label for="token">Admin token</label>
<input id="token" type="password" autocomplete="off" spellcheck="false" placeholder="paste the admin token">
<div class="access-actions">
<button id="save-token" class="primary" type="submit">Unlock console</button>
<button id="forget-token" class="quiet" type="button" hidden>Forget token</button>
</div>
</form>
<p id="access-status" class="panel-state"></p>
</div>
</div>

<!-- Shell. Hidden until a token has been accepted by the server. -->
<div id="app" class="app" hidden>
<nav class="rail glass" id="rail" aria-label="Console sections">
<div class="rail-brand">
<span class="name">ConnectionDoctor</span>
<span class="kind">admin console</span>
</div>
<div class="nav-group">
<span class="label" id="nav-operate">Operate</span>
<a class="nav-item" href="#overview" aria-describedby="nav-operate">Overview</a>
<a class="nav-item" href="#admission" aria-describedby="nav-operate">Admission</a>
<a class="nav-item" href="#requests" aria-describedby="nav-operate">Requests <span class="count" id="count-requests">0</span></a>
<a class="nav-item" href="#sessions" aria-describedby="nav-operate">Sessions <span class="count" id="count-sessions">0</span></a>
</div>
<div class="nav-group">
<span class="label" id="nav-maintain">Maintain</span>
<a class="nav-item" href="#clients" aria-describedby="nav-maintain">Clients</a>
<a class="nav-item" href="#retention" aria-describedby="nav-maintain">Retention</a>
<a class="nav-item" href="#audit" aria-describedby="nav-maintain">Audit</a>
</div>
</nav>

<header class="topbar glass">
<div class="topbar-left">
<button id="nav-toggle" class="nav-toggle quiet" type="button" aria-expanded="false" aria-controls="rail">Sections</button>
<span class="state" id="admission-chip" data-state="closed"><span class="dot"></span><span id="admission-chip-text">CLOSED</span></span>
</div>
<div class="topbar-right">
<span id="updated" class="meta">not loaded</span>
<button id="refresh" class="quiet" type="button">Refresh</button>
<button id="lock" class="quiet" type="button">Lock</button>
</div>
</header>

<main class="main" id="main" tabindex="-1">

<!-- Overview ------------------------------------------------------------ -->
<section class="panel" id="panel-overview" aria-labelledby="h-overview" hidden>
<div class="panel-head">
<h2 id="h-overview">Overview</h2>
<p class="muted">Three questions, in the order they matter: is the instrument measuring, is anything
waiting on you, and is the evidence it produced readable afterwards.</p>
<p id="state-overview" class="panel-state"></p>
</div>

<h3>Is it measuring?</h3>
<div class="cards">
<div class="card" id="ov-window"><span class="label">window</span><span class="value" id="ov-window-value">unobserved</span><span class="note" id="ov-window-note"></span></div>
<div class="card" id="ov-modes"><span class="label">modes covered</span><span class="value with-unit" id="ov-modes-value">unobserved</span><span class="note" id="ov-modes-note"></span></div>
<div class="card" id="ov-running"><span class="label">active sessions</span><span class="value" id="ov-running-value">unobserved</span></div>
<div class="card" id="ov-provenance"><span class="label">produced by</span><span class="value with-unit num" id="ov-sha">unobserved</span><span class="note" id="ov-version"></span></div>
</div>

<h3>Is anything waiting on you?</h3>
<div class="cards">
<div class="card" id="ov-pending"><span class="label">pending requests</span><span class="value" id="ov-pending-value">unobserved</span></div>
</div>
<div id="ov-requests" class="table-host"></div>

<h3>Is the evidence readable?</h3>
<div class="cards">
<div class="card" id="ov-writer"><span class="label">rows our writer dropped</span><span class="value" id="ov-writer-value">unobserved</span><span class="note">A dropped bucket is a hole treated as unobserved; a dropped ledger row hides a deficit, so it vetoes the verdict.</span></div>
<div class="card" id="ov-ring"><span class="label">ring drops</span><span class="value" id="ov-ring-value">unobserved</span></div>
<div class="card" id="ov-rxq"><span class="label">kernel queue drops</span><span class="value" id="ov-rxq-value">unobserved</span></div>
<div class="card" id="ov-errors"><span class="label">write errors</span><span class="value" id="ov-errors-value">unobserved</span><span class="note" id="ov-errors-note"></span></div>
</div>
</section>

<!-- Admission ----------------------------------------------------------- -->
<section class="panel" id="panel-admission" aria-labelledby="h-admission" hidden>
<div class="panel-head">
<h2 id="h-admission">Admission</h2>
<p class="muted">Nothing is measured until a window is open. A window is capped by mode, session count,
byte budget and time, and it ends by itself. It also ends if the pod restarts, so arm after the last
deploy rather than before it.</p>
<p id="state-admission" class="panel-state"></p>
</div>

<div class="form-grid">
<div class="field">
<span class="label" id="preset-label">Preset</span>
<div class="presets" id="presets" role="group" aria-labelledby="preset-label"></div>
<span class="hint">A preset only fills in the modes below. Changing them makes this <strong id="arm-mode-label">Custom</strong>.</span>
</div>

<div class="field">
<span class="label" id="modes-label">Modes</span>
<div class="arm-grid" id="arm-modes" role="group" aria-labelledby="modes-label"></div>
<span class="hint">A mode with nothing behind it is disabled and says <em>measures nothing</em>. Arming it would open a window that produces no evidence, which reads as a healthy line.</span>
</div>

<div class="row-of-inputs">
<div class="field"><label for="arm-ttl">ttl (seconds)</label><input id="arm-ttl" type="number" min="60" max="86400" step="60" value="3600"></div>
<div class="field"><label for="arm-sessions">max sessions</label><input id="arm-sessions" type="number" min="1" max="32" step="1" value="4"></div>
<div class="field"><label for="arm-bytes">byte budget</label><input id="arm-bytes" type="number" min="1000000" step="1000000" value="500000000"></div>
</div>

<div class="form-actions">
<button id="arm" class="primary" type="button">Arm window</button>
<button id="disarm" class="quiet" type="button">Disarm</button>
</div>
<p id="arm-result" class="panel-state"></p>
</div>

<h3>Current grant</h3>
<p id="grant-now" class="muted">unobserved</p>
<h3>Grant history</h3>
<div id="grant-history" class="table-host"></div>
</section>

<!-- Requests ------------------------------------------------------------ -->
<section class="panel" id="panel-requests" aria-labelledby="h-requests" hidden>
<div class="panel-head">
<h2 id="h-requests">Requests</h2>
<p class="muted">A device asks for a window. Approving one starts a capture; a request that is not
answered within a minute expires and has to be repeated.</p>
<p id="state-requests" class="panel-state"></p>
</div>
<div id="requests" class="table-host"></div>
</section>

<!-- Sessions ------------------------------------------------------------ -->
<section class="panel" id="panel-sessions" aria-labelledby="h-sessions" hidden>
<div class="panel-head">
<h2 id="h-sessions">Sessions</h2>
<p class="muted">Choose a session to read its per-mode dashboard and the report you can hand to an ISP.
A mode that did not run says <strong>not measured</strong>: never a tick and never a zero.</p>
<p id="state-sessions" class="panel-state"></p>
</div>
<div id="sessions" class="table-host"></div>

<h3 id="report-caption">Run report</h3>
<p class="muted">Rebuilt from the stored evidence, so it can be re-read without the client that produced
it. Missing intervals and units are stated; a figure that was not observed is the word, not a zero.</p>
<div class="report-actions">
<button id="report-csv" class="quiet" type="button" hidden>Download CSV</button>
</div>
<pre id="report" class="report">Choose a session above and press report.</pre>

<h3>Per-mode dashboard</h3>
<div id="dashboard" class="cards-host"></div>
</section>

<!-- Clients ------------------------------------------------------------- -->
<section class="panel" id="panel-clients" aria-labelledby="h-clients" hidden>
<div class="panel-head">
<h2 id="h-clients">Clients</h2>
<p class="muted">A device token can request a window. An admin token can also arm, approve and rotate.
A token is shown once, when it is created: the server keeps a hash and cannot recover it.</p>
<p id="state-clients" class="panel-state"></p>
</div>
<div class="row-of-inputs">
<div class="field"><label for="new-label">label</label><input id="new-label" type="text" placeholder="laptop"></div>
<div class="field"><label for="new-scope">scope</label>
<select id="new-scope">
<option value="request">request (device)</option>
<option value="admin">admin</option>
</select></div>
<div class="field"><button id="create-client" type="button">Create token</button></div>
</div>
<p id="new-token-wrap" hidden>
<span class="label">token (shown once, copy it now)</span>
<code id="new-token" class="token"></code>
</p>
<div id="clients" class="table-host"></div>
</section>

<!-- Retention ----------------------------------------------------------- -->
<section class="panel" id="panel-retention" aria-labelledby="h-retention" hidden>
<div class="panel-head">
<h2 id="h-retention">Retention</h2>
<p class="muted">Usage, and a preview of what a prune would remove. The preview deletes nothing; the
prune needs the word below typed into the box, and the server checks it too.</p>
<p id="state-retention" class="panel-state"></p>
</div>
<div class="cards">
<div class="card"><span class="label">live data</span><span class="value with-unit num" id="ret-live">unobserved</span></div>
<div class="card"><span class="label">cap</span><span class="value with-unit num" id="ret-cap">unobserved</span></div>
<div class="card"><span class="label">over cap by</span><span class="value with-unit num" id="ret-over">unobserved</span></div>
<div class="card"><span class="label">sessions past the age limit</span><span class="value num" id="ret-age">unobserved</span></div>
</div>
<div class="row-of-inputs">
<div class="field"><label for="ret-confirm">type prune to confirm</label><input id="ret-confirm" type="text" autocomplete="off" placeholder="prune"></div>
<div class="field"><button id="ret-prune" class="danger" type="button">Prune</button></div>
</div>
<p id="ret-result" class="panel-state"></p>
</section>

<!-- Audit --------------------------------------------------------------- -->
<section class="panel" id="panel-audit" aria-labelledby="h-audit" hidden>
<div class="panel-head">
<h2 id="h-audit">Audit</h2>
<p class="muted">Every privileged action, newest first, append-only. Values that look like credentials
are redacted before they are stored.</p>
<p id="state-audit" class="panel-state"></p>
</div>
<div id="audit" class="table-host"></div>
</section>

</main>
</div>
<script src="/static/console.js"></script>
</body>
</html>
"""
"""The console shell, kept here rather than in the static directory.

It is served by a route, not as a file, because a `.html` file in a static directory is a path someone
will eventually make dynamic. Everything it shows is fetched by `console.js`; the page itself contains
no data, no session id and no token, which is what makes it safe to serve unauthenticated.
"""
