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

## F6 — a datagram could name a family its stream never declared

Found by the fault-injection suite (H8 in the plan). `Ingest.handle` appended to rings keyed by
`(session, stream, family)` without checking that the arriving family was in the stream's plan.

Consequence: a v6 datagram on a `families=("v4",)` stream was **counted under v6**. The v4-only and
v6-only cells are the *controls* that make the differential interpretable; with this bug they are not
controls at all, and a stray packet silently contaminates the comparison the whole matrix exists to
produce.

Fixed: the shape a session was issued (`stream_id`, `family`) is built once at `track()` and checked
before pinning — deliberately before, so a wrong-family packet cannot create a pin that the downlink
would then use. Counter: `family_mismatch`.

## F7 — a datagram could invent a stream

Same suite, same step. A `stream_id` that was never allocated created a ring and was counted.

Consequence: a client bug, or anyone holding a valid session key, could create phantom streams that
inflate the session total and break per-stream attribution — the numbers would look plausible and be
wrong.

Fixed by the same shape check. Counter: `unknown_stream`. Both are now pinned by tests that assert
the *absence* of the side effect, not just the presence of the counter.

## F8 — the echo ceiling was documented per family, implemented per process

`echo_max_hz` says "replies per second per family". The sender held **one** token bucket, so two
families at 180 Hz (360 replies/s) were cut to 200/s combined and v4 received ~60% of its echoes.

The consequence is not a slow echo path, it is a false finding: the analyser sees missing echoes and
would report downlink silence that we caused. Caught only because `iso-video-dual` was run and its
return ratio was not 1.0 on a loopback link.

Fixed with one bucket per family, plus `echo_throttled` so the throttle can never again be silent, and
a consumer in `compose`: any throttle or drop makes the downlink **unobserved**, never silent, and the
`down` leg says so too.

## F9 — a partial final second was counted as non-arrival

The server flushes one-second buckets; the analysis is fetched mid-second, so the final bucket holds a
fraction of its packets. Comparing a whole run's sends against it produced **15–16% "not arrived" on
loopback**, where nothing was missing.

Arrival is now compared only over whole seconds the server finished, and sends outside that window are
reported as **excluded** — not observed missing, simply never looked for. The window rule is the same
as the analyser's boundary rule: never carve a window shorter than three seconds.

## F10 — the arrival figure and the per-family "short" test disagreed

One payload reported `not_arrived: 0` and `axis_a: path` at the same time. The arrival comparison used
the completed window; the per-family shortfall test used raw totals. Two answers to one question.

Both now come from one windowed count, so the verdict cannot contradict its own evidence.

## F11 — a fixed 250 ms hole threshold made a 1 Hz cadence look like a stop

`_ledger_coverage` used a constant 250 ms. Every interval of a soak cell is 1000 ms, so a clean soak
run was reported as `client-send-stall` — our own configured cadence described as the client not
sending.

The threshold now scales with the cell's own median spacing (3×, never below 250 ms). This is the
third place the same mistake appeared: the stall watchdog (F5) and the clock module's cadence check
needed the identical fix. **A threshold that does not know the cadence will always be wrong for some
mode.**

## F12 — stored results dropped the evidence they were derived from

`CellRun.as_dict()` persisted the analysis but not `server_analysis`, so a stored cell could not be
re-analysed and a disputed figure could not be re-checked. F9, F10 and F11 were all found by replaying
one stored cell; none of them would have been found by reading the code or by trusting a green run.

The rule that follows: **a result must carry the evidence, not only the conclusion.**

## F13 — the schema promised per-bucket jitter and gap, and nothing ever wrote them

`buckets_1s.jitter_p50_ms` and `max_gap_ms` exist in the schema and are read by the dashboard, but no
code in `src/` writes either column. Every real session therefore shows `unobserved` for both.

**Fixed.** The counter already received both timestamps and discarded them. It now records, per second:

