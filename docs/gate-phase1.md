# Gate record — Phase 0 + Phase 1

Date: 2026-12-07. Server: Python 3.13.14 on Windows 11 (development box). Deployment target is
Python 3.11 on Linux; see "What this run does not prove" below.

## Phase 0 — scaffold

| Gate item | Result |
|---|---|
| `pytest` green | **122 unit tests, green** |
| `/health` 200 locally | **200** `{"status":"ok"}` |
| `flake8 --select=F821` clean | **clean** on `src/ config/ tests/ tools/` |

Also verified by hand: `/health` performs no I/O (a test replaces `STATE.snapshot` with a raising
function and the endpoint still answers 200), `/api/status` reports counters and queue depths, the
`Server` header is version-free, and a cross-site `POST` is refused by the `Origin`/`Sec-Fetch-Site`
guard.

## Phase 1 — wire format, schema, ingest

131 tests total (122 unit + 9 integration), 1 skipped by platform.

| Gate item | Result |
|---|---|
| 50 Hz loopback for 60 s, `ring_dropped == 0` | **100 datagrams at 50 Hz, `ring_dropped == 0`** in every bucket (`tests/integration/test_phase1_loopback.py`, and the live gate below) |
| Zero-delta `rxq_dropped` | **verified as "unavailable", not as zero** on Windows (`rxq_available: false`); the positive delta proof is the Linux CI job (see below) |
| Correct rows in SQLite | **`rx + ring_dropped == accepted`**, streams persisted with their spare, salt/HKDF info persisted, audit rows present, plaintext token absent from the database and the audit trail |
| Deliberate burst moves `SO_RXQ_OVFL` as a Δ, not a boolean | **deferred to the Linux runner** — the option does not exist on Windows. The delta arithmetic (cumulative baseline, wrap, counter reset) is unit-tested against synthetic values, and the live gate reports `SKIP` rather than a false `PASS` |

`tools/smoke_phase1.py` is the reproducible form of this gate: it spawns a real server, uses the real
`src/cli.py` with the break-glass admin token, arms a grant, opens a session, sends real UDP, stops,
kills, sends SIGTERM, then reopens the SQLite file and checks the durable record.

**Live gate result: 30/30 checks passed, 1 skipped.**

Sequence it proves (the same one an operator would use):

```
boots closed  →  device request is 503 closed  →  break-glass admin creates a token
→  admin arms a grant  →  session issued with key/salt/streams  →  50 Hz UDP accepted
→  csv of counters in /api/status  →  stop  →  kill  →  SIGTERM within 20 s
→  SQLite: 1 session (stopped), buckets fully accounted, instrument_samples present,
   audit has client.create / grant.arm / kill, token absent everywhere
```

## Bugs this gate caught (and why the gate exists)

1. **Auto-approved sessions were never registered with the ingest.** The route only called the
   post-issue hook on the *admin approval* path, so every packet of a normal `201` session was
   rejected as `unknown_session` — a silent zero-measurement that looked like a clean run. Fixed by
   moving the hook into `SessionService.issue()`, which every path goes through.
2. **An oversized datagram was discarded by the kernel, not by us, and never counted.** Windows
   returns `WSAEMSGSIZE`/10040 and drops the datagram before `peek()` can reject it. The receive
   buffer is now the full 65 535 B and a too-long error is counted as `reject_oversize`, so it is
   visible instead of vanishing into a log line.
3. **One malformed row discarded its whole write batch.** The writer now rolls back and retries
   row-by-row, so a single bad statement cannot remove the measurements batched with it.

## What this run does not prove

- **The deployment receive path.** Windows' proactor loop cannot `add_reader`, so locally the
  receiver runs its thread fallback. The selector path and `SO_RXQ_OVFL` are exercised only by the
  `linux` job in `.github/workflows/tests.yml`.
- **Python 3.11 specifics.** Local interpreter is 3.13; the image pins 3.11. CI covers it.
- **Anything about the real network path** — that is Phase 1b, and it needs one dedicated UDP port
  open (v4 and v6) before it can run. Dedicated, not 443/udp: see §7a for the reasoning, including
  why sharing the web port would confound an ingress regression with a measurement failure.
