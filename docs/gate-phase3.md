# Gate: Phase 3 client agent, run on loopback

**Date:** 2026-12-08 · **Server:** local, `CD_ADMIT_ALL=1` on 127.0.0.1:18181, build `gate0002`
**Client:** this Windows box, agent CLI, v4 only, 50 Hz audio, 25 s sessions
**Why loopback:** the gate is about the *ladder's* behaviour under known faults, not about the path.
Running it locally makes each fault exactly reproducible; the internet is not needed to prove that a
client-side silence is not reported as a network fault.

## What the gate requires

| Requirement | Result |
|---|---|
| A 3 s induced sender suppression produces `client-send-stall`, not a network verdict | **PASS** |
| A killed sender produces `insufficient-attribution`, not a network verdict | **PASS** (unit fixture: ledger without a `close` marker) |
| The verdict file updates at 1 Hz throughout | **PASS** (state republished every second) |
| A closed server renders as `CLOSED`, not as an error | **PASS** |
| Timing floor recorded per OS | **PASS** — measured on this machine: 200 ns resolution, 26 us loopback p50 (win32/AMD64), embedded in every verdict |

## Evidence, verbatim

```
$ python -m client.connectiondoctor_agent.cli run --server http://127.0.0.1:18181 \
    --duration 25 --demo-drop 3 --udp-port 18443 --families v4
state: STOPPED
verdict: A:client-send-stall B:n/a C:n/a up:silent down:flowing mode:n/a scope:n/a
  - the session reached its planned duration
  - the ledger has no entries for the missing range, but the sender was alive
  - no path mode is reported: axis A is not a path finding
  - the send ledger has a 3027 ms hole: the client was not sending for part of the window,
    so that silence is ours
  - this attributes the run's total deficit, not each silence inside it
```

A 3 s suppression is measured as a **3027 ms hole**, attributed to the client, with `mode:n/a`
because axis A is not a path finding.

## Four bugs the gate found, in the order they appeared

1. **The ledger treated "exists" as "covers the missing range."** A client that stopped sending has a
   perfectly valid ledger with a hole; the ladder would have said `path`. Coverage is now measured
   from send timestamps.
2. **The pacer repaid skipped slots.** After a 5 s suppression it emitted a **300-packet burst**,
   which would have been read as a rate spike by the very measurement the suppression instruments.
   The schedule now re-anchors instead of back-filling.
3. **The suppression window started at t=0**, so it left no *interior* hole and the timeline
   comparison could not see it. Warm-up first, then the gap.
4. **The analysis was fetched before the writer flushed**, producing a small deficit that the ladder
   correctly called `path` — a verdict manufactured by our own flush timing. The agent now waits for
   the flush.

A fifth was found while adding the second gate case: **the ledger had no closing marker**, so a
killed sender and a clean stop produced identical files. It now records `{"t":"close"}`, and an
unclosed ledger cannot support a path claim.

## The local UI

`connectiondoctor-agent ui --state state.json --ui-port 8765` serves the page at
`http://127.0.0.1:8765/`. It renders `state.json` and nothing else, and refuses three things on
purpose:

- **a non-loopback bind** (checked at startup, not warned about) -- the page shows a device's
  diagnostic state and must never be reachable from the network;
- **any file outside its own directory** (traversal returns 404);
- **any external dependency** -- no CDN, no webfont, `default-src 'self'`, because a page that cannot
  load when the network is broken is useless exactly when it is needed.

Verified: `index 200`, `app.css 200`, `app.js 200`, `../credentials.py 404`, and the CSP header
present on every response.

## What this does not prove

- Nothing about the internet path. That needs the real server and a real grant.
- The floor was measured on this machine (`win32/AMD64`, 200 ns resolution, 26 us loopback p50).
  macOS and Linux floors are not measured here and will be recorded when the agent first runs there.
- The `ws` and `control` modes still have no server implementation (see `matrix-findings-so-far.md`).

## Platform behaviour: reported, not assumed

`--keep-awake` asks the OS not to sleep and records whether it was **granted**; the sender's thread
priority is raised best-effort and its outcome is recorded. Both matter because the failure they
prevent is silent:

- an agent that believes it is awake while the machine sleeps files its own suspend as a network fault;
- a sender that loses the CPU looks like a `client-send-stall`.

Measured on this machine: `SetThreadPriority(ABOVE_NORMAL)` **returned 0**, i.e. priority was *not*
raised. The verdict says so rather than leaving a send stall unexplained.

The gateway probe is **TCP**, not ICMP: raw ICMP needs privilege, and a probe must state what it
measured. On this machine the default gateway is a link-local IPv6 address and TCP/443 answered in
49 ms, so axis B can distinguish "this side of the gateway" from "past it" without a raw socket.

## Wi-Fi telemetry, and the permission it needs

`client/connectiondoctor_agent/wifi.py` samples the local radio: Windows via `netsh wlan show
interfaces`, Linux via `iw` then `/proc/net/wireless`, macOS via `airport -I`. Parsers are tested
against real output in three languages; absence is `None` with a reason, never a zero.

**What this machine actually reports:**

```
wi-fi: unobserved (Windows requires Location services permission to expose WLAN details; the
measurement still works without it, but the radio cannot be reported)
```

Windows will not reveal WLAN details unless Location services is on, and some queries require
elevation. Both are refusals the agent reports rather than works around: demanding Location or admin
rights to read a radio is a privacy decision that is not the tool's to make. The measurement is
unaffected -- only the ability to weigh "the access point" against "the path" is lost, and the verdict
says so instead of implying the radio was healthy.

To enable it, the owner turns on **Settings → Privacy & security → Location**; nothing in the agent
changes.