* `jitter_ms`, `jitter_p50_ms`, `jitter_p95_ms`, `jitter_p99_ms` from the RFC 3550 quantity
  `D = (arrival - send)` differenced against the previous packet, so an unsynchronised client clock
  cancels instead of appearing as enormous jitter;
* `max_gap_ms`, the longest silence **ending** in that second. It is kept across the bucket boundary
  on purpose: resetting the delta at the boundary made a 1 s silence invisible in every bucket.

Verified on loopback: jitter 0.04–0.11 ms, `max_gap_ms` 20.8 ms at a 50 Hz cadence, and a deliberate
1 s silence showing as 1020.8 ms in exactly one bucket. A second holding a single packet reports
`None` for all of them -- one arrival has no interarrival delta, and 0 ms would be an observation that
was not made.

## F14 — `gap_events` is never written, so "0 gaps" was a claim we could not make

`q_insert_gap` is defined in the repository and **called from nowhere**. The table is empty for every
session in production.

The dashboard initially rendered `gaps: 0` for such a session, which reads as "no gaps occurred" when
in fact gaps were never recorded — the exact overstatement PROJECT-BRIEF §5 warns about, produced by
the screen that is supposed to prevent it. Now:

* no gap rows at all → `count: null` with `"absence of gaps is not observed"`;
* any gap row → the recorder is proven active, so a per-mode `0` is a real answer.

**Fixed.** `Ingest` now keeps one `SequenceTracker` per (session, stream, family), fed on each
accepted packet (arithmetic only, no I/O), and `_persist_gaps` writes the rows at session stop, before
the plan is forgotten. Verified against a real server: a 1 s wall-clock silence produced exactly one
gap row and the dashboard reported `audio: 1, video: 0`.

One thing that test taught, and it is the design working as intended: skipping *sends* without pausing
produced **no gap at all**. There was a hole in the sequence numbering but no silence in time, and a gap
is an observed silence, not a missing sequence number -- a client that stops sending has not created
evidence about the path.

## F15 — the nominal rate is not a per-second threshold

The first live `stall-timeline.md` said **"9 seconds short of expected"** for a run that sent exactly
its configured rate. Two separate mistakes stacked:

1. a granted-but-unused stream (video, 180 Hz) was added to the target, so every second looked short
   against 230/s while only audio was sending;
2. even with that fixed, a healthy 50 Hz second holds 48–50 packets, so comparing against the nominal
   50 marked almost every second short.

The document now marks a second short **only** against a per-second expectation the server actually
recorded. When it recorded none, the line reads `not compared` with the reason. An invented threshold
produces invented faults, and this document exists to be attached to a complaint about a real one.

## F16 — `q_set_session_state` was never called, so every session stayed `active` forever

The statement existed in the repository and nothing invoked it. In the database, a session that
finished an hour ago still said `active`.

Consequences, all of them load-bearing:

* **retention could never prune anything** — every finished session still looked in progress, so the
  age rule matched nothing and the size cap could never be enforced;
* the console listed finished runs as live, and `active_sessions` counted history;
* the dashboard marked finished sessions `PROVISIONAL`, because that marker keys off `state`.

Fixed at the service, which owns the writer: `stop`, `kill` and `expire_sessions` now persist the
terminal state. Verified against a real server — the row reads `stopped` with a `closed_at`, and a
prune afterwards removed it.

## F17 — the child tables have no foreign key, so a session delete orphans the data that matters

`streams`, `registrations` and `session_keys` declare `ON DELETE CASCADE`. `buckets_1s`, `gap_events`
and `send_ledger` declare **no foreign key at all**.

A retention built on `DELETE FROM sessions` would therefore delete almost nothing of substance, report
success, and leave the database growing — the size cap unreachable and nobody the wiser until the disk
filled. Retention now deletes children explicitly, in one transaction, and the size cap is enforced
against real page accounting (`(page_count - freelist_count) * page_size`, re-measured after each
deletion) rather than an invented per-session byte estimate.

Verified: pruning one session removed its 5 bucket rows with it, and every child table was empty
afterwards.

