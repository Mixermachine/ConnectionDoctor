# Matrix dry run against a loopback server

**Date:** 2026-12-08 · **Server:** local, `CD_ADMIT_ALL=1`, build `matrix001` · **Client:** this Windows box
**Duration per cell:** 10 s (rate cells 120 s) · **Purpose:** exercise all 31 cells and the report
before any real night, so that a harness bug is found here rather than at 2am.

**This is not network evidence.** Every cell ran over loopback. What it proves is that the machinery
runs, records, resumes and refuses correctly.

## Result

```
total: 31 | valid: 28
invalid: iso-tls-v4, iso-tls-v6, iso-tls-dual -> TLS handshake failed on at least one family
```

The three TLS cells failed **correctly**: the loopback server speaks plain HTTP, so a TLS handshake
to port 443 must fail. They failed for the right reason, which is the point.

Resume works: a second `--all` run skipped the 26 valid cells and re-ran only the invalid and missing
ones.

## Four harness bugs found, all of which would have cost a night

1. **The TLS probe never connected.** It wrapped an unconnected socket, so the handshake never
   happened, `version()` returned `None`, and it reported `ok: true` in **1.16 ms** against a port with
   no listener. A probe that cannot fail is not a probe. It now connects first and requires a real
   protocol version; against `doctor.9d3.de` it reports `TLSv1.3` in ~110 ms, and against a closed port
   it fails.
2. **A preset applied one mode's rate to another.** `preset-meeting` took the maximum across modes and
   asked for audio at 180 Hz, which the server refuses (audio is capped at 50 Hz). All three meeting
   cells were refused at creation. Each mode now keeps its own rate.
3. **The stall watchdog was a fixed 250 ms.** At 1 Hz soak every send looked late: 11 "client-side
   stalls" in a 12 s run, which would have filled every soak cell with false exclusions. It now scales
   with the cadence (3x the send interval), the same rule the clock module needed.
4. **The rate probe asked for something the server refuses by design.** Audio is capped at 50 Hz
   (`MAX_RATE_HZ_MEDIA`) and `load` never auto-approves, so 200 Hz audio could never start. The probe
   now runs on `video`, which is capped at 200 Hz, and the cell says so: it answers "does anything
   throttle at the top of the permitted range", not "4x above nominal audio".

## What the loopback cells showed about the analyser

Every clean cell produced `no residual deficit: there was no silence to attribute` — the refusal, not
an invented verdict.

The `iso-video-dual` cell initially echoed 1299 of 2160 packets on v4 while receiving all 2160, which
looked like downlink impairment under video load. **It was ours.** `echo_max_hz` is documented as a
per-family ceiling but was implemented as one shared token bucket, so two families at 180 Hz (360
replies/s) were cut to 200/s combined and v4 received ~60% of its echoes. A throttle we impose would
have been reported as downlink silence.

Fixed (one bucket per family, plus an `echo_throttled` counter so a throttle can never again be
silent). The same cell after the fix:

```
v4 return_ratio 1.0 | echoes 2160 of 2160
v6 return_ratio 1.0 | echoes 2160 of 2160
server: echo_tx 4320, echo_throttled 0, echo_tx_dropped 0, echo_suppressed 0
```

This is the second time a measurement has been corrupted by a ceiling described as something it was
not; both were found only because a cell was run rather than reasoned about.

## Second dry run — after the analyser fixes, with a replay of every stored cell

Run on 2026-12-08 against a loopback server (`CD_ADMIT_ALL=1`, build `full0001`), 10 s per cell and
120 s for the three rate cells. **31 cells ran; 28 valid; the three `iso-tls-*` failed correctly**
(no TLS listener on loopback).

The point of this run was not the cells, it was the replay: with the server stopped, every stored cell
was re-analysed from its own persisted `server_analysis` and ledger, and the fresh result compared
against the stored one.

```
replay: 21 agree, 0 disagree
cells attributing anything on loopback: none
```

10 cells could not be replayed at the top level, and the reasons differ:

| Cells | Why | Verdict |
|---|---|---|
| `iso-control-*` (3) | `control` has no ingest route; the substitute is an HTTPS probe with no ledger (F2) | by design |
| `iso-tls-*` (3) | TLS handshake probe, no session | by design |
| `par-*` (4) | a parallel cell is a container of lane runs; the ledgers live in `analysis.lanes[i]` | verified separately |

The parallel lanes were replayed by hand and agree (`par-2-split-lane0`: stored `attributed: False`,
fresh `attributed: False`, `not_arrived 0` both). So the evidence is intact; the top-level cell simply
does not own it. Worth knowing before the real run: **a parallel cell is re-checked lane by lane.**

This is the strongest statement available without the line: on a link that delivered everything, the
analyser now attributes nothing, and its stored verdicts survive re-analysis.
