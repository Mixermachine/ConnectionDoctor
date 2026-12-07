---
title: "Network matrix: 10-minute runs across modes, families, and parallelism"
status: draft
created: "2026-12-07T23:46:01.852Z"
updated: "2026-12-07T23:48:46.915Z"
type: feature
---

# Network matrix: 10-minute runs across modes, families, and parallelism

**Status:** draft — awaiting approval · **Plan type:** feature · **Depends on:** Phase 1b probe (usable token exists, admission armed)

---

## 1. Objective

Turn one 150-second probe into a **repeatable 10-minute-window matrix** that (a) exercises every
mode the server accepts, on **IPv4-only, IPv6-only and dual**, with **parallel sessions**, and
(b) falsifies a named list of hypotheses — including hypotheses about **our own implementation**,
not just the network.

Two outputs, deliberately separated:

1. **Network evidence** — per-second received/sent per family, source-tuple stability, echo return
   rate, gap classification.
2. **Implementation bugs** — every run is also an adversarial test of the ingest path at scale,
   under parallelism, on both families, for 600 s instead of 30 s.

### Non-goals (stated so they cannot be smuggled in)

- **No verdicts.** Phase 2 (loss/jitter/gap analysis, attribution ladder) does not exist. Nothing in
  this plan may print `path loss`, `hard-down`, or `beyond gateway`. The vocabulary is
  `observed` / `not observed` / `client-side gap`, plus raw numbers.
- **No client remediation.** Brief §5 stands: we measure the path, we do not "fix" the laptop.
- **No new server ingress, no DNS changes, no firewall changes.** The matrix uses the existing
  wildcard record and the existing `8443/udp` rule.
- **This is not the shipped client agent.** It is a measurement harness, and it will be labelled as
  such in the repo so nobody mistakes it for Phase 3.

---

## 2. Facts this plan rests on (verified, with locations)

| Fact | Where |
|---|---|
| 7 modes exist: `audio`, `video`, `soak`, `control`, `mapping`, `load`, `ws` | `config/settings.py:30-38` |
| Only 4 carry a UDP stream: `audio`, `video`, `soak`, `load` | `config/settings.py:46` |
| `load` and `mapping` **never auto-approve** | `config/settings.py:49` |
| Rates: audio 50 Hz (40+160 B), soak 1 Hz, video ≈196.9 kB/s, control 2 kB/s HTTPS, ws is TLS, load saturates and does not echo | `config/settings.py:248-266` |
| `families` is per mode request, default `("v4","v6")` | `src/services/sessions.py:71` |
| Session caps: 6 h normal, 25 h soak | `src/services/sessions.py:344-345` |
| `max_sessions` is **concurrent** (popped on stop), global cap 16 | `src/services/sessions.py:453-455`, `:231` |
| Byte budget is checked against the **per-session projection** | `src/services/sessions.py:385` |
| Device route returns **live** ring state only: `rx_total`, `ring_dropped`, `pin.{src_ip,src_port,source_change}` | `src/udp/receiver.py:264-300` |
| After stop, `tracked: False` — history lives only in SQLite | same |
| **No HTTP route exposes `buckets_1s`, `gap_events`, `instrument_samples`, or a session list** | `src/api/routes_sessions.py` (route inventory) |
| **The echo/downlink sender is not implemented**; `receiver.py:14` calls it "a separate" path and no module provides it | `grep -rn echo src/` |
| `echo_suppressed` / `echo_tx_dropped` counters exist in the status snapshot but nothing increments them | `src/state.py:62-63` |
| `protocol.py` fully supports `MsgType.ECHO`, trailer parse, `is_echo()`, `+24 B` sizing | `src/udp/protocol.py:33,53,117,141,159-181` |
| The probe is send-only and never reads a reply | `tools/phase1b_probe.py` (no `recv`) |

**Consequence:** testing "IPv4 and IPv6 with all probes" cannot be done with what exists. It needs a
client-side harness, a downlink path to exercise, and a read API to analyse a finished run.

---

## 3. Decisions