## F18 — the client reserved the expected reply *after* sending, so fast replies were discarded

The client records "I expect a reply for (stream, seq)" so that a returning echo can be matched to its
send. That reservation happened **after** `send()`, and the server can echo in tens of microseconds on
a fast path. A reply arriving first found no entry: it was counted `echo_unknown` and thrown away, the
reservation then leaked, and the send appeared to have no reply at all.

Measured on loopback with the client's own agent: **10 of 608 replies were unmatched (1.6 %)**, and the
downlink therefore looked worse than it was. On a slower path the race is rarer, which is the worst
possible behaviour: the error would appear only on the good runs.

Fixed by reserving before sending, and undoing the reservation when the send itself fails. Same run
afterwards: **608 sends, 608 echoes, 0 unknown, 0 sends without a reply.**

Unmatched replies are now written to the ledger as `echo_unknown` rows instead of only being counted.
A reply we cannot match is evidence — of a duplicate, of a race, or of a bug — and a counter nobody can
trace afterwards is how this one stayed invisible.

## F19 — `STALL` and `DEGRADED` are defined states that nothing ever sets

`verdict.STATES` lists eleven states, and `is_network_finding` returns true only for `STALL` and
`DEGRADED`. No client code path produces either. Verified by running the real agent:

* during a run it publishes `OK` on every tick, with counters and a session layer;
* at the end it publishes `STOPPED`;
* a suppressed run (`--demo-drop 3`) still ends at `STOPPED`, with `A:client-send-stall` in the verdict.

So `is_network_finding` is **always false in practice**, and an owner watching the UI during a Teams
call sees `OK` while the line is stalling. The verdict arrives only after the session ends.

That is not a false statement — the UI never claims a network finding it cannot support — but it is a
silent absence, and the plan's §4.9 five-state model implies the states are reachable.

What a live state may and may not say, before anyone implements it:

* **may** report a locally observed fact: "sending, and no echo has returned for N seconds";
* **may not** call that a network finding, because the cause could be our own echo path, a server
  throttle (`echo_throttled`), or a client that stopped reading;
* therefore a live `DEGRADED` would have to carry `is_network_finding: false` and a note saying
  attribution is pending — otherwise the UI would display exactly the overstatement this project
  exists to prevent.

**Addressed without changing the state.** During a run the agent now counts consecutive ticks with
sends going out and no reply coming back; after five (so a single slow second cannot fire it) it
publishes `downlink_silence_s` as a counter and two notes: what was seen, and that attribution is
pending. The state stays `OK` and `is_network_finding` stays false, because the cause could be the
path, our own echo path, a server throttle, or a client that stopped reading.

Verified through the real agent against a real server with echo suppressed:

```
state: STOPPED | is_network_finding: False
downlink_silence_s: 12
  note: no echo has returned for 12 s while sending: the downlink is unobserved in that window
  note: attribution pending: this is an observation, not a finding about the path
```

