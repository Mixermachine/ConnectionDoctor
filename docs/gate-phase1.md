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
| Zero-delta `rxq_dropped` | **proven on Linux CI** (run 47900857361): `[PASS] SO_RXQ_OVFL delta is detected as a delta, not a boolean` — the kernel counter moved under a saturated 8 KiB buffer. On Windows the honest answer is "unavailable" (`rxq_available: false`), reported as `SKIP`, never as zero |
| Correct rows in SQLite | **`rx + ring_dropped == accepted`**, streams persisted with their spare, salt/HKDF info persisted, audit rows present, plaintext token absent from the database and the audit trail |
| Deliberate burst moves `SO_RXQ_OVFL` as a Δ, not a boolean | **PASS on Linux CI** — gate now **31/31, zero skips**. See "the third bug" below for why the first attempt proved nothing |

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

## CI results (GitHub Actions, run 47900857361)

| Job | Result |
|---|---|
| gate / Linux (pytest + integration + live gate) | **PASS**, gate **31/31, 0 skipped** |
| gate / windows-latest, macos-latest | PASS |
| build-and-push → ghcr.io | PASS (`GITHUB_TOKEN` writes packages on this account; no PAT needed) |
| deploy | stopped at the Secret preflight: `secret connectiondoctor-secrets is missing key CD_HMAC_SECRET in connectiondoctor` |

### Three bugs CI found that a Windows-only run could not

1. **The whole suite never ran.** The repository used git's SHA-256 object format, so commit ids were
   64 hex characters and `actions/checkout` could not resolve them: `couldn't find remote ref <64-hex>`.
   History was replayed into a SHA-1 repository with byte-identical blobs.
2. **Integration tests could not observe the ingest path on Linux.** They were sync functions that
   started the receiver on a throwaway loop. Windows hid it (no `add_reader` → thread fallback), so
   every Linux assertion read `datagrams=0`. The tests are async now, so the selector path is
   exercised on the platform the server actually runs on.
3. **The `SO_RXQ_OVFL` check could never fire.** 6000 × 200 B is 1.2 MB against an 8 MiB buffer,
   drained as fast as Python could send — so `rxq_dropped` was always 0 and the assertion proved
   nothing. `CD_UDP_RCVBUF` is now a setting; the gate sets 4096 B and floods until a deadline.

Point 3 is the one worth keeping: a test that passes for the wrong reason is worse than no test,
because it converts "unproven" into "proven" without changing anything.

## What this run does not prove

- **The deployed receive path.** The Linux CI job proves the selector path and the counter in a
  GitHub runner; it does not prove them on the node, behind Traefik's hostNetwork, with the real
  firewall. That is what the deployed `/api/status` check and the Phase 1b probe are for.
- **Python 3.11 specifics.** Local interpreter is 3.13; the image pins 3.11. CI covers it.
- **Anything about the real network path** — that is Phase 1b, and it needs one dedicated UDP port
  open (v4 and v6) before it can run. Dedicated, not 443/udp: see §7a for the reasoning, including
  why sharing the web port would confound an ingress regression with a measurement failure.