**D1 — Build the harness in `tools/matrix/`, not in `src/`.** It is operator tooling. `src/` is the
server. Keeps the shipped image honest: nothing in `src/` may grow a "send test traffic" function.

**D2 — Implement the echo path in the server before running the matrix.** *(Owner: build now.)*
Rationale: the user's symptom is *sound stops in both directions*; measuring only uplink answers
half the question and would let the report imply the return path was checked when it was not. Echo
is already specified, sized, and MAC-covered — the work is a sender plus rate limiting.

**D3 — Echo reuses the already-bound receive socket for `sendto`, from a dedicated task, never from
the ingest callback.** `receiver.py:14` is an explicit promise ("no I/O … no echo") and it stands:
the callback still only parses and stores. Two refinements found while implementing:

- A **second socket on the same port is not an option**. `SO_REUSEPORT` would load-balance *incoming*
  datagrams across both sockets, so half the traffic would land on a socket nobody reads —
  silently destroying the measurement. Reusing the bound socket also guarantees the reply carries
  the source port the client sent to, which is the only tuple a NAT will let back through.
- The ingest callback stays pure; it enqueues only the fields needed to rebuild the reply.

**D4 — Add admin read endpoints rather than shelling into SQLite.**
`GET /api/admin/sessions` and `GET /api/admin/sessions/{id}/analysis` (buckets, gaps, streams,
instruments, source changes). Justification beyond this plan: the admin console in a later phase
needs exactly these, and analysis that requires `kubectl exec` cannot be reproduced by the user.
Additive, admin-scope only, no change to existing responses.

**D5 — Auto-approve only. `load` and `mapping` are excluded from the matrix.** *(Owner: auto approve.)*
Both never auto-approve, and the alternative was holding an admin token in an unattended runner —
the escalation I was rightly called out for. Consequence: the matrix covers the five auto-approving
modes (`audio`, `video`, `soak`, `control`, `ws`), and the two manual modes remain a documented gap
for a later attended session. `mapping` still runs *inside* `audio` cells as timed silences, which is
where hypothesis H1 actually lives, so the CGNAT question is not lost by this choice.

**D6 — Family isolation is three configurations, not two.** `v4-only`, `v6-only`, `dual`. The dual
run is the realistic case; the single-family runs are the *controls* that make a differential
interpretable. Without them, "v6 lost packets" cannot be separated from "the server is loaded".

**D7 — 10 minutes is fixed, and windows do not overlap.** A 10-minute window gives 600 one-second
buckets — enough to see a stall shape and to survive one transient. Overlapping windows would
correlate samples and make per-second accounting ambiguous.

**D8 — Adversarial packets are tested in CI, not against production.** Tampered MAC, replay,
unknown stream, family mismatch, oversize, 200 Hz flood: these belong in the loopback suite where
they are deterministic and re-runnable. Production runs test *reality*, not malformed input.
Exception: rate-limit behaviour at 200 Hz is run live **once**, because "does the real path throttle
me" is a real question.

**D9 — The runner writes a JSONL ledger locally and records `monotonic_ns` per send.** If the
laptop suspends, monotonic jumps and the runner must mark the window `client-side gap` — never let
our own sleep be reported as path loss. This is the integrity veto applied at the harness level.

**D10 — Every run records the client's own interface name, addresses, and the family actually used.**
Without it a "v6 loss" finding cannot be distinguished from "the client fell back to v4".

**D11 — Stop conditions are explicit and abort the night.** Pod restart (uptime reset), writer
`errors > 0`, `ring_dropped > 0` that is not explained by a saturated rcvbuf, or both families
simultaneously dead for >60 s. Each is a *different* finding, and continuing past it would poison
the remaining runs.

**D12 — Volume is capped and declared before the first packet.** Video is ~200 kB/s/family and echo
doubles it; the matrix is expected to move a few hundred MB each way.

**D13 — The client vantage point is Wi-Fi, and that is recorded on every cell.** *(Owner: this laptop
has WiFi.)* Consequence, stated so no later reader can miss it: **every result is "Wi-Fi plus path",
not "path"**. No cell may be described as a measurement of the internet path alone, and any claim
about the ISP requires a wired run or a second vantage point. This does not make the matrix
pointless — it makes it honest: the user's Teams calls happen on this same Wi-Fi, so Wi-Fi is the
relevant environment. What it cannot do is attribute a stall to the WAN.