and the analyser's own verdict for the same run agrees: `unobserved leg(s): down -- this verdict says
nothing about which direction failed`.

Two details that had to be right: the note clears when replies resume (a note that never clears trains
the reader to ignore it), and it never fires for a session that did not ask for echo, because "no
replies expected" is a configuration, not a silence. Also fixed: the stop handler replaced the notes,
deleting the observation at the moment the run ended — exactly when someone reads the file.

## F20 — the UI had no focus styles, no live region, and no interactive controls at all

Measured on the shipped assets: `index.html` contained no `button`, no `input`, no `role=` and no
`aria-live`; `app.css` had no `:focus-visible` rule anywhere. The page rendered state and was readable,
but a keyboard user had no focus cue and a screen reader was told nothing when the state changed.

Added: a skip link, one `role="status"` region that is `aria-live="polite"` and `aria-atomic="true"`
and fires only on a state **transition** (a region that speaks every second is worse than none), a
`:focus-visible` outline that is never removed without a replacement, and the announcement text is the
state word plus its explanation, not a changing number.

`tools/a11y_static.py` enforces ten of these structurally and runs in CI. It states its own limit in its
output: it cannot verify how a focus ring looks or how a screen reader sounds, and it does not claim to.

**The chart followed.** `chart_logic.js` (buffer, window, segmentation, summary) and `charts.js`
(drawing and controls) with four real `<button>`s: pause, zoom in, zoom out, reset. Fixed 140 px band,
so nothing shifts under a reader when a number changes.

Two rules in the logic, both tested: cumulative counters are stored as per-second deltas (a chart of
cumulative counters only goes up and hides every stall), and **a gap is drawn as a gap** -- the
segmentation splits the series at a missing second instead of drawing a straight line through time
nobody measured. A single measured second is still drawn, because dropping it would make the chart
disagree with the gap list.

The logic is verified under `node --test` (ten tests, run locally and skipped where node is absent).
The drawing itself is **not** claimed as verified: that needs a browser and a person, and the tooling
here says so rather than implying otherwise.

## F21 — a two-second blackout on one family was invisible to the family differential

Found by testing **sensitivity** for a change: planting a fault and requiring the analyser to find it,
rather than planting nothing and requiring silence.

Evidence: v4 sent 50/s for 20 s with two seconds arriving as zero, while v6 flowed normally throughout.
The verdict said `axis_a: path` — correct — but `axis_c: n/a` and `scope: n/a`, so the one axis built
for the ISP conversation ("this address family stopped, the other did not") reported nothing.

The cause: `family_flowing` is `received[f] > 0` over the whole run. It answers "did anything ever
arrive on this family", which stays true across a two-second blackout. The differential needs a
per-**second** comparison.

`_family_impairment` now compares the families against each other second by second: a family is
impaired when it recorded zero in a second while another family recorded something. Same case after
the fix: `axis_c: family-specific`, `scope: V4-ONLY`.

Two properties that make the rule trustworthy, and they are the reason it needs no threshold:

* it compares the two families against **each other**, so no expected rate has to be invented;
* if the client stopped sending, every family is zero and **nobody** is flagged — the differential
  cannot blame a family for our own silence.

Specificity was re-checked afterwards with the full 31-cell loopback matrix.

## F22 — a downlink that stopped mid-run was reported as `flowing`

Same class as F21, one layer over. The `down` leg was decided by `echoes[f] == 0` -- "did any reply
ever arrive on this family" -- so replies that stopped eight seconds into a twenty-second run left the
downlink reading `flowing`.

That is the half-open case the owner actually experiences in a Teams call: they keep talking, they hear
nothing, and the instrument says the downlink is fine.

A downlink silence is the same kind of object as an uplink one: an absence in TIME. `_downlink_silence_ms`
measures the longest gap in reply arrivals -- including the tail, from the last reply to the last send,
which is the silence that matters most and is invisible without that line -- against the threshold the
gap module already uses (`max(100 ms, 3 x median spacing)`). No new number was invented.

It also had to be measured *before* the quiet-path short-circuit, because a downlink silence has no
count deficit and no uplink silence: the short-circuit returned "no residual deficit" without ever
looking at the replies.

Same case now: `up: flowing`, `down: silent`, and the note says
"the reply stream stopped for 12000 ms while sends continued".

## F23 — `up: unobserved` for an uplink that demonstrably flowed

Found while fixing F22. The up leg could only ever be `silent` or `unobserved`, so a run where every
send arrived still reported `up: unobserved`, and the verdict's own notes said "unobserved leg(s): up,
down" about a session whose uplink was measured and fine.

Being wrong in the modest direction is still being wrong, and it is the more insidious of the two: a
reader learns to skip the leg fields because they never say anything positive. The leg now reports
`flowing` when sends were received and nothing was short.

The quiet path still reports nothing at all -- a short-circuit with no legs -- which is stronger than
legs saying `unobserved`.

## F24 — a slow line produces numbers and no verdict, and that is correct

Recorded as a *limitation*, not a bug, after testing the two remaining shapes.

A **gradual ramp** (50 → 40 → 30 → 20 → 10 → 0 per second) is detected exactly like a cliff: the ledger
says the client sent, the server says it did not receive, and the verdict is `path`. Good.

A line that delivers **every packet** with heavy interarrival variation produces no verdict at all —
only the reported numbers (`jitter_p50_ms`, `jitter_p95_ms`, `max_gap_ms`). Phase 2 classifies
silences; there is no defensible jitter threshold, and inventing one would produce findings nobody can
argue with an ISP. The verdict being silent there is the honest answer, and it is now pinned by a test
so it cannot be mistaken for coverage.

What that means for the owner: if the call sounds bad and the tool reports flowing, read the jitter
columns. That is the evidence. It is in `docs/runbook.md` under known limits.

## F25 — one ring drop early in a run vetoed a real path fault later in it

The integrity veto summed our own drops across the **whole run**. So five datagrams lost to a ring
overflow in second 2 turned a genuine two-second path blackout in seconds 18-19 into
`instrument-uncertain`. Sixteen seconds apart, no causal connection, and the fault disappeared.

On a ten-minute run that is the worst possible failure: one instrument hiccup at minute two would hide
every real stall after it, and the report would look cautious and reasonable while doing so.

Integrity is now per second: a drop is counted only in a second that is itself short of what the client
sent. Where the shortfall cannot be localised (no ledger, unclosed ledger, no sends) the whole-run sum
is used, because without attribution the conservative answer is that the drop might explain it.

## F26 — the arrival comparison assumed the client's clock and the server's clock agreed

Found while testing F25 with a deliberate three-second offset between the two clocks. Every send fell
outside the server's window, the comparison found nothing to compare, and the run reported **no
residual deficit** -- a real fault would have been reported as a quiet run, purely because two machines
disagreed about the time.

The window is now expressed in elapsed seconds on each side, from each side's own first observation.

That exposed a second, subtler error: buckets are server wall-clock seconds, sends are client-stamped,
and the first send sits a fraction of a second inside the first bucket. Comparing "sends in [0, n)"
against "buckets 0..n-1" then shows a deficit of `rate x that fraction` -- measured at 8 packets out of
300 on a real engine run that delivered everything.

The fix is to give away the **first and last second on each side**. Both edges are exactly where the two
clocks disagree, so discarding them removes the disagreement instead of estimating it. The cost is real
and stated: a silence at the very start or end of a run is not counted by this comparison -- which is
why the gap list, not the window, is the authority on individual silences.

## F27 — one packet short out of 23 800 was reported as a path fault

Caught by the matrix immediately after F26, which is the only reason it was caught at all.

Evidence from the `rate-dual` cell on loopback: `sent 23 800, received 23 799`, and the verdict came
back `axis_a: path`, `up: silent`. One packet. 0.0042 %.

`short` was a bare `received < sent`. That is not a measurement, it is a coin flip that lands on
"fault" for any long run, because a few packets per run always cross a second boundary. Every real
24000-packet run would have claimed a path fault.

A deficit is now graded in **time**, using the threshold this project already applies to silences:
`max(100 ms, 3 x the stream's spacing)`.

| case | deficit | verdict |
|---|---|---|
| 1 packet missing at 200 Hz | 5 ms | not a finding |
| 30 packets missing at 50 Hz | 600 ms | path |
| 2 seconds missing at 50 Hz | 2000 ms | path |
| 1 packet missing at 1 Hz | 1000 ms | path |

The rule reads the same in every row: the comparison is in the unit the verdict is about. No new number
was introduced, and the 1 Hz row is the one that shows why counts alone cannot work -- one packet there
is a whole second of silence.

Re-analysis of the stored cell after the fix: `attributed: False`, "no residual deficit".

## F28 — a freeze before the fault excused the fault

The fourth and (so far) last instance of one shape: a whole-run summary standing in for a moment.

`worst_stall_ms` was `max(late_ms)` over every machine stall in the run. A 2.5 s freeze in second 2
therefore turned a genuine path blackout in seconds 18-19 into `client-machine-sleep-or-freeze`. The
freeze had already happened, the ledger was intact afterwards, and the later silence belonged to
somebody else -- but the verdict blamed the machine and stopped there.

A stall is now localised to its own span, in the client's monotonic clock, and counted only where it
overlaps a second that is short of what the client sent. Same rule as the drops in F25, and it shares
one notion of "affected second" (`_shortfall_offsets`) so the two vetoes cannot drift apart.

Where the shortfall cannot be localised -- no ledger, unclosed ledger, no sends -- the whole-run maximum
still stands. Without attribution, the conservative answer is that the freeze might explain it.

Both directions are pinned: a freeze in second 2 no longer excuses a blackout in second 18, and a freeze
*inside* the affected window still wins.

### The pattern, named

F21, F22, F25 and F28 are the same defect four times: **a whole-run test answering a per-second
question.**

| field | whole-run form | what it hid |
|---|---|---|
| `family_flowing` | `received > 0` | a two-second blackout on one family |
| `echoes == 0` | any reply ever arrived | a downlink that stopped mid-run |
| `ring`/`rxq` sums | every drop in the run | a real fault 16 s after an unrelated drop |
| `worst_stall_ms` | the longest stall anywhere | a real fault 16 s after a freeze |

The lesson is specific and worth keeping: any place the analyser summarises a run before asking about a
moment is a candidate for the same bug. The remaining such summaries are deliberate (the arrival window,
the whole-run totals for the size of the deficit) and are now stated with the reason.

## F29 — `hard-down` and `half-open` are implemented and unreachable

`decide_mode` is well tested in isolation: `hard-down` needs a failed fresh probe **and** a `ws`
timeout, `half-open` needs a `ws` timeout with the other family alive. Both rules are right.

But `compose` passes an empty `ModeEvidence()` on every path, so the fifth field is structurally `n/a`
or `not-observed`. Neither verdict can ever appear, whatever the evidence says.

The inputs are genuinely absent, not merely unwired: `ws` has no server-side implementation (F1, one of
the two cells the matrix records as unimplemented) and the fresh probe is performed by the client. So
this is not a bug to fix today -- it is a gap to state.

Two things were wrong and are now correct:

* `docs/runbook.md` **listed both verdicts in the table of what a verdict proves**, which told the
  reader they might see one. They now say plainly: not produced by this version, and why. A report that
  never shows a signalling verdict is not a clean bill of health for signalling -- it is a report that
  did not measure it;
* a test now pins the fifth field to `n/a`/`not-observed`, so the day someone wires `ws` through it
  fails and forces them to feed the evidence, rather than leaving a verdict string that looks available
  and never appears.

## F30 — a hole in our own bucket table was reported as a path fault

`writer.submit` returns False when its queue is full, counts the row in `writer_dropped`, and moves on —
by design, the receive path must never block. The consequence is a hole in `buckets_1s`.

The analyser then read that hole as "the server received nothing in that second" and produced
`axis_a: path` with `is_network_claim: True` -- on a run whose `sent` and `received` were **300 and
300**. The counts agreed, and the verdict still blamed the path, because of two seconds of missing
evidence.

The distinction is the one this whole project is built on, inverted: a second with **no bucket at all**
is `unobserved`, not silent. The timeline now says so, and reads:

* client sent nothing -> our silence, counted as `client_silent` whether or not a row exists;
* client sent something, no bucket exists -> **unobserved**, skipped;
* client sent something, bucket says zero -> `server_silent`, the real finding.

Verified both ways after the fix: two missing buckets produce "no residual deficit", and a two-second
zero-rx burst still produces `path`.

That makes `writer_dropped` the one remaining instrument counter that never reaches a verdict -- it is
in `/api/status` and a human can see it, but the analysis cannot. Recorded as the next gap rather than
fixed here, because the fix is the same shape as the others and needs its own test pair.

## F31 — a 100 ms hiccup in replies became a path claim

Run 8 of the matrix produced one attribution: `preset-meeting-dual`, `axis_a: path`, with

```
sent 2070, received 2070, not_arrived 0, timeline: 0 silent seconds
```

Nothing was deficient. The claim came from `_downlink_silence_ms`, which found a single **100.9 ms**
gap in echo arrivals against a 100 ms floor -- by 0.9 ms.

Two things were wrong with how that number was produced:

* the median spacing was computed across echoes from **two different streams** (50 Hz audio and 180 Hz
  video interleaved), so it described neither lane;
* even measured per lane, a ~101 ms gap appears once per ten-second loopback run: it is a scheduling
  hiccup in our own receive loop, not a stall.

The verdict now requires an echo silence of at least **one second**, and that is a deliberate,
documented choice rather than a hidden constant: the verdict grades the symptom the owner reports -- a
call that stops -- and that is measured in seconds. A sub-second hole is jitter, and it is already
reported in `jitter_ms`, `max_gap_ms` and the gap list.

Both directions are pinned: a 120 ms hole produces no verdict, a twelve-second stop still produces
`down: silent`.

This is the fourth false positive found by re-running the matrix, and the third where a rule I had just
written behaved reasonably in isolation and wrongly against real evidence.

## F32 — `writer_dropped` was visible and never consulted, and `attributed` contradicted the axis

F30 left one counter unconsumed: `writer.submit` drops rows when its queue fills, and `writer_dropped`
sat in `/api/status` for a human to notice. Nothing in the analysis read it.

A dropped *bucket* is now harmless (F30 treats the hole as unobserved), but a dropped **send-ledger**
row makes `sent` too low, which **hides** a deficit. A rule that can only produce a false negative has
to veto rather than answer, so a non-zero writer drop during the cell now means: the stored evidence is
incomplete in an unknown place, and the cell is `instrument-uncertain`.

Wiring: `components.writer.dropped` in `/api/status` -> the runner's before/after delta (the same shape
F8 gave the echo counters) -> `Integrity` -> axis 0.

