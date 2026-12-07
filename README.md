# ConnectionDoctor

A network-diagnostic instrument for intermittent home-fibre stalls: whole-house "nothing goes
through" for a few seconds, and outbound Teams voice going silent mid-call while the call stays up.

The failure mode is real and the naive measurements misattribute it (see `PROJECT-BRIEF.md` §5).
This tool measures **continuously**, from the one vantage point that matters (inside the house,
over the same path the call uses), and refuses to print a network verdict it cannot support.

## What it does

- Sends **relay/echo** UDP streams to a server it controls, with a per-packet four-timestamp chain
  (`client_tx → server_rx → server_tx → client_rx`), so **direction** is attributable and not guessed.
- Runs several independently toggleable **modes** — `audio` (50 Hz media shape), `video` (frame
  bursts), `soak` (1 Hz, 24 h), `control` (HTTPS/gateway/ICMP/Wi-Fi), `mapping` (source-port
  pause ladder), `load` (uplink saturation), `ws` (long-lived TLS, half-open detection) — on IPv4
  **and** IPv6 simultaneously, which is the CGNAT/DS-Lite discriminator.
- Distinguishes the four causes of a silence — path loss, client send stall, client machine
  freeze, deliberate pause — before printing anything about the network.
- Reports modes that were switched off as **`not measured`**, never as clean.

## Layout

| Path | Contents |
|---|---|
| `src/` | Server: UDP measurement + relay, HTTP API, admin console |
| `client/connectiondoctor_agent/` | Cross-platform agent (Windows, macOS, Linux) + local web UI |
| `helm/` | Chart (ShopBot-fidelity, deltas documented in the plan §7) |
| `tools/` | `acceptance.py` deployed verifier |
| `docs/` | Runbook, field checklist, committed UI state snapshots |
| `.pi/plans/` | The build plan, the review log, and the reasoning behind each decision |

## Development

```bash
pip install -e ".[dev]"
pytest                       # unit + integration
flake8 --select=F821         # undefined names, the gate that catches copy-paste bugs
python -m src.main           # http://127.0.0.1:8080/health
docker compose up --build    # local end-to-end, CD_ADMIT_ALL for loopback only
```

`/health` performs no I/O and needs no auth: a probe must never be blocked by SQLite or a full disk.
`/api/status` reports what the *instrument* is doing (queue depths, `rxq_dropped`, `ring_dropped`),
because a measurement tool that hides its own drops is worse than no measurement.

## Design constraints worth knowing

- **No client-side remediation.** This measures; it does not "fix the connection".
- **Credentials in SQLite, not the Secret.** Per-device tokens are hashed in a `clients` table; the
  Kubernetes Secret holds only `CD_HMAC_SECRET` and the break-glass bootstrap admin hash.
- **Fail-closed admission.** The server boots `closed` and creates no session until an operator arms
  a grant (TTL, session cap, byte budget, allowed modes).
- **Truth over tidiness.** Absolute one-way delay is never claimed; a gap under instrument stress is
  `instrument-uncertain`, not loss.