**D14 — Multiple iterations, including redeploys, are expected.** The matrix is not one perfect
night: it runs, findings become code changes, the server is redeployed, and the affected cells
re-run. Every result records the deployed SHA plus the pod's uptime, so two iterations can never be
silently averaged. A cell whose deployed SHA differs from the current one is marked `stale`, never
`valid`.

## 4. Phase 0 — Read API and the accounting identity

**Why first:** a run we cannot analyse is a wasted night, and the analysis must be reproducible by
someone without cluster access.

- `GET /api/admin/sessions?limit=` — id, label, modes, started, ended, state, byte totals.
- `GET /api/admin/sessions/{id}/analysis` — `streams`, `buckets_1s` (per stream/family, `rx`),
  `gaps`, `instrument_samples` covering the window, `source_changes`.
- Both `@require_admin`, both read-only, bounded (`limit` capped, buckets paginated by second).
- **Identity test:** for a finished session, `sum(buckets.rx) + ring_dropped == rx_total` and
  `sum(send_ledger.expected) - sum(gaps) ≈ sum(buckets.rx)`. These become assertions, not prose.

**Gate 0:** tests for scope (device token → 403), pagination bounds, and the identity on replayed
fixture data. No live server required.

---

## 5. Phase 1 — The echo (downlink) path

- `src/udp/echo.py`: `EchoSender` owning its own `sendto` socket per family, a bounded queue, and a
  token-bucket limiter (reuse `TokenBucket`). `send_ts_ns` and `seq` are preserved verbatim
  (`protocol.py:7`); trailer appended; `msg_type=ECHO`; `+24 B`.
- Subject to `echo_policy` (`all` / `none` / `sample`); `load` stays `none`.
- Counters that already exist in `src/state.py` are finally meaningful:
  `echo_tx` (sent), `echo_tx_dropped` (queue full), `echo_suppressed` (policy/limit).
- **Must not** touch the ingest callback. Test: with the sender's queue deliberately stalled, ingest
  `datagrams`/`buckets` accounting is unchanged.
- Echo is per session and dies with the session — no echo for an unknown or stopped session.

**Gate 1:** loopback tests — echo arrives, `seq`/`send_ts_ns` byte-identical, MAC verifies over the
longer buffer, exactly one echo per DATA, policy `none` sends zero, a stalled queue increments
`echo_tx_dropped` and never blocks, and a session stop silences it immediately.

---

## 6. Phase 2 — Deterministic fault injection (CI only)

A table-driven suite: for each case, the exact datagram, the expected rejection counter, and the
expected *absence* of side effects.

| Case | Expected |
|---|---|
| Tampered HMAC | `rejected_protocol`, no bucket increment |
| Replayed seq outside window | rejected, no double count |
| Replay inside window, different lane | accepted per lane rules — pinned by test |
| Unknown stream id | dropped, session unaffected |
| **Family mismatch**: v6 datagram for a `families=("v4",)` stream | rejected, **not** counted on v4 |
| Oversize (>1200) | kernel-level `RxTooLarge` → `reject_oversize`, no bucket |
| 200 Hz burst vs 50 Hz nominal | rate-limit behaviour explicit: either accepted and counted, or rejected with its own counter — never silently dropped |
| Two sessions, same source port | no cross-talk: each session's counters sum to its own sends |
| Session stopped mid-flight | subsequent datagrams rejected; ring drained into buckets first |

**Gate 2:** all cases green, each asserting its own counter (not just "an error"), and the parallel
no-cross-talk case repeated with 4 sessions × 2 families.

---

## 7. Phase 3 — The matrix runner

### 7.1 Components

- `tools/matrix/client.py` — protocol-correct sender per mode: builds `DATA`/`BULK`, per-session key
  from the server's session response, `families` respected *strictly* (a v4-only run must bind v4),
  JSONL ledger of `{send_ts_ns, monotonic_ns, seq, bytes, family, session_id, stream_id}`.