While testing it, a second contradiction appeared: the veto set `axis_a: instrument-uncertain` and the
payload **still said `attributed: True`**. The flag was a bare literal. It now agrees with the axis --
"uncertain" and "attributed" in the same breath is not a state the instrument should be able to report.

Both are pinned: a cell with writer drops that would otherwise be a finding reports `instrument-uncertain`
with the reason, and `_echo_counters` is asserted to read the writer field, because the middle of a
three-step wiring is the step that silently stays disconnected.

## F33 — `flush()` said "written" a moment before it was

CI failed on `test_phase1_loopback.py::test_the_session_row_and_its_streams_are_persisted` with
`session is None`. It passed three times locally, which is exactly when "flaky" is the tempting and wrong
answer.

`Writer.flush` waited for `queue.empty()`. The worker **dequeues an item before executing it**, so an
empty queue means "nothing waiting", never "everything stored". Between dequeue and `COMMIT` there is a
window, and under CI load it is wide enough for a reader to arrive inside it.

Not a flaky test, then: a completion claim that was not true, in the component every test and the
shutdown path trusts. Same class as F30/F31, one layer below the analyser -- an answer that arrives a
moment too early and is believed because it is phrased like a result.

Fixed with sequence numbers: `submit` assigns one, the worker records the highest finished number, and
`flush` waits for the number that existed **when it was called**. Rejected rows are marked finished too;
waiting for a row that will never commit is the opposite error.

The test reproduces the race on purpose -- a 400 ms slow write, flush called while the item has already
left the queue and the commit is still ahead -- and asserts first that the item left the queue, otherwise
the race was never reproduced and the test proves nothing.

Verified afterwards by matrix run 11: 31 cells, 28 valid, nothing attributed, nothing uncertain.
