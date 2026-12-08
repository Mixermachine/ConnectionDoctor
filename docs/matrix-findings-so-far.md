# Matrix: findings recorded before the first run

Written because two of these change what the matrix can claim, and a finding that lives only in a
commit message is a finding nobody reads.

## F1 — `ws` is a declared mode with no server implementation

`config/settings.py` lists `ws` in `ALL_MODES`, and `PRESETS` uses it in `diag` and `meeting`. There
is no WebSocket endpoint anywhere in `src/`: no `WebSocketResponse`, no route, no handler.

Consequence: any client asking for the `diag` preset requests a mode the server will accept into a
grant and record in a session, but which no code serves. The session looks complete.

Status: matrix cell `unimpl-ws`, marked `not_implemented` with this reason. A TLS-handshake cell
(`iso-tls-*`) measures the handshake path that Teams signalling would use — a real measurement, and
explicitly *not* a WebSocket measurement.

## F2 — `control_samples` has no ingest route

The table exists, `MODE_CONTROL` is in `ALL_MODES` and in the `diag`/`meeting` presets, and the byte
model budgets 2 kB/s for it. Nothing writes a row: there is no device route that accepts a control
sample.

Consequence: `control` measures nothing at all today, while appearing in the presets a real client
would use.

Status: matrix cell `iso-control-*` is measured as an HTTPS GET to `/health` at 1 Hz — the TCP path,
which is the discriminator that matters most (UDP-only impairment vs a path broken for everything).
Labelled a substitute in the cell notes.

## F3 — `echo` was declared, sized, MAC-covered, and unimplemented

Fixed in `d1215ac`. Recorded here because it explains why the first four deployments of a
"measurement" server could not measure the return direction at all, and why `/api/status` carried
`echo_tx_dropped` counters that could only ever read zero.

## F4 — the status report edit silently no-opped

`806fade`. A `str.replace` that matched nothing, with no assertion, meant the echo block was
committed but absent from the deployed JSON. Found by curling the live endpoint, not by the test
suite — which is why the suite now asserts the report shape.

## F5 — the stall watchdog was anchored to the wrong thing

`a6271e1`. It anchored to the loop's start, so a suspend between session creation and the first send
was invisible — precisely the window in which someone starts a night run and walks away.

## Consequence for the schedule

31 runnable cells, 4.77 h: 21 UDP (3 modes x 3 family configs, plus presets), 3 HTTPS/TCP,
3 TLS-handshake, 4 parallel. Two modes cannot be run and are named rather than dropped.