- `tools/matrix/receiver.py` — echo receiver: validates MAC, `seq`/`send_ts_ns` match, records RTT
  and echo loss.
- `tools/matrix/run.py` — scheduler: resolves the matrix, requests a session per cell, waits for
  approval when pending, runs the 10-minute window, stops the session, fetches analysis, appends a
  JSON result, resumes after a crash from the JSONL.
- `tools/matrix/analyze.py` — reads results + server analysis into one report: per-second tables,
  per-family differential, source-change count, echo return rate, and the named hypotheses below
  marked `supported` / `not supported` / `not observed`.

### 7.2 The matrix

**A. Mode isolation** — 5 auto-approving modes × 3 family configs = **15 runs**, 2.5 h

| Mode | What it is | Byte/s (per family) | Notes |
|---|---|---|---|
| `audio` | 50 Hz, 200 B | ~10.5 kB | Teams voice analogue; carries timed silences |
| `video` | ~30 fps, bulk | ~197 kB | Teams video analogue |
| `soak` | 1 Hz | ~0.2 kB | stall detector over time, 25 h cap |
| `control` | HTTPS samples | ~2 kB | TCP path sanity |
| `ws` | TLS connection | — | handshake + keepalive only |

Excluded by D5 (never auto-approve, need manual approval): `mapping`, `load`. Documented gap, not
silently dropped. The CGNAT question (H1) is still covered, because `audio` cells contain the same
timed silences that `mapping` exists to pace.

**B. Presets as a client would use them** — `diag`, `meeting`, `soak` × 3 family configs =
**9 runs**, 1.5 h.

**C. Parallelism** — **4 runs**, 40 min

| Cell | Shape |
|---|---|
| P1 | 2 sessions, one `v4-only`, one `v6-only` |
| P2 | 2 sessions, both `dual` |
| P3 | 4 sessions: 2× `v4-only`, 2× `v6-only` |
| P4 | 4 sessions, all `dual` (8 sockets) |

**D. Rate-limit probe (once)** — 200 Hz for 120 s per family, **3 short runs**, ~10 min.
Kept because it needs no approval and asks a real question: does the path or the server throttle.

**Total core matrix: 31 runs ≈ 5.2 h** + ~40 min overhead ≈ **one night with retries**, and the
whole thing is re-runnable after a redeploy (D14).

### 7.3 Hypotheses the matrix is designed to falsify

| # | Hypothesis | Distinguishing signature |
|---|---|---|
| H1 | CGNAT mapping expires during silence | source-change count >0 only after a timed silence, on one family |
| H2 | IPv6 path is worse than IPv4 | per-second loss on `v6-only` where `v4-only` is clean **in the same hour** |
| H3 | **Our v6 ingest is broken** (not the network) | v6 gaps coincide with `ring_dropped`/kernel drops, or with `userspace` clock fallback, or vanish under `soak` at 1 Hz |
| H4 | **Echo path is broken/suppressed** | client sees ~0 echoes while server `echo_tx` climbs |
| H5 | **Parallel sessions cross-talk** | session A's counters move while only B sends; identity broken per session |
| H6 | **Bucket accounting drifts** at 600 s | `sum(buckets) != rx_total` at stop |
| H7 | **Writer backpressure** at video/load rate | `writer_dropped > 0` → apparent loss that is our own |
| H8 | **Family mismatch accepted** | v6 packet counted in a v4-only stream |
| H9 | **Clock source degrades** under load | `kernel_rt` → `userspace` in `instrument_samples` mid-window |
| H10 | Rate limiting silently drops | sends/sec vs `rx` divergence with no rejecting counter |

H3, H4, H5, H6, H7, H8, H9 are **our bugs**, and each has a signature that only appears at 10-minute
scale, in parallel, or on v6 — which is why the matrix exists rather than another 150 s probe.

### 7.4 Every run records

`cell_id`, `started_at` (UTC + local), `duration_s`, modes, family config, client interface name and
addresses, `session_id`, grant id, client ledger path, server analysis JSON, and a `valid` flag with
a reason (`client-side gap`, `pod restart`, `grant expired`, `approval timeout`).

**Gate 3 (⏸️ pause here):** one `audio` × `dual` × 600 s run, fully analysed, report rendered, and
all ten hypothesis rows marked. Nothing else runs until that artifact exists and is reviewed — a
matrix run whose analysis is wrong wastes the night and, worse, invents findings.

---

## 8. Phase 4 — Overnight orchestration

- Order: mode isolation, then presets, then parallelism, then the rate probe. No cell needs an
  approval, so the night is fully unattended (D5).
- Pre-flight: `uptime_s` recorded, admission state `armed`, grant `ttl_s ≥ 8 h`, `max_sessions ≥ 4`,
  byte budget sized from §7.2 (≈1 GB), `allow_soak` set, and the deployed SHA recorded so every
  cell can be marked `stale` if the server changes mid-matrix (D14).
- Between cells: 30 s idle, re-check `/api/status`; abort on any D11 condition.
- Repo frozen for the duration: **no pushes** — a pod restart invalidates every run in flight and
  clears the grant (process-lifetime state, `src/services/sessions.py:227`).
- A single `session` per cell, stopped before the next begins, so per-second attribution is never
  ambiguous.

---

## 9. Phase 5 — Analysis and report

`docs/matrix-runs.md`, one section per cell, plus a summary table:

- Per family: sent, received, echo returned, gaps >100 ms, longest gap, source changes.
- **Differential table: v4-only vs v6-only vs dual**, same hour, same modes.
- Hypothesis table with `supported` / `not supported` / `not observed` and the evidence that decided it.
- Separately: **implementation-bug ledger** — every counter that moved unexpectedly, with the run
  that moved it.
- Explicit limitation block: no Phase 2 grading, Wi-Fi vs Ethernet unrecorded if not instrumented,
  ISP-side path unknown, single vantage point (this LAN).

---

## 10. Verification

| Check | How |
|---|---|
| Read API bounded and admin-only | tests: device → 403, `limit` clamped, pagination |
| Echo does not touch ingest | stall the echo queue, assert ingest accounting identical |
| Echo fidelity | `seq`/`send_ts_ns` byte-identical, MAC over 24 B longer buffer |
| Fault injection complete | each case asserts its own counter and no side effects |
| Family strictness | client refuses to send v6 when `v6-only` was not bound |
| Client-side gap detection | suspend simulation via mock monotonic jump → window marked invalid |
| Accounting identity | `sum(buckets) + ring_dropped == rx_total` per session, all 40 cells |
| Reproducibility | analyzer runs on the stored JSON alone, no cluster access |

---

## 11. Risks

| Risk | Mitigation |
|---|---|
| Analysis mistaken for a verdict | vocabulary rule (§1), no Phase 2 naming, explicit limitation block |
| Our own bug read as network loss | H3/H6/H7/H9 signatures + identity assertions per run |
| Laptop sleep corrupts a window | monotonic watchdog → `valid: false`, D9 |
| A push during the night | repo frozen, deploy watchers stopped before start |
| Wi-Fi vantage point mistaken for the path | D13: every cell records the interface; report says "Wi-Fi plus path" |
| Two iterations silently pooled | D14: every cell records deployed SHA; mismatched SHA ⇒ `stale` |
| Volume surprises the owner | declared in §7.2 before the first packet |
| Grant expires mid-matrix | TTL ≥ 8 h, checked between cells |
| Matrix picks up a transient ISP event | 3 family configs in the same hour, not across days |

---

## 12. Owner answers (resolved before implementation started)

1. **Build the echo path now.** → D2.
2. **Auto-approve only.** → D5; `load` and `mapping` excluded from the matrix, documented as a gap.
3. **Wi-Fi laptop.** → D13; every cell is "Wi-Fi plus path" and says so.
4. **Multiple iterations with redeploys.** → D14; deployed SHA recorded per cell, mismatches are
   `stale`.

Still open, but not blocking: whether a wired night is worth running later as a second vantage
point, and whether an attached session should cover `mapping`/`load`.