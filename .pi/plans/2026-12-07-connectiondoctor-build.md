---
title: "ConnectionDoctor — Build Plan"
status: draft
created: "2026-12-07T13:39:51.183Z"
updated: "2026-12-07T13:48:20.913Z"
type: feature
---

# ConnectionDoctor — Build Plan

Source of truth for requirements: `PROJECT-BRIEF.md`. Read §5 (misdiagnoses) before changing
anything measured. This plan builds the server-side instrument the brief calls for, a Windows
client agent, and the deployment path (GitHub Actions → ghcr.io → Helm → k3s, `doctor.9d3.de`).

**Goal:** answer one question with evidence — *during a Teams stall, which direction on which
address family stopped moving packets, for how long, and was the client even sending?*
Everything else is supporting infrastructure.

**Design principle (from brief §5.8):** any component that can say "network" must be able to
rule *itself* out first. A measurement that cannot distinguish path loss from client-side
silence is the same mistake that motivated this project.

---

## 0. Verified environment facts (measured 2026-12-07, this repo/box)

| Fact | Value | Consequence for the plan |
|---|---|---|
| Host | Contabo VPS `vmi3308324`, single node, k3s | One node → `hostNetwork` + `nodeSelector` needs no further pinning; no round-robin risk |
| DNS | **wildcard `*` only**: `A 161.97.177.220` + `AAAA 2a02:c207:2330:8324::1`; apex has no AAAA | Per-project DNS is never edited; all names resolve to this node on both families. Apex is excluded by wildcard rules |
| Dual-stack ingress **verified** (twice) | `curl -6 https://doctor.9d3.de/health` → **200**, cert verified, 47 ms; `curl -6 https://shopbot.9d3.de/health` → 200; v4 → 200. It was **transiently broken** for a period on 2026-12-07 by an upstream next hop that self-healed, which briefly made me withdraw this fact | H1 is testable. **Two lessons recorded in §7a:** do not read the gateway's c0ffee MAC as a placeholder (it is Contabo's real gateway at `fe80::1`/`161.97.176.1`), and do not use ICMPv6 echo to the link-local gateway as a health check (it returns 100 % loss even when healthy) |
| `doctor.9d3.de` | resolves on both families; returns 404 + default cert until deployed | Pre-provisioned and unclaimed; the ingress will issue the cert |
| Ingress exposure | Traefik switched to **`hostNetwork: true`** (HelmChartConfig), service `ClusterIP`, entrypoints on `:80`/`:443`, `*:80`/`*:443` confirmed via `ss` | k3s servicelb was **IPv4-only** (iptables DNAT, no v6 socket). This is now a hard host prerequisite under §7 |
| Host sysctl | `net.ipv4.ip_unprivileged_port_start=0` | Traefik runs as uid 65532 and Kubernetes cannot grant `NET_BIND_SERVICE` to a non-root container; without this it crash-loops on `bind :80: permission denied` |
| UDP ingress | **unknown, and the earlier "closed" reading was unsound** — it was probed against a port with *no listener*, so it could not distinguish "the firewall dropped it" from "nothing was there to answer" | Phase 1b first records what is actually bound (`ss -lunp`) and whether ufw is active at all, then opens exactly one dedicated UDP port for v4 and v6. A silent drop must be attributed to the firewall, never to the path |
| Local tooling | `kubectl` 1.36, `gh`, `docker`, Python 3.13; **no `helm`** | `helm lint` runs in CI and in Docker; install helm locally or accept CI-only verification |

Portability: the **field machine is Windows 11** (that is where Teams stalls), so Windows is the
acceptance target — but the deliverable must run on **Windows, macOS and Linux**, and the plan does
not pretend the three are identical (§4.5a). Anything platform-specific is isolated behind a
declared capability matrix and reported, never faked.

Resolved since the first draft: the AAAA blocker is gone (wildcard, dual-stack verified end to end) and
the ingress path is now known to require `hostNetwork` + the unprivileged-port sysctl. What remains open
before Phase 1b is only the **host firewall's UDP-443 policy** (read it — it may already be permitted,
and the previous "UDP closed" reading cannot be trusted because it was probed against a closed port) and
confirming the node's v6 ingress survives a reboot (both are Phase 1b checklist items, not design
questions).

---

## 1. Decisions and defaults

| # | Decision | Rationale | Fallback |
|---|---|---|---|
| D1 | Python 3.11 + `aiohttp`, layout mirrors ShopBot (`src/`, `config/settings.py`, `pyproject.toml`) | House style; 50 pps/stream needs no compiled language. The risk is not throughput, it is scheduling latency and attribution — addressed structurally in D2/D11, not by changing language | Go for the UDP receive loop only if the measured loopback floor exceeds 20 ms |
| D2 | UDP ingest uses a **raw non-blocking socket** driven by `loop.sock_recvmsg` / `add_reader`, **not** `DatagramProtocol` | `DatagramProtocol.datagram_received()` exposes no ancillary data, so it cannot deliver kernel timestamps or drop counters | — |
| D3 | `SO_TIMESTAMPING` with `SOF_TIMESTAMPING_RX_SOFTWARE \| SOF_TIMESTAMPING_SOFTWARE` (kernel RX time), plus `SO_RXQ_OVFL` (a **cumulative 32-bit socket counter**, deltas taken and wrap handled) | Removes scheduling noise from jitter and rules out *instrument* queue overflow; it does **not** make all server-side loss provable (driver/firewall/host drops stay outside these counters, and the report says so) | `SO_TIMESTAMPNS`; if neither is available, flag `clock_source=userspace` and suppress sub-50 ms claims |
| D4 | UDP is exposed via **`hostNetwork: true` + pinned `nodeSelector`** by default; LoadBalancer (`externalTrafficPolicy: Local`) is the documented fallback | hostNetwork keeps the client's true source tuple end-to-end (mandatory for T3) and removes the service-DNAT hop. It does *not* by itself bypass conntrack, CFS throttling or every queue — so Phase 1b measures the tuple empirically instead of assuming it, and CPU limits stay at ShopBot's 2000m. A `Cluster`-policy Service SNATs and would fake "client re-bound" on the decisive mapping test | LoadBalancer + `externalTrafficPolicy: Local` (never `Cluster`), verified non-SNATing first — and note it is **IPv4-only on this cluster** (servicelb is iptables DNAT with no v6 socket), so the fallback runs with `family_control: absent` |
| D5 | Client is a **cross-platform** Python console app (Windows, macOS, Linux): supervisor + **sender child** + **receiver child**, each its own process | Field machine is Windows 11, but the software must not be Windows-only — and separate processes are what distinguish "my sender stalled" from "the network stalled" (GIL, timer coalescing, Modern Standby) | single-process mode for debugging only |
| D6 | Every measurement is **attributed**, not just observed: a send ledger makes client-side silence a first-class, detectable state | This is the plan's core fix to brief §5.8 | — |
| D7 | SQLite (WAL) for sessions/aggregates/gaps/ledgers + gzip JSONL raw capture, on the PVC | One file, no extra services, mirrors ShopBot's `/app/data` | — |
| D8 | 1 replica, `Recreate`; registration is persisted, the in-flight ring is not (see §4.6 restart semantics) | No split session state; restart behaviour is defined and tested rather than asserted | — |
| D9 | Auth = **per-device bearer tokens** kept in the SQLite registry as SHA-256 (D25), created and revoked from the admin console. No master token. UI keeps its token in `sessionStorage` and sends it as a header; **no cookies, no login form, no CSRF surface** | Revoking one device leaves the others working, and every session is attributable to a device rather than to "the account" | one shared token only if the owner reverses this |
| D10 | Load/bulk tests only ever target our own server, are capped at ≤1200 B datagrams, and require `--yes-load` | No third-party abuse, no self-inflicted MTU loss (client PMTU 1452, Flannel 1450) | — |
| D11 | Server-side I/O (SQLite writes, gzip JSONL) runs in a **background writer thread** fed by an unbounded-but-counted queue | Keeps the receive loop free of disk latency; the queue depth and its overflow count are metrics | drop raw capture before aggregates |
| D12 | Default session runs its mode set on **IPv4 and IPv6 concurrently** (same modes, same params) | The native-v6 stream is the cheapest, strongest control for H1/H2/H3; a v4-only gap with v6 flowing is the CGNAT signature the brief wants | v4-only with an explicit `family_control: absent` banner |
| D13 | v1 cuts: no T6 MTU re-bisection, no T7 throughput suite, no `screenshare`/`down`/`bulk` modes, no DSCP experiments, no raw upload queue, no server-side SSE (the **client-local** UI may use SSE over loopback) | Brief §3 already measured MTU/throughput; rebuild only what the first stall proves is missing | re-add per stall finding |
| D14 | **Default preset is `diag` = `audio` (relay/echo, both families) + `control` + `ws`.** The server timestamps and orders every packet it receives and sends the *same* packets straight back | This is the closest possible simulation of a Teams call: continuous media, both directions, same five-tuple, per-packet-direction attribution. Pure one-way streams (T1/T2) cannot say which leg of a given packet died | the `soak` preset (1 Hz + control + ws) for low-traffic runs |
| D15 | Token at rest on the client: **OS keyring** (`keyring`: Windows Credential Manager / macOS Keychain / Linux Secret Service), falling back to a `0600` file in the per-OS config dir, with `--token` / `CD_AGENT_TOKEN` override | DPAPI is Windows-only and cannot be the mechanism; each target OS has a real secret store | file-only, declared with a visible warning |
| D16 | **Windows is the field platform; macOS/Linux are supported with declared telemetry gaps** (§4.5a). Missing telemetry reduces *confidence*, never correctness | The Teams symptom only exists on the Windows box; claiming Linux Wi-Fi telemetry equals the Windows WLAN API would be dishonest | drop the metric for that OS, keep the verdict path |
| D17 | **Video-like traffic is a first-class mode (V1 720p ~1.5 Mbit/s) with a synthetic frame model**, sent in frame bursts (33.3 ms cadence, I-frame every 2 s), opt-in because it exceeds the <1 Mbit/s default budget | Teams video is what the owner also needs measured: 1200 B datagrams, 30 fps bursts, and it fails from *late* and *reordered* packets, which the audio mode cannot exercise | the `diag` preset stays the default; video is opt-in |
| D18 | **Reordering and late-loss are measured as their own quantities**, not folded into `lost`: reorder rate/distance/density, and effective loss at simulated jitter-buffer depths (0/50/100/150/200 ms). Frame-level damage (a frame with ≥1 lost-or-late packet) is the headline video metric | A jitter buffer turns a late packet into a dropped one; reporting only "no packets lost" is exactly the mistake that hid this fault for weeks | — |
| D19 | **Traffic is composed of independent, individually toggled *modes*, not fixed profiles.** A session is a set of streams (`audio`, `video`, `soak`, `control`, `ws`, `mapping`, `load`), each with its own rate/size/family/echo policy, its own `stream_id`, its own socket and its own seq space. Named presets (`--preset diag|meeting|mapping|load|video|soak`) are only shorthand for a mode set | The owner needs to turn one behaviour on or off at a time to attribute a result; a fixed profile menu would force recompiling combinations and would make "audio clean, video damaged" unexpressible | presets only, if composability proves too much for v1 UX |
| D20 | **Defaults: `audio`, `control`, `ws` on; `video`, `mapping`, `load` off.** Metered links are explicitly out of scope, so bandwidth is spent where it buys a diagnosis — but every mode prints its projected volume before start | A probe that is on by default at 1.5 Mbit/s would perturb the condition it measures | — |
| D21 | **The server is fail-closed on admission.** It boots in `closed` and creates no session until an operator *arms* it with a grant (TTL, max sessions, byte budget, allowed modes/devices). Authenticating a device token is **not** authorisation to start traffic | A public HTTPS endpoint with a UDP port and a 50 Mbit/s load mode must not be one leaked token away from being someone's traffic generator. Auth answers *who*; a grant answers *whether, now, for what* | `CD_ADMIT_ALL=1` is permitted **only when the API binds loopback** (local dev); the server refuses to start with it set on a public bind, and the shipped chart never sets it |
| D22 | **Two credential scopes.** Device tokens carry `request`; admin tokens carry `admin` — one bootstrap admin hash in the Secret (`CD_BOOTSTRAP_ADMIN_SHA256`), further admins created in the console (arm, approve, deny, kill, read all). A device token can never approve its own request | Approval must be a second, distinct authority, or it is not approval | operator = a device token flagged `admin`, if the owner prefers one key |
| D23 | **Dangerous modes never auto-approve:** `load` and `mapping` always land in `pending` for explicit approval, even inside a valid grant. `audio`/`video`/`soak`/`control`/`ws` auto-approve inside a grant | Keeps a 24 h soak frictionless while a 50 Mbit/s saturation run can never start because a token leaked | approve-everything, if the owner accepts the clicks |
| D24 | **The client ships a local web UI** (static assets served by the agent on `127.0.0.1`, `--ui` opens the browser), rendered from the existing atomic `state.json`. No Electron/Tauri/Qt, no build step, no CDN | Identical on Windows/macOS/Linux; the UI is a *separate process reading a file*, so a slow or crashed UI can never stall the sender or perturb the measurement — which rules out every embedded-GUI option that shares the agent's event loop | Tauri shell later if a tray-native app is wanted |
| D25 | **The client registry lives in SQLite, not in the Secret.** The Secret holds exactly two things: a bootstrap admin token hash and `CD_HMAC_SECRET`. Devices, admin tokens, limits and their revocation are DB rows managed from the UI | "Add a client" cannot mean "edit a k8s Secret and roll the pod": that would kill live sessions and make the UI a fiction. Config stays in Helm, *state* lives in the DB | Secret-only registry if the owner rejects the UI |
| D26 | **The server gets a real admin console** (admin-token auth) covering admission, clients, sessions, retention and audit — not just an approve button. Dangerous actions need typed confirmation and every mutation is audited | The owner explicitly wants to manage server and clients from the web UI; an approval-only panel would push every other action back to `kubectl` | — |
| D27 | **A `ws` mode: one long-lived WSS bearer per family, 1 Hz frame with echo, on by default**, plus a **scheduled idle ladder** (30/120/300/600 s) to provoke NAPT/state expiry deliberately. Frames carry seq + client timestamp; the server echoes so RTT/gap are measurable | UDP media and per-request HTTPS cannot see a **half-open TCP**: a socket that stays ESTABLISHED while nothing traverses it (NAPT idle expiry through DS-Lite/CGNAT, middlebox state loss). Teams signalling is exactly that kind of long-lived TLS connection, and "nothing goes through" is a half-open signature | `--no-mode ws` for very long soaks, or if the server run is resource-constrained |

Non-goals: fixing the network, router automation (TR-064/UPnP writes), Teams hooks, multi-tenant
SaaS, alerting beyond a dashboard banner + optional webhook URL, **a native desktop GUI or a bundled
browser runtime** (the client UI is a local URL — §4.9), **video quality (QoE) measurement**
— no codec, no decodable frames, no PSNR; we measure the packet train and infer frame damage from
structure (see §4.7).

---

## 2. Architecture

```
              home LAN: Windows client                              161.97.177.220 (k3s node)
┌──────────────────────────────────────────┐        ┌──────────────────────────────────────────┐
│ connectiondoctor-agent (Win/macOS/Linux) │        │ Ingress (Traefik+cert-manager) :443 →     │
│  ├─ sender child  (separate process)     │        │            Service :8180                  │
│  │   • UDP v4 + v6 sockets (persistent)  │──UDP──►│ pod (hostNetwork, nodeSelector)           │
│  │   • monotonic pacer, seq/ts per pkt   │◄─echo──│  :8443/udp  raw socket + cmsg timestamps  │
│  │   • send ledger (seq,perf_counter_ns) │        │  :8180/tcp  aiohttp: API + dashboard      │
│  ├─ receiver child (separate process)    │◄─echo──│  relay: rx order index → echo same bytes  │
│  │   • QPC recv ts, recv ledger          │        │  writer thread → SQLite(WAL) + JSONL.gz   │
│  ├─ control loop 1 Hz                    │──TCP──►│  aggregator 1 Hz: loss/jitter/gaps/attrib │
│  │   • HTTPS /api/ping, gateway TCP      │        └────────────── /app/data (PVC) ─────────────┘
│  │   • Wi-Fi BSSID/RSSI/channel sample   │
│  └─ verdict writer (atomic tmp+rename)   │
└──────────────────────────────────────────┘
```

Client processes: the supervisor spawns **one sender child per rate class** (`audio`, `video`,
`load`) plus one receiver child, so a 1200 B I-frame burst or a saturation loop can never delay the
20 ms audio pacer. Modes map onto them as follows — `audio`/`video`/`load` own their child;
`control`, `ws`, `mapping` and `soak` run as tasks in the supervisor (they are I/O-bound at ≤ 1 Hz
and must survive as long as the session does). Modes are streams inside a process, not separate forks.

Server tasks (one asyncio loop, plus one writer thread):

1. **UDP receiver** (:8443/udp) — raw dual-stack socket(s); drain until `EAGAIN`; per-packet cmsg
   extraction (kernel RX timestamp + `SO_RXQ_OVFL`); `/proc/net/udp` read for the socket-level drop
   counter; bounded ring per `(session, family, direction)`.
2. **Relay/echo** — for every authenticated R1 packet: assign an arrival index, record the
   arrival order + kernel RX time, copy the payload verbatim and send it straight back to the
   pinned tuple with a 24-byte echo trailer (§4.1). No batch delay, no reordering by default.
3. **Aggregator** (1 Hz) — loss/jitter/gap events/buckets; enqueues to writer; computes
   attribution when a gap closes.
4. **HTTP** (:8180, **internal only** -- never a public URL; Traefik fronts it on :443) --
   dashboard, REST, `/health`, `/api/clock`, `/api/ping`.
5. **No separate downlink pacer.** T2 is served by the echo itself (§4.5): the reply *is* the
   server-originated stream, and it goes only to the pinned tuple.
6. **Maintenance** — retention, session expiry, 1 Hz realtime↔monotonic calibration sampler.

Backpressure rule: the receive path never awaits disk or network. Ring overflow increments
`ring_dropped`. Kernel overflow comes from `SO_RXQ_OVFL` (cross-checked against `/proc/net/udp`), which is a **cumulative
counter on the socket**: it is baselined at session start, `delta = cum - baseline` (mod 2³²) is
attributed to the second in which it changed, and a gap is **not finalized** until the next
ancillary-bearing packet after it arrives — a drop that happened *during* a silence may only be
visible on the first packet afterwards. Treating it as a per-packet flag, or requiring it to be
zero, would silently invert the diagnosis.

Neither counter being zero-delta proves the path was responsible: it only rules out **instrument
queue overflow**. Driver, firewall and host-level drops remain outside both counters, so a
`lost_verified` bucket also requires the interval to be otherwise clean (no `clock_unstable`, no
`source_change`, no restart, no ledger gap).

---

## 3. Measurement integrity: the attribution ladder

A server-side silence of *G* ms has four causes: path loss, client sender stall, client machine
stall, or a deliberate pause. v1 must separate all four before printing a network verdict.

**Client send ledger.** The sender child appends `(stream_id, seq, perf_counter_ns, bytes,
family)` per packet to an append-only local file, flushed every 200 ms and `fsync`ed every second.
It also writes **coverage records**: a segment header at start (`stream_id`, first seq, first ts,
session id, stream list/modes) and a `closed` marker with last seq/ts after each flush and at exit.
Uploads go out every 10 s while HTTPS is alive, **immediately when a gap closes** (so the downlink
half of a live stall is attributable during the call), plus a final upload at exit.

What the ledger proves, exactly: **a userspace `sendto()` was attempted at time T**. It does not
prove the NIC transmitted it, and an unclosed or missing range proves nothing either way. A
missing ledger entry is therefore *never* sufficient on its own to exclude the network, and an
unavailable/partial ledger downgrades the verdict to `insufficient-attribution` (provisional).

**Evaluation order for each gap event — three independent axes, not one chain.**

Pass A's single first-match-wins chain produced two failures: a total stall short-circuited before the
relay direction could be read, and the same fault got two different labels depending on which ladder
branch it entered. So the ladder is restructured: an **integrity gate**, then three axes computed
*independently*, then one composed verdict. First-match-wins now applies **only inside one axis**.

**Axis 0 — integrity (can veto everything).** If the interval has a non-zero `rxq_dropped` delta, a
`ring_dropped`, `echo_tx_dropped`, a `server_hold_high` second, a `clock_unstable` second, or a pod
restart → **`instrument-uncertain`**, axes not reported. Ledger completeness is **not** part of this
veto: an unclosed segment is a *client-side* uncertainty and is handled on axis A as
`insufficient-attribution`, so the two rules cannot contradict each other and axis A3 stays reachable. `echo_suppressed` belongs here **only** if it exceeds the configured bucket headroom; a
correctly sized bucket never suppresses (§4.1). Any suppression inside the headroom is reported as
`echo_throttled` and degrades the `direction` axis to `unknown` — it does not poison the whole bucket.

**Axis 0b — the two thresholds (mode-aware, not absolute).**

| | Rule |
|---|---|
| `nominal_spacing_ms` | audio 20 ms (50 Hz) · video 33.3 ms (frame period) · soak 1000 ms (1 Hz) · scaled by `N` when echo/`--every N` applies |
| `gap_threshold_ms` | `max(100, 3 × nominal_spacing_ms)` → **audio 100 · video 100 · soak 3000** |
| gap event | an observed silence **strictly greater** than `gap_threshold_ms`, with its true duration |
| `late_window_ms` | 200 ms, **sequencing only**: a straggler inside it records `gap_closed_by_late_packet: true`, is counted under `late_*`, and **does not delete the gap** |

An absolute 100 ms threshold would make 1 Hz soak fire a gap on every interval — 100 % gap rate, T8
unpassable by construction. The threshold scales with the stream, exactly as §4.3 already assumes.

**Axis A — who was silent** (first match inside this axis):

1. **Scheduled pause — exclude the planned interval, then grade the resume.** Only
   `t_pause_start … t_pause_end` is `excluded:scheduled-pause`, and it never enters gap statistics (or
   every deliberate pause reads as a client stall). A pause that **fails to resume** overlaps that
   window and would otherwise vanish, so at `t_pause_end` a **resume watch** opens: time to the first
   valid post-pause packet is `resume_ms`, graded against `resume_deadline_ms` (T3: **1000 ms**;
   ws idle: **2000 ms**). Exceeding it emits **`failed-resume`** (`resume_ms: null` if nothing arrived),
   attributed on axes B/C exactly like a gap. This is what makes T3's `< 1 s` and the ws `idle-expiry`
   finding measurable instead of excluded.
2. **Positive machine-freeze evidence wins first**: wall-clock vs `perf_counter` divergence > 2 s, or
   `machine_sleep_detected` → **`client-machine-sleep-or-freeze`**. This is checked *before* the ledger
   because a freeze leaves the last flushed segments `closed` but empty for the frozen span — which
   would otherwise be mislabelled as a send stall.
3. Ledger segments covering the interval are `closed` and complete:
   a. they contain entries for the missing seq range → **`path`** (the client sent; the packets did not
      arrive) → continue to axis B;
   b. they contain **no** entries for that range → **`client-send-stall`** if the sender child's
      heartbeat continued, or **`client-sender-exit`** if the heartbeat also stopped.
4. Ledger unclosed or incomplete → **`insufficient-attribution`** (provisional), never a path label.

**Axis B — where the path broke** (first match inside this axis, evaluated only when axis A is `path`
or `failed-resume`; for any other axis A result, axes B and C are reported as `n/a`):

1. **Gateway TCP dark** → **`lan-or-wifi`** (a dark gateway cannot be a WAN fault; roaming evidence
   is corroboration, never a precondition).
2. Gateway alive, **fresh** `ping_fresh` dark, opposite family also dark → **`beyond-gateway`**
   (WAN line/tunnel, H4), `inferred` until a second control agrees. `ping_persistent` is reported next
   to `ping_fresh`, never instead of it.
3. Gateway and `ping_fresh` alive, opposite family flowing in the same window → **`family-specific`**
   (`V4-ONLY` / `V6-ONLY`) — the CGNAT/DS-Lite signature.
4. Otherwise → **`unknown`**.

**Axis C — how it broke** (attributes, evaluated independently of A and B):

- `direction`, reported **per leg** as `loss` | `flowing` | `unobserved` — never inferred across legs:
  * **uplink** = `loss` when the send ledger has entries the server never saw, `flowing` when every
    sent seq arrived.
  * **downlink** = `loss` when an echo expected for a seq the server *did* see never reached the client,
    `flowing` when echoes are arriving, and **`unobserved` whenever the server saw nothing** — a total
    uplink silence yields `uplink: loss, downlink: unobserved`. Claiming downlink loss there would be
    inventing evidence, and pass C caught exactly that in the previous example.
  * Both `unobserved` when relay is off or `echo_throttled`.
- `path_mode`: **`half-open`** when *all* of (i) ≥ 3 missed ws frame intervals, (ii) no close code and no
  RST, (iii) a **fresh** TCP+TLS probe on the same family succeeded inside the window, (iv) the
  opposite-family ws is alive. **`hard-down`** requires (i) **and** (iii) failing — a ws timeout with a
  *successful* fresh probe is `half-open`, and fewer than three missed intervals with a successful
  probe is `not-observed`. `n/a` when ws was not running.

**Composed verdict** is five explicit fields, never collapsed into a mashed string:

```
A:path  B:beyond-gateway  up:loss  down:unobserved  mode:hard-down
```

A total stall therefore reads `A:path B:beyond-gateway up:loss down:unobserved mode:hard-down` — B is
still populated (what pass A's chain lost), and the downlink leg honestly says it could not be
observed (what pass C caught in the earlier example). Contradictions or missing inputs set `confidence: insufficient` and list the
missing input, rather than inventing a label.

A verdict computed live is marked **`provisional`** until the ledger reconciliation pass at
session end; corrections are written as new rows (`superseded_by`), never edited in place.

Every verdict carries `confidence ∈ {observed, inferred, insufficient}` plus the counters that
produced it. `no-stall-observed` is a first-class verdict **only** when all of the following hold over
the whole run: heartbeat rows exist for ≥ 99.9 % of seconds, `rx > 0` in the last 60 s,
`instrument_age_s < 5`, and `ledger_coverage_pct ≥ 99`. Anything less is `insufficient-attribution` —
a client whose sender died must never print "no stall".

**Session rollup.** A session verdict is the **weakest evidence present**, not the best: if any active
mode is `insufficient` or has an unattributed gap, the session says so, and the count of `not measured`
modes is always displayed next to it.

---

## 4. Wire format, clocks, metrics

### 4.1 Packet: **40-byte header**, little-endian, byte offsets are normative

| off | len | field | note |
|---|---|---|---|
| 0 | 4 | magic `CDR1` | anything else dropped before allocation |
| 4 | 1 | version = 1 | |
| 5 | 1 | msg_type | 1 data, 2 bulk, 3 echo |
| 6 | 2 | flags | bit0 downlink, bit1 last-of-burst, bit2 probe-pause-boundary |
| 8 | 8 | session_id | random uint64 at registration |
| 16 | 4 | seq | per `(stream_id, direction, family)`, random start; **preserved verbatim on echo** |
| 20 | 2 | stream_id | u16, assigned at registration **with one spare per mode**, so a crashed child can restart without re-registering; demuxes concurrent modes |
| 22 | 2 | nonce | u16, ledger join key; there are no acks |
| 24 | 8 | send_ts_ns | client UTC ns, **preserved verbatim on echo** (the server's own times live in the trailer) |
| 32 | 8 | mac | `HMAC-SHA256(key, header[0:32] || payload || echo_trailer?)`[0:8] |

**Echo trailer** — appended after the payload only when `msg_type == 3` (echo reply), fixed 24 B,
so a reply is at most **request + 24 B**:

| off | len | field | note |
|---|---|---|---|
| 0 | 4 | arrival_index | server's receive order within this stream, from 0, per session |
| 4 | 8 | server_rx_rt_ns | kernel RX timestamp of the original packet (raw, `CLOCK_REALTIME`) |
| 12 | 8 | server_tx_rt_ns | server TX timestamp of this reply |
| 20 | 4 | server_hold_us | `tx − rx`, saturating; exposes a server-side pause explicitly |

Whole header including the full timestamp is authenticated; the tag is last, so there is exactly
one valid encoding. Payload = random filler (default 160 B ⇒ ~64 kbit/s upstream at 50 Hz). Sizing is exact:
`40 + payload ≤ 1200` ⇒ **payload ≤ 1160 B**, and for an echo reply `40 + payload + 24 ≤ 1200` ⇒
**payload ≤ 1136 B** on streams with echo enabled. A per-session monotonic-seq replay window
(reject seq older than `highest - 4096`, count duplicates) makes forged/replayed packets inert.

**Stream demux.** `session_id` identifies the session; `stream_id` identifies the mode within it.
Every stream has its own socket (hence source port), its own seq space and its own pin, so packets
from concurrent modes never share an accounting path. The header still carries `stream_id`
explicitly: the echo path must know which stream to reply on, and ledgers must remain joinable
after a restart with no port table to consult.

**Echo policy per stream** (`all` | `every:N` | `none`): **`all` is the default for every mode,
including video.** 1.5 Mbit/s up + 1.9 Mbit/s down stays inside the opt-in budget already argued in
§4.7, and sampling would silently break the per-packet direction split that is the whole point of R1.
If `every:N` is used anyway, the bucket carries `direction_basis: sampled(N)` with an interval, never
in the same field as a per-packet split, sampled streams report `reorder: unobserved` rather than a
scaled guess — dividing arrival indices by N is not a valid normalisation — and the report says
"sampled" wherever it says "direction".

**Relay policy.** Echo the payload verbatim, in **arrival order**, immediately — no
reordering to sequence order (that would hide jitter), no server jitter buffer. `--echo-order seq`
exists only as an experiment. A reply is sent **only** to the pinned tuple of a packet whose MAC
verified, is at most `request + 24 B` (amplification ≤ 1.12 at default sizes, bounded by
`max_echo_growth_bytes`), and is drawn from a per-session token bucket validated at registration against **aggregate** demand:
`bucket_rate ≥ 2 × Σ(echo rates of all advertised modes and families)` and
`bucket_burst ≥ max frame packet count × payload` (a 60-packet I-frame must not empty it). A config
that could exhaust its own bucket is refused at registration, because a self-throttled echo makes a
normal run unreadable. **One consequence, stated once:** suppression inside headroom →
`echo_throttled: true`, `direction` legs degrade to `unobserved`, bucket confidence `insufficient`;
it never becomes `instrument-uncertain`.
Bucket exhaustion increments `echo_suppressed`, `sendto` failure/`ENOBUFS` increments `echo_tx_dropped`; either one
poisons the affected bucket into `instrument-uncertain` instead of masquerading as downlink loss.

### 4.2 Keys and sessions

Registration is **admission-controlled** (§4.8): `POST /api/sessions` returns `202 {request_id,
state: "pending"}` until the request is approved, and only then `{session_id, salt, key, udp: {v4,
v6}, streams: [{stream_id, name, families, params}]}`. Body: `{label, modes: [{name, families,
rate_hz|bitrate, pkt_size, echo_policy, duration_s}]}`. **Duration cap: 6 h by default, 25 h when the grant explicitly allows `soak`** (a 24 h
T8 run must not be silently truncated at 6 h; the grant carries the larger allowance and the console
shows it). Limits per stream: `rate_hz ≤ 50` for audio-like modes, `≤ 200` for video burst
modes, **payload ≤ 1160 B** (40 B header + payload ≤ 1200), and **≤ 1136 B on echo-enabled
streams** (a further 24 B trailer). Validated at registration, not at runtime.
`key = HKDF-SHA256(CD_HMAC_SECRET, salt, info=session_id)`. **`salt`, `session_id`,
registration time and the pinned source tuples are persisted in SQLite at registration**, so a
pod restart can still validate and continue a session (this is what makes the "survives restart"
claim true). The key is returned once over HTTPS.

Registration also records the **`device_label`** of the authenticating token, and every session
row carries it — that is what makes "which device was streaming at 22:14" answerable. Tokens are
stored only as SHA-256 hashes in the `clients` table (§4.10), so a Secret read hands out nothing
usable and rotation is a UI action that invalidates the old token immediately.

Source pinning is **per stream**: the first authenticated packet pins
`(session_id, stream_id, family, src_ip, src_port)`.
Any later change is counted as `source_change` and **refused** for downlink purposes; a change
outside a T3 pause window is itself reported as a suspicious event (port rebinding is exactly
what T3 is trying to observe, so it must be visible, not silently accepted).

### 4.3 Clocks

- `SO_TIMESTAMPING` delivers `CLOCK_REALTIME` only; there is no kernel monotonic RX option. So a
  **bracketing calibration** is defined, not assumed: the sampler records `(rt, mono)` pairs at
  1 Hz, and a packet's monotonic arrival time is linearly interpolated between the two pairs that
  bracket it. Validity requires both brackets within ±1 s of the packet; otherwise the packet is
  marked `ts_uncertain` and excluded from jitter/OWD aggregation.
- Interpolation error is bounded by the measured drift between consecutive pairs and is stored as
  `ts_bound_ns` per bucket. If the offset between consecutive pairs jumps by > 1 ms, that second is
  `clock_unstable` and excluded from jitter (an NTP step must never become a stall). Durations
  spanning an unstable second are recomputed only from stable brackets.
- `POST /api/clock` is a **two-request exchange**, because a single response cannot contain its
  own transmit timestamp. Request 1 collects `t_srv_rx` plus a `dwell_bound_ns` (handler start to
  response body ready); request 2 returns `t_srv_tx` of request 1's response as observed at the
  start of request 2. The client records `t_cli_tx`/`t_cli_rx` in the same `perf_counter` domain it
  uses for sends. Offset is estimated from 5 probes, keeping the minimum-RTT sample, and is
  reported with `uncertainty_ns = rtt_min/2 + dwell_bound_ns`. aiohttp exposes no socket-level
  timestamp, so this bound is stated explicitly rather than implied to be exact.
- Absolute one-way delay is **not** claimed. Two unknowns — clock offset and path asymmetry
  (DS-Lite +48 B overhead means the v4 path is genuinely asymmetric) — cannot be separated from
  one-way samples. The server reports `owd_rel_ms` = OWD change versus a per-session baseline
  plus `asymmetry_bound_ms`; the UI labels it "relative one-way delay (not absolute)".
- Gap and jitter detection never use the client's absolute clock: they use arrival-delta vs
  nominal spacing, plus `send_ts_ns` deltas for the ledger join.

### 4.4 Metrics (per stream × direction × family × 1 s bucket)

`direction_basis (per_packet | sampled(N) | absent)`, `echo_throttled`,
`rx, expected, lost, lost_verified, lost_unattributable, duplicates, reordered, rxq_dropped
(delta since baseline), ring_dropped, loss_pct, max_gap_ms, gap_count, jitter_ms (RFC3550 EMA),
jitter_p50/p95/p99, owd_rel_ms, ts_bound_ns, clock_unstable, source_change,
client_send_gap_max_ms, ledger_coverage_pct, family`. Wi-Fi `rssi_dbm`/`bssid` are **client-side**
samples in `wifi_samples` and are joined at render time, never part of a server UDP bucket.

**Relay (R1) metrics**, computed by the server per stream and cross-checked against the client's
recv ledger:

`echo_sent, echo_suppressed, echo_tx_dropped, echo_rtt_ms (p50/p95/max), server_hold_us
(p50/p95/max), lost_uplink, lost_downlink, lost_both, echo_coverage_pct, server_hold_high`.
**Defined thresholds** (so the integrity gate is decidable): `server_hold_high` = bucket p95 > 5 ms
**or** max > 50 ms; `ws_frame_timeout` = 3 missed intervals (3 s); scheduled ws idle windows are
30/120/300/600 s with a server idle timeout of 900 s.

**Recovery is never a reconnect.** An in-connection frame resuming is `traffic_resumed`; a successful
reconnect is its own event (`ws_reconnect`) and **never closes a UDP gap** and never marks recovery.
The two are reported separately, with their own timestamps.

**`ws` metrics:** `ws_frame_rtt_ms`, `ws_frame_gap_max_ms`, `ws_frame_gap_count`,
`ws_idle_planned_s` (from the ladder), `ws_half_open_events`, `ws_reconnects`, `ws_reconnect_ms`,
`ws_close_code`, and the server-side view (frames received, last-frame age). The server's own idle
timeout is **900 s**, strictly greater than the longest scheduled window (600 s), so a server-side close
can never be mistaken for a path event.

Per packet the full four-timestamp chain exists — `client_tx → server_rx → server_tx →
client_rx` — so each leg is measurable separately, and `lost_uplink` / `lost_downlink` are
counted from evidence rather than inferred: a seq in the client send ledger with no server
arrival is uplink; a server arrival whose echo is missing from the client recv ledger is
downlink (and only if `echo_tx_dropped == 0` for that bucket).

Gap events: `{start_utc, end_utc, duration_ms, missing_packets, first_seq, last_seq,
excluded, attribution, confidence}`. Burst histogram: 2–4, 5–9, 10–49, ≥50 consecutive.
Stall classes (keyed on gap duration, since gaps start at `gap_ms`): `micro 100–199 ms`,
`short 200 ms–2 s`, `stall ≥2 s` (alert threshold, configurable).

`lost_verified` = `expected - rx - lost_unattributable`, asserted only when the bucket has a
zero-delta `rxq_dropped`, zero `ring_dropped`, zero `echo_suppressed`/`echo_tx_dropped`, no
`server_hold_high`, stable clock, no `source_change`, no restart and closed ledger coverage. Otherwise the bucket is `lost_unattributable` and literally says which
condition failed. The zero-delta condition rules out **instrument queue overflow only**; it is
not presented as proof that no host-level drop occurred.

### 4.5 Modes (individually toggled), presets, and what combinations buy

A session is a **set of streams**. Each mode below can be switched on or off on its own, with its own
rate, packet size, families and echo policy; modes compose freely. `--mode audio --mode video` and
`--preset meeting` are equivalent.

| Mode | Default | Shape | Answers |
|---|---|---|---|
| `audio` | **on** | 160 B @ 50 Hz, ~64 kbit/s per family, echo `all` | the field default; Teams audio shape; "they can't hear me" |
| `video` | off | 1200 B, 30 fps frame bursts, ~1.5 Mbit/s, echo `all`, I-frame 2 s | V1 — burst sensitivity, video-rate path |
| `soak` | off | 1 Hz v4+v6 | T8 — 24 h coverage proof |
| `control` | **on** | 1 Hz HTTPS `/api/ping` + gateway TCP + ICMP + Wi-Fi sample | T5 — the layer comparison every verdict needs |
| `mapping` | off | pause ladder 10/30/60/120 s on the same socket | T3 — H1, the decisive CGNAT test |
| `load` | off | bulk ≤ 1200 B uplink, in-tool ≤ 50 Mbit/s | T4 — H3 shaping under contention |
| `ws` | **on** | one long-lived WSS per family; **120 s active phase** (20 B frame every 1 s + echo), then a scheduled idle of 30/120/300/600 s, cycling | D27 — half-open TCP/TLS, idle-timeout expiry, reconnect cost. Idle windows are scheduled, never accidental, and are excluded from stall statistics |

T1 is the uplink component of `audio` and `video`; T2 is served by the R1 echo itself (echo *is* the
downlink measurement); T7 stays informational and out of v1, since brief §3.1 already has those numbers. Every
mode prints its projected volume before the session starts and refuses to exceed
`CD_SESSION_BYTE_BUDGET` without `--yes-volume`.

**Presets** (shorthand only — no hidden behaviour):

| Preset | Modes | Use |
|---|---|---|
| `diag` (default) | `audio + control + ws` | continuous, cheap, run during a real Teams call |
| `meeting` | `audio + video + control + ws` | faithful call simulation |
| `mapping` | `audio + control + ws + mapping` | the H1 test |
| `load` | `audio + control + ws + load` | the H3 test |
| `video` | `video + control + ws` | isolated video diagnosis |
| `soak` | `soak + control + ws` | 24 h T8 |

**What a combination discriminates** — this is the reason modes are composable:

| Combination | If it breaks, that means |
|---|---|
| `audio` alone | baseline; maps to the reported Teams symptom |
| v4-only failure while v6 flows (the default of every mode) | CGNAT/DS-Lite path vs native — the H1/H4 discriminator |
| `audio + video` | video damaged, audio clean → burst/queue sensitivity, not raw rate (a token bucket or A-MPDU effect that only bites at 1200 B bursts) |
| `audio + load` | media dies only under contention → H3 shaping/policing |
| `audio + mapping` | traffic resumes only after a new source port → mapping expiry, H1 |
| `meeting` | does the full call shape survive, which is the only end-to-end claim worth making |

**Honesty rule for composition:** a verdict is computed **per mode**, and a mode that was switched off
is reported as **`not measured`** — never as clean. "No gap" in a stream that never ran is the
cheapest possible way to be wrong. The headline verdict is the **weakest** per-mode result (see §3),
and it always shows how many modes were not measured.

### 4.5a Platform capability matrix (declared, not assumed)

Everything OS-specific lives behind `client/connectiondoctor_agent/platform/`. **Windows is the field
platform** (that is where the Teams stalls happen), so Windows fidelity is the acceptance bar; the
other two OSes must work but declare their gaps.

| Capability | Linux | Windows | macOS |
|---|---|---|---|
| Kernel RX timestamps (client) | **yes** — `SO_TIMESTAMPNS` on the agent socket | **no** → QPC at `recvfrom` (`rx_clock_source=userspace_qpc`) | **no** → userspace |
| High-resolution timer | yes (monotonic + epoll) | `winmm.timeBeginPeriod(1)` + QPC required | yes (`mach_absolute_time` via `perf_counter`) |
| Sender process/thread priority | attempt `os.nice(-5)`, ignore failure | `THREAD_PRIORITY_TIME_CRITICAL` via ctypes | not exposed → **no-op**, recorded |
| Unprivileged ICMP | `SOCK_DGRAM` ICMP if `ping_group_range` allows | `IcmpSendEcho` via ctypes (no raw socket) | usually needs root → `ping` subprocess parse, best effort |
| Wi-Fi BSSID/RSSI/channel | `iw` / NetworkManager, best effort | WLAN API (`WlanQueryInterface`, `WLAN_NOTIFICATION_DATA`); `netsh` only as cached fallback | CoreWLAN via `system_profiler` parse, best effort |
| Keep-awake | `systemd-inhibit` (optional) | `SetThreadExecutionState` | `caffeinate` (optional) |
| Service manager | `systemd --user` unit | Task Scheduler XML | `launchd` plist |
| Token at rest | Secret Service | Credential Manager | Keychain |

Two consequences that are enforced in code, not just documented:

1. **The LAN/WAN verdict never depends on ICMP or Wi-Fi telemetry.** Gateway TCP connect is the
   primary LAN control; ICMP and BSSID/RSSI are corroboration. A platform that cannot supply them
   degrades `confidence` and sets `wifi_telemetry: unavailable` — it does not silently change the
   verdict and never fabricates a roam event.
2. **Every packet carries its provenance** (`rx_clock_source`, `timer_source`) and every report states
   the measured floor for that OS (`--calibrate` runs a loopback floor test once and stores it). A
   1 ms QPC floor on Windows is reported as such; nobody reads it as sub-millisecond.

Cross-platform mechanics that are easy to get wrong: spawn the children with `subprocess`
(`python -m connectiondoctor_agent.sender_child` / `.receiver_child`) instead of relying on
`multiprocessing` fork semantics; keep the atomic-write retry loop on **all** platforms (POSIX
`rename` is atomic, Windows `os.replace` can raise `PermissionError` while a reader holds the file);
resolve the config dir per OS (`%APPDATA%` / `$XDG_CONFIG_HOME` / `~/Library/Application Support`);
and treat POSIX priority bumps as optional (they need `CAP_SYS_NICE` on Linux and are not exposed on
macOS), so scheduling evidence never depends on them.

---

### 4.6 Restart semantics (defined here, tested in Phases 3 and 7)

| Event | Behaviour |
|---|---|
| Server pod restart (rollout) | Registration (salt, pinned tuples, key) is reloaded from SQLite and the session can continue, but the in-flight ring is lost → that interval is `instrument-restart` and **not** attributable. `Recreate` + exclusive port bind means no overlap. |
| Client sender child restart (crash) | Uses a **pre-allocated spare `stream_id`** (issued at registration, so a crashed child never has to mint one); the gap is bracketed by a closed segment end and a new segment start with a discontinuity record. Never classified as network loss; the pre-crash second may be unclosed → `provisional`. |
| Client machine reboot / sleep | Detected via `perf_counter` vs wall-clock divergence and missing heartbeats → `client-machine-sleep-or-freeze`. |
| Ledger upload late or never | Verdict stays `provisional`; dashboard shows `ledger: unreconciled` and the report refuses to name a network cause. |

### 4.7 Video-like traffic and reordering

**Why a separate mode.** The default media mode (160 B @ 50 Hz) is Opus-like. Teams video is
1200 B datagrams at ~1.5–2.5 Mbit/s (720p) up to ~4 Mbit/s (1080p), 30 fps, sent as **frame bursts**:
P-frames of 1–3 packets, an I-frame every ~2 s of 20–60 packets back to back. Inter-packet spacing
inside a frame is microseconds; between frames ~33 ms. That burst shape is exactly what a token-bucket
shaper (H3) and a duty-cycled Wi-Fi radio react badly to, and it is where reordering shows up.

**Frame model.** Synthetic stream, so frame boundaries are ground truth: `video` payloads start with an
8-byte frame prefix — `frame_id u16 | pkt_index u8 | pkt_count u8 | frame_type u8 (0=P, 1=I) |
reserved 3B`. Pacing is a token bucket per frame period with burst = frame size
(`--fps`, `--keyframe-s`, `--bitrate`, `--pkt-size`). No RTP, no SRTP, no codec: we are measuring the
network's treatment of a video-shaped packet train, not video quality.

**Reordering metrics** (per stream × family × 1 s bucket, plus per session):

- `reorder_count`, `reorder_rate`, `reorder_distance` (p50/p95/max, in packet positions),
  `reorder_density` (RFC 4737-style reordered/expected — the same quantity as "inversions", so it is
  defined once and used everywhere)
- `reorder_storm` events: ≥N inversions inside 1 s — a *distinct* class (typical of Wi-Fi A-MPDU or
  tunnel/ECMP resequencing), never reported as a stall
- uplink vs downlink reorder separated on the echo path: the server sees uplink order; the client
  compares its receive order against `arrival_index`. The recv ledger is uploaded **when a gap
  closes** (not only at session end), so the downlink half is available during the call, and the
  end-of-session reconciliation upgrades `provisional` → final rather than being the first look
- `late_*` at simulated jitter-buffer depths {0, 50, 100, 150, 200} ms:
  `late_loss_pct`, `effective_loss_pct = lost + late`
- frame damage: `frame_total`, `frame_damaged`, `frame_damage_pct`, `i_frame_damage_pct`,
  `frames_broken_by_single_packet` — the number that corresponds to "the picture broke up". Computed
  **per leg**: the server does the uplink leg, the client does the downlink leg from its own recv log
  and uploads it, so an uplink-only frame-damage figure is never presented as the whole story

**Honesty about the timing floor.** On Windows the receive timestamp floor is ~1 ms (QPC) against
~6.7 ms mean inter-packet spacing at 150 pps: inversions larger than ~2 ms are reliably detectable,
smaller ones are reported as `reorder_below_floor` rather than guessed. On Linux the client gets
kernel timestamps, so sub-millisecond inversions are resolvable. The report always states which regime
produced the number.

**Random payload is the point.** Metered links are out of scope, so the bytes are free — but the
payload stays random rather than an encoded clip: Teams media is SRTP, so any inspector in the path
sees noise for the real call, and our noise is the *closer* analogue. A real encoded stream would
add codec nondeterminism to a measurement whose value is that the same trace yields the same verdict.

**Volume pre-flight.** Every mode prints projected GB (rate × duration × families × echo policy)
and the dashboard shows it before start; `CD_SESSION_BYTE_BUDGET` is a runaway guard, not a cost cap.

**Rejected:** replaying a captured real RTP stream. It needs Teams' SRTP keys, carries other people's
media, and buys nothing over a synthetic frame train for measuring network behaviour.

### 4.8 Admission control (fail-closed)

Auth proves the caller is a known device. It does not prove a session should exist right now. The
server therefore starts **closed** and stays closed until an operator says otherwise.

**State machine**

| State | HTTP `POST /api/sessions` | UDP |
|---|---|---|
| `closed` (boot default) | `503 {"state":"closed"}` | authenticated packets from **already-active** sessions still work; anything else dropped and counted |
| `armed` (grant active) | `202 pending`, or auto-approve if inside the grant; a mode outside `allowed_modes` is an immediate **`403 mode_not_granted`** (never a request that pends forever) | unchanged |
| `session active` | — | pinned tuple accepted for that stream only |

**Grant** — `POST /api/admin/arm` (operator token):

```json
{"ttl_s": 900, "max_sessions": 1, "byte_budget": 50000000,
 "allowed_modes": ["audio","video","control","ws"], "allowed_devices": ["owner-laptop"]}
```

Rules: a grant **expires** at `ttl_s`; on expiry, any pending request is denied, and the state
returns to `closed` once the last session ends. Grants are **not persisted across a restart** — the
pod boots closed every time, which is the point. Restart does not contradict §4.6: previously active
sessions resume from their persisted registration and pins, but admission stays `closed`. *Resuming a
capture is not accepting new traffic.* Requests expire after 60 s unapproved. A request
carries the device label, source IP, mode set, rates and the projected volume, so approval is an
informed decision, not a rubber stamp.

**Flow**

1. Client: `arm`d server → `POST /api/sessions` → `202 pending` + 6-digit `request_code` printed in the
   client terminal and shown on the dashboard with its projected GB.
2. Operator: `POST /api/admin/requests/{id}/approve` (or the dashboard button). Danger: `load` and
   `mapping` are never auto-approved (D23).
3. Client: long-polls **`GET /api/requests/{request_id}`** (a pending request has no `session_id`
   yet) with its device token; on approval the response carries
   `{session_id, salt, key, udp: {v4, v6}, streams}`,
   handed over **once**, only to the same `device_label` that made the request.
4. End of run, `POST /api/sessions/{id}/stop`, TTL expiry, or `POST /api/admin/kill` → sessions end,
   pins die, state returns to `closed`.

**Kill switch.** `POST /api/admin/kill` **deletes the active registration and pin rows, marks the
sessions `stopped`, and purges the in-flight rings**, then re-enters `closed`. Measurements, gap events
and audit history are **retained** — a kill stops traffic, it does not destroy the evidence already
gathered. Keys are HKDF-derived, so there is nothing to "revoke":
removing the row is what stops traffic. The `closed` row in the state table above therefore means
"existing rows keep working"; after `kill` there are no rows. It exists because "the server is
generating traffic I didn't expect" must have a one-click answer.

**Where approval lives.** In the admin console (§4.10), which needs an admin token and is a separate
view from the device dashboard. A CLI path exists too (`curl` examples in the runbook) — approval
must not require a browser that might be unreachable during the very outage being diagnosed.

**What this does *not* do.** It does not gate the HTTPS port — an unauthenticated caller still gets
`/health` and the static shell, and nothing else (§8.1–8.10) — and it does not stop an existing
session when a grant expires mid-run — that would
truncate a capture. Expiry stops *new* work; `kill` stops everything.

### 4.9 Client UI (the app the owner actually looks at)

**Hard constraint first:** the UI must not be able to affect the measurement. It is a separate
process that renders `state.json` (atomic writes, §3) and tails `events.jsonl`. It never opens a
socket to the **measurement server**, never sends probe traffic, never writes session state. Checks
that need the network (TLS validity, clock offset, server state) are performed by the **agent** and
published into `state.json`; the UI only renders them, which is what keeps the import-boundary test
meaningful. If the UI
freezes, the capture continues; if the server dies, the UI keeps showing the truth with a `STALE`
banner. That single rule eliminates embedded GUIs that share the agent's event loop.

**Access model — a local URL, not a native app.** This is the decisive v1 choice: the client's UI is a
web page on loopback. No GUI toolkit, no Electron/Tauri shell, no tray requirement, no browser runtime
bundled.

| Aspect | Behaviour |
|---|---|
| URL | `http://127.0.0.1:8765/` by default — stable, therefore **bookmarkable** |
| Port | `--ui-port N`; `--ui-port 0` picks an ephemeral port and prints the URL |
| Bind | **Loopback only** (`127.0.0.1` and `::1`), never `0.0.0.0`, never a LAN address; asserted by test |
| Start | `connectiondoctor-agent run --ui` serves the UI with the session and opens the default browser; `connectiondoctor-agent ui` attaches to an already-running instance |
| Lifecycle | Closing the tab does not stop the capture; reopening lands on current state; the UI process can be killed and restarted at any time without touching a session |
| App-like (optional) | `--ui-app` launches the browser in app mode (`--app=http://127.0.0.1:8765/`): a window without tabs or address bar |
| Alerting (optional, later) | `--notify` fires an OS notification when a stall is captured; deferred until the first real capture |

**Stack:** static HTML/CSS/JS served from the wheel on that loopback URL,
`Content-Security-Policy default-src 'self'`, no CDN, no font fetch, no build step. Charts on
`<canvas>`; live updates 1 Hz via SSE from the local server, with `state.json` as the source of truth
so a reload always lands on current reality.

**Screens (state-driven, not route-driven):**

| # | State | What it must communicate in one glance |
|---|---|---|
| 1 | `pre-flight` | server URL, device label, keyring/token status, TLS + clock-offset check, **server `closed` → "not armed" with the arm hint** |
| 2 | `pending approval` | request code in large monospace + copy button, what was requested (modes, rates, projected GB), 60 s countdown, "denied/expired" as itself |
| 3 | `live` | verdict as axes (`who` / `where` / `direction` / `path_mode` + confidence), one card per mode (on/off, rate, families, echo policy), streaming area chart per mode, gap list with UTC + attribution + `provisional` marker, instrument-health row (clock offset ± uncertainty, ledger coverage, server hold, STALE ≥ 5 s) |
| 4 | `stall captured` | the trace **frozen** with the gap highlighted, uplink and downlink side by side, the evidence lines that produced the verdict, "copy timeline for the ISP ticket" |
| 5 | `report` | loss / late / reorder / frame-damage table, reconciliation status, export CSV + raw |

Plus a settings drawer: mode toggles and presets (§4.5), volume projection, `--keep-awake`, autostart
per OS, token/keyring management.

**Design direction.** `ui-ux-pro-max --design-system` returned *Dark OLED + Orbitron/JetBrains Mono +
"minimal glow" + cyberpunk keywords*. The palette logic is usable; the rest is the exact look the
`unslop` skill exists to remove. Resolution, stated so it is not re-litigated: **keep the operational
semantic colours (ok / warn / incident), the dark-first surface, and the data density; reject the
glow, the HUD display face, and every cyberpunk cue.**

- **Quiet chrome, one bright element:** the live trace is the only thing allowed to carry colour
  weight. Nav, cards, borders and labels stay in tinted neutrals with a single accent. Nothing glows,
  nothing pulses.
- **Type:** system UI stack for text (self-hosted, no network), one monospace for numbers/timestamps,
  `tabular-nums` so digits do not shift between 1 Hz updates.
- **No colour-only signals:** every verdict carries text + icon *shape* + line style; palette checked
  for deuteranopia, contrast ≥ 4.5:1 (4.5 on text, 3:1 on graphical objects).
- **Icons:** Lucide SVG set, 1.5 px stroke, no emoji in labels.
- **Motion:** transitions ≤ 150 ms, `prefers-reduced-motion` renders a static snapshot (the chart
  guidance from `--domain chart` demands exactly this), no infinite animation, no layout shift on
  update — chart bands are fixed-height.
- **Charting:** "Streaming Area Chart" over a 60–300 s ring buffer on canvas, with pause/resume and
  zoom as keyboard-operable controls, plus a text fallback (current value + trend) for screen readers.
- **Spacing:** 4/8 px scale, no arbitrary offsets; density tuned for reading the verdict at 2 m
  during a call.

The design system is persisted with `--persist --output-dir <repo>` so `design-system/connectiondoctor/
MASTER.md` is the reference for both this UI and the server dashboard — one visual language.

**Demo/test mode.** `connectiondoctor-agent ui --demo` renders all five states from checked-in
fixtures, so the UI can be built, reviewed and screenshot-tested with no server, no network and no
session. The same fixtures are the UI regression suite.

**Skills used, and for what:** `ui-ux-pro-max` (design-system pass, chart type, live-badge and
stale-state UX rules, a11y fallbacks), `design-system` (three-layer tokens → CSS variables),
`unslop` (as the override layer: audit list from `references/signs.md` applied as acceptance
criteria), `ui-styling` (component a11y and dark-mode guidance only — its React/shadcn stack is
**not** adopted, there is no node toolchain in this project).

### 4.10 Server web UI: admin console, client registry, audit

Two surfaces, one app, one design system (§4.9 MASTER.md): the **analysis dashboard** (read-only
timelines, gaps, exports) and the **admin console** (write). Both are static assets served from the
pod; every byte of data comes from token-authenticated `/api/*`.

**Role model**

| Token | Earns | Can |
|---|---|---|
| `device` | `request` | create a pending session, read/stop **its own** sessions, upload ledgers |
| `admin` | `admin` | everything below, plus all sessions, grants, clients, retention, audit |

**Boundary that keeps it honest:** *config through Helm, state through the UI.* The console cannot
change ports, image, MTU caps or `CD_HMAC_SECRET` — those are deploy-time. It owns runtime state:
admission, clients, limits, retention, kill.

**Credential registry** (`clients` table): `id, label, **scope(request|admin)**, token_sha256,
status(active|revoked), created_at, created_by, revoked_at, last_seen_at, last_seen_ip,
allowed_modes, byte_budget, notes`. `scope` is required — without it neither the two-authority rule
(D22) nor the last-admin guard can be implemented. Tokens are stored only as SHA-256; the plaintext is
shown **once** on creation/rotation.

**Bootstrap is break-glass, not a backdoor.** The Secret's bootstrap hash is accepted **only while the
database contains zero active admin tokens**. First admin created → bootstrap stops working. If the
PVC is lost (no admin rows), bootstrap works again, which is the recovery path; every use writes an
audit row with actor `bootstrap`.

| Action | Endpoint | Notes |
|---|---|---|
| Add client | `POST /api/admin/clients` | returns `{"client_id","label","token"}` — **once**, `Cache-Control: no-store`; token never logged |
| List / inspect | `GET /api/admin/clients` | label, status, last seen, byte usage, session count |
| Edit limits | `PATCH /api/admin/clients/{id}` | label, notes, `allowed_modes`, `byte_budget` |
| Rotate token | `POST /api/admin/clients/{id}/rotate` | new token shown once; old one invalid immediately |
| Revoke | `POST /api/admin/clients/{id}/revoke` | revokes tokens **and stops that client's active sessions** (explicit flag required to keep them) |
| Delete | `POST /api/admin/clients/{id}/delete` | only when revoked and no retained history remains |

**Console screens**

1. **Overview** — state (`closed`/`armed`), grant countdown, active sessions, pending requests, disk
   free, queue depths, `rxq_dropped`, version, uptime, instrument health. Kill switch.
2. **Requests** — pending list with device, modes, rates, projected GB, source IP; approve/deny.
3. **Clients** — the registry above, token reveal-once dialog, per-client limits, last-seen, revoke.
4. **Sessions** — live and historical; per-session timeline, gap list, verdict with confidence,
   `not measured` for inactive modes, force-stop, export CSV/raw.
5. **Retention** — age/size caps, current usage, "prune now", what would be deleted.
6. **Audit** — append-only table (`ts, actor, action, target, detail, src_ip, user_agent`) of every
   mutation and every auth failure; filterable, exportable, **no edit or delete endpoint**.

**Safeguards, because this console can generate traffic**

- Every mutation is audited *before* the response is returned (write-ahead), so a crash cannot lose
  the record of an arm/kill.
- Dangerous actions (`kill`, `revoke`, grant creation that includes `load`, retention prune
  that would delete live data) require a typed confirmation matching the target label; the server
  re-checks the confirmation string, it is not a UI-only gate.
- **Last-admin guard:** revoking the final active admin token is refused (409). **Rotating** it is
  allowed, but only as a single atomic replace (new token created and old revoked in one transaction),
  so a single-admin deployment is never locked out. The audited two-step (create a second admin, then
  revoke the first) is the recommended procedure and is in the runbook.
- Admin endpoints are rate-limited per token and per source IP; 401/403 responses are uniform.
- `Cache-Control: no-store` on anything containing a secret; token creation responses never rendered
  in the audit log or the server log, only the client id.
- CSRF: no cookies at all (bearer header in `sessionStorage`) plus `Origin`/`Sec-Fetch-Site` checks on
  writes — same rule as the client UI.

**Bootstrap.** Fresh deploy: Secret carries one admin token hash → open console → create a device
token → `connectiondoctor-agent enroll` on the laptop → arm a grant → approve. From then on the
Secret is untouched; everything else is UI.

**Backup note (honest risk).** Destroying the PVC destroys the client registry: every device must be
re-enrolled. The runbook includes `sqlite3 .backup` of the `clients`/`admin` tables to the owner's
machine, and the console shows a "registry last backed up" age.

---

## 5. Repository layout

```
pyproject.toml      config/settings.py (CD_* env)      Dockerfile      docker-compose.yml
src/
  main.py                 wiring, graceful shutdown, 5 tasks + writer thread
  logging_config.py       stdout + rotating file, secret redaction
  api/  server.py auth.py security_policy.py static/{index.html,app.js,style.css}
  udp/  protocol.py receiver.py sender.py session.py pinning.py
  analysis/ clock.py loss.py jitter.py gaps.py timeline.py attribution.py classify.py
  storage/ db.py schema.sql repository.py writer.py raw_writer.py retention.py
  services/ sessions.py reports.py
client/connectiondoctor_agent/
  main.py supervisor.py sender_child.py receiver_child.py control.py clock.py ledger.py
  verdict.py (atomic writes, STALE) upload.py config_dir.py
  platform/ timer.py icmp.py wifi.py priority.py credentials.py service.py
  ui/{index.html, app.css, app.js, charts.js, icons.svg, fixtures/*.json}
design-system/connectiondoctor/MASTER.md      (persisted ui-ux-pro-max direction, token source)
docs/ui/*.html                                (committed state snapshots for review)
docs/service-units/{systemd-user.service, launchd.plist, schtasks.xml, README.md}
tests/ unit/ integration/ fixtures/
helm/  Chart.yaml values.yaml templates/{deployment,service,udp-service,ingress,pvc,NOTES.txt}
.github/workflows/deploy.yml     tools/acceptance.py     docs/{runbook.md,field-checklist.md}
```

---

## 6. Phases

⏸️ = stop, report, wait for go-ahead.

### Phase 0 — Scaffold (S)
`pyproject.toml`, `config/settings.py` (`CD_*`, safe defaults: 1 replica, load tests off,
rate caps), `CD_SESSION_BYTE_BUDGET` with per-mode volume projection, `logging_config.py` with
redaction, `main.py` wiring + SIGTERM flush,
`GET /health` (no I/O, no auth), `GET /api/status` (instrument age, queue depths, `rxq_dropped`,
`ring_dropped`, disk free), Dockerfile skeleton, pytest/flake8 config.
**Gate:** `pytest` green; `/health` 200 locally; `flake8 --select=F821` clean.

### Phase 1 — Wire format, schema, UDP ingest (M)
- `protocol.py` + offsets table above + unit tests: round-trip, truncation, oversize, bad magic,
  bad MAC, timestamp-tamper (must fail MAC), replay-window rejection.
- `schema.sql` **defined here** (sessions/registrations, streams, buckets_1s, gap_events,
  control_samples, send_ledger, notes, wifi_samples, **clients**, **admin_audit**, schema_version) so every later phase writes
  into a settled schema.
- `receiver.py`: raw sockets (v4 + v6), cmsg parsing for `SO_TIMESTAMPING` and `SO_RXQ_OVFL`,
  drain-until-EAGAIN, per-stream bounded ring, `ring_dropped` accounting, no disk/network await.
- `clients.py`: registry CRUD, SHA-256 token creation/rotation/revocation, last-seen updates, the
  last-admin guard, and write-ahead audit rows (§4.10).
- `session.py`/`pinning.py`: **admission state machine (§4.8)** — boot in `closed`, grants, pending
  requests, approval, kill switch, all persisted only for the lifetime of the process; then
  registration, HKDF+salt persistence, tuple pinning, per-source and global quotas, per-session TTL
  and pps token bucket.
- `src/cli.py` — `arm`, `client-create`, `kill` using the bootstrap admin hash, speaking to the local
  API. This exists so Phase 1b can provision a grant **before the console exists** (Phase 5) without
  turning on `CD_ADMIT_ALL` on a public pod; `kubectl exec` into the pod runs it.
- `writer.py`: background thread, WAL SQLite, batched transactions, queue depth metric.
- **Gate:** 50 Hz loopback stream for 60 s with zero-delta `rxq_dropped`, `ring_dropped == 0`,
  correct rows in SQLite, and a deliberate 4× burst that *does* move the `SO_RXQ_OVFL` counter (and
  is detected as a Δ, not as a boolean), proving the counter is wired rather than decorative.

### Phase 1b — External reachability spike (S) ⏸️
Deploy the minimal chart (**hostNetwork + nodeSelector + ingress**) to
`connectiondoctor` (namespace = project name, per this server's convention — **not** `<project>-prod`, which was copied from ShopBot and does not exist here) before any analysis code exists. From the owner's LAN, send UDP over
**v4 and v6** and confirm: packet arrives with the true source tuple, source tuple is unchanged
after a 120 s pause, `doctor.9d3.de` serves HTTPS with a valid cert, and the pod's observed
source address is the CGNAT exit (v4) vs the owner's native prefix (v6).
Prerequisites: AAAA published on the wildcard (**done, verified** — §0); node IPv6 routable (**done**);
**the host firewall's UDP-443 and UDP-policy state read and recorded** (three cases in §7a — this is a
verification, not necessarily a change), plus `8180/tcp` only if the probe proves it is needed; the §7a
host prerequisites
re-checked, including that the v6 `*:443` listener survives a node reboot. Deviations are recorded explicitly, never papered over.

**Admission during the spike:** the server boots `closed` and the console does not exist until Phase 5,
so 1b provisions its grant with the Phase-1 CLI (`kubectl exec deploy/connectiondoctor -- python -m
src.cli client-create --label spike` then `... arm --ttl 900`) and runs inside it. `CD_ADMIT_ALL` is
**not** used on a public pod — the server refuses to start with it unless the API binds loopback — and
Phase 7's gate asserts it is absent from the deployed values. If the LoadBalancer fallback is ever chosen
instead of hostNetwork, this phase must **prove** the observed source tuple is the client's
(CGNAT/global) tuple and survives a 120 s pause — non-SNAT with `externalTrafficPolicy: Local` is
an expectation, not a guarantee, until measured.
**Gate:** a `docs/` note recording the actual observed source tuples, ports, families and any
deviation. No proceeding to build analysis on an unproven transport.

### Phase 2 — Analysis primitives (M)
`loss.py`, `jitter.py`, `gaps.py`, `timeline.py`, `clock.py`, `attribution.py`, `classify.py`,
all with injected clocks. Fixtures (synthesised, checked in): clean; 0.4 % random loss; 6 s
stall; reorder burst; duplicate storm; +2 s client clock jump (must not fabricate a stall); NTP
step mid-run (must mark `clock_unstable`, not a stall); ledger showing the client never sent
(must yield `client-send-stall`); **ledger unclosed for the gap (must yield
`insufficient-attribution`, not a network verdict)**; **`rxq_dropped` delta inside the gap (must
yield `instrument-uncertain`)**; gap overlapping a T3 pause (must yield `excluded:test-pause`,
never a send stall); gateway TCP dark with no roam evidence (must yield `LAN/WIFI/CLIENT-LOCAL`,
not `WAN`); v4 gap with v6 flowing (axis B → `family-specific`, scope `V4-ONLY`); v4 gap with no v6
available (`family_control: absent`); **relay: seq sent per ledger but absent at the
server → `direction: UPLINK-LOSS`**; **relay: server arrival whose echo is absent from the recv
ledger → `direction: DOWNLINK-LOSS`**; **relay: `echo_tx_dropped > 0` in the window →
`instrument-uncertain`, never downlink loss**; **relay: `server_hold_us` spike →
`server_hold_high`, never downlink loss**; contradictory inputs (`insufficient-attribution`).
**Reordering and video fixtures (§4.7):** reorder a known fraction of packets by 1/2/5/10
positions at 1 %, 3 %, 8 %, 20 % rates → the reported `reorder_rate`, `reorder_distance`
histogram and `reorder_density` must match the injected truth exactly; **a late but in-window packet closes the sequence hole and the gap event survives**
(`gap_closed_by_late_packet: true`, true duration retained, counted under `late_*`) — the fixture
asserts both facts, because "no gap at all" would contradict §3 axis 0b;
injected 150 ms delay → `late_loss` matches at the 150 ms buffer and not at the 200 ms buffer;
a dropped packet inside an I-frame → `i_frame_damage_pct` moves, `frame_damage_pct` moves more;
an inversion storm → classified `reorder_storm`, never `stall`.
**Echo-capacity fixtures:** dual-family `meeting` at full rate with 60-packet I-frame bursts →
`echo_suppressed == 0`; a deliberately undersized bucket → registration refused; an in-headroom
suppression → `echo_throttled` with `direction: unobserved`, never `instrument-uncertain`.
**Gate:** parametrised test over the full attribution ladder §3; property test
`sum(gap) + rx_duration == session_duration ± 1 bucket`.

### Phase 3 — Client agent core: sent + received + ledger + verdict (M)
Supervisor + **one sender child per rate class** (`audio`/`video`/`load`, each `timeBeginPeriod(1)`
and priority-bumped) + **receiver child** (own process/socket/priority for echo arrivals). Each mode
is a stream: own socket, own `stream_id`, own seq space, echo policy (`all`/`every:N`/`none`),
persistent v4 and v6 sockets, monotonic pacer with drift compensation, append-only **send and recv
ledgers**, atomic `verdict.md` / `state.json`
(with `updated_epoch`, per-layer `age`, `STALE` at **5 s**, matching §4.9 and §9), `client.csv`, single instance lock,
`--keep-awake`, `--demo-drop` for smoke tests, `connectiondoctor-agent mark` for in-call
annotations (writes locally, syncs later — the dashboard is unreachable during an uplink stall,
so marking must never depend on it); `--mode` / `--preset` CLI with per-mode volume pre-flight and
`--yes-volume`.
- `platform/` layer implementing the §4.5a matrix: timer (QPC + `timeBeginPeriod` vs monotonic),
  priority (best-effort), ICMP backend per OS, Wi-Fi telemetry per OS, credentials via OS keyring
  with a `0600` fallback, and service-unit generation (`--print-service-unit`).
- `connectiondoctor-agent enroll --server <url> --label <label>`: paste the token once, store it in the
  OS keyring, verify with `GET /api/me`, print the resolved label.
- A revoked or unknown token renders as `DEVICE REVOKED` / `NOT ENROLLED` in the UI and in the verdict
  file — never as a network failure.
- Pending-approval flow: `POST /api/sessions` → print the 6-digit `request_code`, long-poll for the key,
  render `PENDING APPROVAL` / `DENIED` / `CLOSED` states in `verdict.md` (a closed server must look like
  a closed server, not like a network fault).
- `--calibrate` loopback floor test whose result is embedded in every verdict.
- Service units for all three OSes checked in (`docs/service-units/`), each starting the agent
  without admin/root.
**Admission during the gate:** arm a grant via `curl` against a local server (§4.8) — no console exists
yet — and run the session inside it; the runbook keeps that recipe.
**Gate:** 10-minute run from Windows against local server; induced 3 s sender-side suppression
produces a `client-send-stall`, not a network verdict; a deliberately killed sender produces
`insufficient-attribution` (unclosed ledger), not a network verdict; verdict file updates at 1 Hz
throughout; verdicts are `provisional` until reconciliation and correct themselves if it
disagrees; measured timing floor recorded per OS (QPC + `timeBeginPeriod(1)` on Windows); the same
binary completes a 5-minute loopback session on Linux (and macOS if available) with `rx_clock_source` reported correctly.

### Phase 3b — Client UI (M)

- Static app in `client/connectiondoctor_agent/ui/` (`index.html`, `app.css`, `app.js`, `charts.js`,
  `icons.svg`), served at **`http://127.0.0.1:8765/`** (loopback only; `--ui-port N`, `--ui-port 0` for
  ephemeral + printed URL) with `CSP default-src 'self'`, no CDN, no external fonts, no build step.
  `--ui` opens the default browser, `--ui-app` opens app mode, `--notify` adds stall notifications; the
  UI process is separate from the senders (D24) and renders `state.json` only.
- One `ui-ux-pro-max --design-system ... --persist --output-dir .` run, committed as
  `design-system/connectiondoctor/MASTER.md`; CSS variables generated from it (three-layer tokens).
- The five states of §4.9, driven by `state.json` + checked-in fixtures; `--demo` renders all five
  with synthetic data so the UI is developable with no server and no session.
- Instrument-health row implemented literally: clock offset ± uncertainty, ledger coverage,
  `server_hold_us`, `STALE` at 5 s, `not measured` for modes that are off.
- Accessibility: keyboard-operable pause/resume/zoom/reset, visible focus, one atomic `aria-live`
  status for state transitions (never a bare changing number), contrast script, reduced-motion static
  snapshot, and a no-JS fallback where the local server injects the current state into the HTML.
- Committed HTML snapshots of all five states under `docs/ui/` for review; an optional Playwright job
  can add PNG diffs later, but no browser is required to build or accept v1.

**Gate:** page served and reachable at the printed loopback URL; a bind test proves it refuses
connections on any non-loopback address; all five states render from fixtures; keyboard-only pass;
contrast ≥ 4.5:1 by script;
**zero** network requests from the UI (assets grep + devtools); UI stays readable and correct with the
server stopped (STALE, no crash); no layout shift across a 1 Hz update (fixed chart bands, no font
swap); an import-boundary test proves the UI module opens no outbound socket and cannot start or alter a
session (network checks arrive pre-computed in `state.json`).

### Phase 4a — Relay, direction and family (R1/T3/T4/T5) (M)

**Server:** echo path on the receive loop (arrival index, verbatim payload, 24-byte trailer,
arrival-order immediate reply), non-blocking `sendto` with `ENOBUFS`/`EAGAIN` accounting, per-session
echo token bucket, `max_echo_growth_bytes` cap, `server_hold_us` measurement.
**Client:** recv-side ledger joined to the send ledger, per-packet four-timestamp chain, direction
split (`lost_uplink` / `lost_downlink`), recv ledger uploaded **when a gap closes**.
Plus: T3 pause ladder with `excluded` windows and same-socket enforcement; T4 uplink saturation with
caps; T5 control channel — `ping_fresh` and `ping_persistent` reported separately — Wi-Fi
BSSID/RSSI/channel/roam sampling and ICMP through the §4.5a platform layer (absence reported, never
faked); machine-sleep detection. **T2 needs no pacer**: the echo *is* the downlink measurement.

**Gate:** R1 echo round-trips on v4 and v6 and arrives in arrival order; the per-packet direction split
matches an injected one-directional block (server-side filter blocks **uplink** → `UPLINK-LOSS`;
blocks **echo** → `DOWNLINK-LOSS`); amplification never exceeds `request + 24 B`;
`echo_suppressed`/`echo_tx_dropped` visible in `/api/status`; one full T3 ladder with no false stall;
no datagram > 1200 B; a closed gap has its recv-ledger rows on the server within 5 s.

### Phase 4b — Half-open, video and reordering (M)

**WS bearer (`ws` mode, D27):** `GET /api/ws` upgrade behind the bearer token, one connection per
session per family, 1 Hz frame + echo with seq and client timestamp, server-side last-frame age and
`ping_fresh` cross-check, the scheduled idle ladder 30/120/300/600 s with a 900 s server idle timeout,
1 KiB frame cap. Half-open detection per §3 rule 5b.
**Video:** the `video` mode of §4.7 — frame prefix, token-bucket frame pacing, I-frame bursts,
`--fps`/`--keyframe-s`/`--bitrate`/`--pkt-size`; server-side frame-aware aggregation; reorder, late-loss
and **per-leg** frame damage (server computes the uplink leg, the client the downlink leg). Screen-share
shape (5 fps, near-CBR) is a parameter set, not a mode.

**Gate:** a locally blackholed WS (`iptables -j DROP`, 60 s) is reported with `path_mode: half-open` and a
separate `ws_reconnect` event, while a **fresh** HTTPS request in the same window succeeds — and the
verdict still carries `scope`/`direction`, proving axis C annotates rather than short-circuits; a scheduled 300 s idle that
resumes emits **no** event, and one that fails to resume is annotated `idle-expiry`; `video` at
1.5 Mbit/s for 10 min reports per-leg `frame_damage_pct` with I-frame bursts visible in the arrival
trace; an injected 3 %-by-2 reorder reproduces within ±0.2 % with **zero phantom stalls**; a
reconnect never closes a UDP gap.

### Phase 5a — Admin API + console core (M)

The admin surface of §4.10 — `/api/admin/{arm,grants,kill,requests,clients,sessions,retention,audit,
server}` plus `clients/{id}/{rotate,revoke,delete}` and `requests/{id}/{approve,deny}` — with the
credential registry (`scope` column), token lifecycle, last-admin guard, write-ahead audit, and the
**Overview / Requests / Clients** screens, sharing the §4.9 design system.

**Gate:** auth matrix (none / device / admin / revoked / bad) on every route; a device token gets 403 on
every `/api/admin/*` path; a created token is shown exactly once and appears in neither the server log
nor the audit detail; the last-admin guard refuses the final revocation; the audit row exists *before*
the mutation response; dangerous actions reject a wrong confirmation string **server-side**; grant
expiry and restart both return `closed`; `mode_not_granted` is a 403, not a hang.

### Phase 5b — Analysis dashboard + Sessions/Retention/Audit screens (M)

The per-mode analysis dashboard and the remaining console screens, same auth rules and design system:
**one card per mode** (a mode that was off renders `not measured`, never a green tick), **scope ×
direction** as separate axes, per-leg latency (`client_tx→server_rx→server_tx→client_rx`), echo
coverage, gap list with attribution + confidence, `PROVISIONAL` / `INSTRUMENT-UNCERTAIN` /
`ledger: unreconciled` / `server_hold_high` markers, `INSTRUMENT STALE`, clock-drift and
**family-control absent** banners, session notes (`label`, `call_started_at`, wired/wifi,
`teams_call_health` — brief §9 captured in-tool), CSV/raw export and the `stall-timeline.md`
generator.

**Gate:** dashboard renders a live local session with per-mode cards and `not measured` for off modes;
`PROVISIONAL` → reconciled transition renders correctly; `STALE` appears after a simulated freeze;
exports reproduce the fixture gaps; the audit screen is read-only over an append-only table; the
retention screen shows usage and a prune preview without mutating anything.

### Phase 6 — Retention + export (S)
Retention by age (7 d) and size cap (5 GiB) on a 1 h timer, `drops` metric, `stall-timeline.md`
generator joining gaps + notes + wifi samples for the ISP ticket, CSV export. Raw upload queue
deferred (local raw retained on the client for v1).
**Gate:** size cap enforced under synthetic 24 h fixture; export reproduces the fixture gaps.

### Phase 7 — Helm + CI finalisation (S)
Finalise the chart started in 1b, adding exactly the deltas from ShopBot listed in §7, plus
`helm lint` / `helm template` in CI, `pull_request` trigger (test+lint, no deploy), rollout
status **without** `|| true`, `--cov-fail-under`, `image.failOnErr`, `imagePullSecrets` value,
`startupProbe`, `terminationGracePeriodSeconds: 45`, `securityContext` with
`PYTHONDONTWRITEBYTECODE=1` and writable `/tmp` emptyDir, `dnsPolicy: ClusterFirstWithHostNet`.
**Gate:** `helm lint` clean; `helm template` renders; workflow on a PR branch runs tests and skips
deploy; a push to `main` deploys (the workflow triggers on push, **not** on tags — either add a tag
trigger or drop the tag claim, and v1 has no tag trigger) and `rollout status` fails loudly on a bad
image; **and the §7a host
prerequisites are re-verified after the upgrade** (`ss` shows `*:80`/`*:443`, `curl -6` → 200, sysctl = 0),
so a rebuilt node cannot silently regress to IPv4-only ingress.

### Phase 8 — Field protocol + first soak (M)
`docs/runbook.md` (how to run a session around a call, what each verdict proves/does not,
known limits: Python timing floor, one vantage point, no router/NAT counters, CGNAT exit IP),
`docs/field-checklist.md` (brief §9 questions + `teams_call_health` entry), `tools/acceptance.py`
(R1 echo v4+v6 incl. direction split, T3 ladder, T5 check, prints pass/fail).
- **Gate A (60 min):** one real run started before a call; outcome is either a captured,
  attributed stall or an explicit "instrument live, saw nothing" artifact.
- **Gate B (T8, 24 h):** continuous per-second coverage is proven — instrument heartbeat **and**
  ledger coverage ≥ 99.9 % of seconds, zero unclosed segments — and every stall is attributed.
  A clean 24 h run certifies *this probe's* path only; it does not formally exclude a
  Teams-specific route, and the report says so.

---

## 7. Helm chart: exact ShopBot fidelity + listed deltas

**Copied unchanged in structure and naming** (`helm/Chart.yaml`, `values.yaml`,
`templates/{deployment,service,ingress,pvc}.yaml`): label scheme
(`app.kubernetes.io/{name,instance}`), `Recreate` strategy, `randAlphaNum` rollme annotation,
liveness/readiness probe paths `/health`, `envFromSecret`, default PVC name `{{ .Release.Name }}-data`,
`local-path` storageClass, `clusterIssuer: letsencrypt-prod`, Traefik `websecure` annotations,
image tag `sha-<short>` from CI, `helm upgrade --install` in namespace `connectiondoctor`
with `--create-namespace`.

**Declared deltas (each must be visible in `docs/runbook.md`):**

| Delta | Why |
|---|---|
| `templates/udp-service.yaml`, rendered **only** when `service.udp.exposure=loadBalancer` (own name, own `udp:` values block; no `hostPort` in hostNetwork mode) | Traefik cannot carry UDP; must not inherit `service.port: 8180`. In the default hostNetwork mode a Service is unnecessary, so it is not rendered |
| `hostNetwork: true`, `dnsPolicy: ClusterFirstWithHostNet`, `nodeSelector`, `fsGroup: 10001` | D4 — true source tuple for T3; `fsGroup` because a non-root uid must write the `local-path` PVC |
| `service.udp.exposure: hostNetwork \| loadBalancer`, `externalTrafficPolicy: Local` (only ever `Local`), optional `loadBalancerIP` | Documented fallback path; `Cluster` is explicitly forbidden in comments |
| `containerPort` 8443/udp (value: `service.udp.port`, default 8443); `hostPort` only in the LB fallback | Exposure |
| `resources`: **identical to ShopBot** (requests 250m/1Gi, limits 2000m/3072Mi) — recorded here so nobody "optimises" the CPU limit later | CFS throttling drops packets → false loss |
| `terminationGracePeriodSeconds: 45`, `startupProbe` | Flush rings to SQLite; survive slow PVC |
| `securityContext`: non-root uid/gid 10001, `fsGroup: 10001`, `readOnlyRootFilesystem`, `drop: [ALL]`, `PYTHONDONTWRITEBYTECODE=1`, `/tmp` emptyDir | Hardening without breaking `python -m src.main` or the PVC write |
| `imagePullSecrets` value (template already supported it in ShopBot) | Parity |
| `NOTES.txt` | Post-install verification commands (UDP v4/v6, source tuple, cert) |

### 7a. Host prerequisites (outside Helm, and easy to lose on a rebuild)

These are not chart values; they are properties of the node. Losing them breaks ingress or the
measurement, and both would look like a network fault.

| Prerequisite | Why | How to set / verify |
|---|---|---|
| Traefik runs with `hostNetwork: true` (HelmChartConfig, `ports.web.port: 80`, `ports.websecure.port: 443`, `service.spec.type: ClusterIP`) | k3s servicelb exposes ports by **IPv4 iptables DNAT only** — there is no v6 socket, so an AAAA record would resolve to nothing | `sudo ss -ltn \| grep -E ':(80\|443)'` → `*:80` and `*:443`; `curl -6 https://shopbot.9d3.de/health` → 200 |
| `net.ipv4.ip_unprivileged_port_start=0` persisted in `/etc/sysctl.d/99-traefik-ports.conf` | Traefik runs as uid 65532; Kubernetes cannot grant `NET_BIND_SERVICE` to non-root, so it cannot bind :80/:443 | `sysctl net.ipv4.ip_unprivileged_port_start` → `0`; pod not in CrashLoopBackOff |
| DNS: wildcard `A` + `AAAA` → this node, nothing per project | All subdomain management lives in Traefik | `dig +short AAAA doctor.9d3.de @1.1.1.1` matches the node's v6 |
| **One dedicated UDP port** (`service.udp.port`, default 8443) permitted on v4 **and** v6 | The socket lives in the host network namespace (§2: servicelb has no v6 socket, so `hostNetwork` is required for the dual-stack differential — that is the instrument's primary hypothesis test), so the port is a **node** port and the bind is **exclusive**. A number another project already uses is therefore a real hazard: the first binder wins and the second crash-loops. A closing failure of `bind` is worse than an open port. The existing projects all use **TCP** 443/80 — different protocol, no socket conflict, and it proves nothing about UDP | `sudo ss -lunp \| grep -w <port>` → nothing bound; `sudo ufw allow <port>/udp` (v4 **and** v6 rules); `sudo ufw status \| grep '<port>/udp'`; and record whether ufw is even active (`sudo ufw status \| head -1`) and `grep -i '^IPV6' /etc/default/ufw` |
| **No** public port for the API. `8180/tcp` is the pod's internal listener only | Users reach the API exclusively through Traefik on :443; 8180 appears in no URL, no client config and no firewall rule unless something proves it necessary. With Traefik on `hostNetwork` the hop is node-local, so ufw INPUT normally does not apply -- but "normally" is not a measurement | Phase 1b tries without a rule; if `https://<host>/health` is unreachable while the pod is healthy, add `ufw allow 8180/tcp` and record that it was needed |
| **IPv6 health check**: use an off-link destination (`curl -6 https://ipv6.google.com`) or an inbound request with a Host header — **never** `ping6 fe80::1` | That gateway does not answer ICMPv6 echo on its link-local even when the path is healthy, so 100 % loss there means nothing. During a real upstream outage every in-guest layer looks correct: address global/not-tentative, `*:443` listening, ufw allowing both families, valid route, ARP for the gateway's IPv4 side REACHABLE, while 0 inbound v6 packets arrive and all v6 services on the node (not one app) are affected | `curl -6 -m8 -sS -o /dev/null -w '%{http_code}' https://ipv6.google.com` on the node; from outside, `curl -6` against two different projects on the same node |
| Our pod uses `hostNetwork` too | With `hostNetwork`, a declared `containerPort` **is a host port** for scheduling and binding. Traefik declares 80, 443 **and 8080** (its `traefik` entrypoint), so 8080 is not available to us | Our ports are **8180/tcp** (API, node-internal, reached by Traefik) and 8443/udp (measurement, unprivileged so a lost sysctl breaks ingress only — never both at once). `tools/check_render.py` refuses a chart that puts the API back on 8080 |

`docs/runbook.md` carries this list as a pre-deploy checklist, and Phase 7's gate re-verifies it after a
clean `helm upgrade` — because a rebuilt node recreates every one of these as a fresh failure.

The runbook also states: **never `helm upgrade` during a call.** The chart's `randAlphaNum` rollme
annotation restarts the pod on *any* values change, including a values-only bump, and a restart
destroys the in-flight ring (§4.6).

**Dockerfile ordering fix:** ShopBot installs the package before `COPY src/`, which with
`setuptools.packages.find` produces an empty package — harmless there (they run
`python -m src.main`) but fatal for a `connectiondoctor-agent` console script. Order:
`COPY pyproject.toml` → `pip install` runtime deps → `COPY src/ client/ config/` →
`pip install --no-deps .` → non-root uid/gid 10001 (matching `fsGroup`). PVC stays at ShopBot's
`15Gi` — parity, not a delta.

**CI deltas vs ShopBot:** add `pull_request` (test + `helm lint` only), drop the `|| true` on
`rollout status`, add `--cov-fail-under`, `concurrency` per ref, `helm template` render check,
and keep the `tr '[:upper:]' '[:lower:]'` image-name normalisation. Secrets: `KUBECONFIG`,
`connectiondoctor-secrets` — **only two keys now**: `CD_BOOTSTRAP_ADMIN_SHA256` (first admin, after
which the console manages every credential) and `CD_HMAC_SECRET`;
created out of band. After bootstrap, **no credential rotation touches the Secret** — clients and
admins are rotated in the console (§4.10), where the old token is invalid immediately.

---

## 8. Security invariants (testable)

1. No unauthenticated datagram may produce any outbound datagram. (Test: send junk, assert zero
   egress bytes on every socket.)
2. No HTTPS request may cause more than `N` paced packets to leave the pod; the pacer and the echo
   path target only a pinned tuple. (Test: register, then change the source tuple → zero downlink
   **and** zero echo.)
3. UDP pps and registration counts are token-bucketed per session **and per source /24 + /64**; the
   echo path has its own bucket so it cannot be driven as a reflector.
4. **Echo never amplifies:** a reply is at most `request + 24 B`, goes only to the pinned tuple, and
   exists only for a packet whose MAC verified. (Tests: replay a captured packet from another port →
   zero egress; oversize request → reply clipped to the cap; bucket exhaustion → `echo_suppressed`,
   not extra traffic.)
5. Malformed packets are counted and dropped before any per-session allocation (bounded memory).
6. **Per-device tokens only:** the registry stores `sha256(token)` in SQLite (the Secret holds just the
   bootstrap admin hash); comparison is
   constant-time over the hash; an unknown or revoked token returns the same uniform 401 as a missing
   one (no token-existence oracle). Successful auth resolves a `device_label` that is written on every
   session row and in one audit line per session (`device_label`, src IP, UTC, mode set).
7. Failed auth is token-bucketed per source IP (no unmetered guessing) and counted in `/api/status`;
   the token itself is never logged and `CD_*_SECRET|TOKEN` values are redacted at the logging layer.
8. Session credentials stay separate from device credentials: the UDP key is per-session, HKDF-derived,
   TTL-bounded, and never accepted as an API token (and vice versa).
9. Dashboard: CSP `default-src 'self'`, HSTS, no-sniff, no inline handlers, `Origin` check on writes,
   no cookies; the token lives in `sessionStorage` only, so it dies with the tab.
10. Payloads are random filler — no user data ever transits by design; ledger and packet data are
    metadata only.
11. **Closed by default:** with no grant, `POST /api/sessions` is 503 and no UDP pin can be created.
    A device token alone can never start traffic. (Test: fresh pod, valid device token → 503, zero
    packets accepted, zero egress.)
12. **Two authorities:** a device token cannot arm, approve, deny or kill. A request is delivered a
    key only to the `device_label` that made it, and only once. (Test: device token on every
    `/api/admin/*` route → 403; key fetch from a second device → 404.)
13. **The registry is not the Secret:** client and admin tokens live in SQLite as SHA-256 only; a
    plaintext token exists exactly once, in one `no-store` response, and never in a log or an audit
    row. (Tests: create a client, grep the server log and the audit table → zero hits; create twice
    → two distinct tokens.)
14. **The last admin cannot be revoked without an atomic replacement** (revoke-only is 409; a rotate
    that creates the successor in the same transaction is allowed), and every mutation requires an
    admin token and writes its audit row before responding. (Tests: revoke the only admin → 409; kill
    the process between the audit write and the response → the audit row survives.)
15. **The WS endpoint cannot be used as a relay:** echoes go only to the same connection, frames are
    capped at 1 KiB, per-session concurrency is capped, connections idle beyond the 900 s server timeout
    are closed, and an unauthenticated upgrade is rejected before any allocation. (Test: open 100 unauthenticated
    upgrades → all 401, zero retained objects; send a 64 KiB frame → closed with 1009.)
16. **Grants are self-limiting:** `ttl_s`, `max_sessions`, `byte_budget` and `allowed_modes` are
    enforced server-side; expiry leaves state `closed`; grants do not survive a restart. `load` and `mapping` never auto-approve. `POST /api/admin/kill` stops everything. (Test: grant
    with 1 session → second request pending; expired grant → 503; restart → 503.)

---

## 9. Verification

| Level | Command | Must show |
|---|---|---|
| Unit | `pytest tests/unit -q` | protocol/MAC/replay, metrics fixtures, full attribution ladder, retention |
| Integration | `pytest tests/integration -q` | in-process v4+v6 loopback, gap→attribution, auth matrix, `rxq_dropped` wiring (no external network) |
| Reorder | shim reorders 3 % of packets by 2 positions | reported `reorder_rate` = 3 % ± 0.2, distance histogram exact, **no stall emitted** |
| Video | `--mode video` 10 min + injected 150 ms delay | frame damage % and `late_loss` match injected truth; I-frame bursts visible in arrival trace |
| Relay | `pytest tests/integration -q -k relay` + acceptance | echo returns in arrival order, per-packet direction split correct, amplification ≤ request+24 B, suppressed/dropped counters exposed |
| Local e2e | `docker compose up --build` + agent | dashboard live, induced sender stall → `client-send-stall`, injected one-way block → `UPLINK-LOSS` vs `DOWNLINK-LOSS` |
| Client UI | `connectiondoctor-agent ui --demo` + fixture snapshots | five states render, zero external requests, `STALE` at 5 s, keyboard-only operable, contrast ≥ 4.5:1, no layout shift at 1 Hz |
| WebSocket | `pytest -k ws` + a local DROP test | 1 Hz echo RTT, half-open detected and labelled, reconnect measured, 64 KiB frame → 1009, unauthenticated upgrade → 401 |
| Admin console | `pytest -k admin` + a manual pass | client create/rotate/revoke end-to-end, token shown once, audit append-only, last-admin guard, wrong confirmation rejected server-side |
| Admission | fresh pod with a valid device token | 503 `closed`, zero UDP pins, zero egress; grant → pending/auto-approve per mode (`ws` and `audio` auto-approve; `load` always pending); `load` always pending; expiry → 503; restart → 503; `kill` → everything stopped |
| Cross-OS | CI matrix: `ubuntu-latest`, `windows-latest`, `macos-latest` (unit + agent import); loopback integration on ubuntu + windows | platform layer loads, `rx_clock_source`/`timer_source` reported per OS, missing telemetry declared not fabricated |
| Chart | `helm lint ./helm && helm template t ./helm` | valid manifests, UDP exposure, hostNetwork, no `Cluster` policy |
| CI | PR branch | tests + lint green, deploy skipped |
| Deployed | `tools/acceptance.py --host doctor.9d3.de` | v4 **and** v6 both pass, source tuple stable across 120 s, dashboard + cert OK |
| Field | 24 h soak (T8) | per-second heartbeat + ledger coverage ≥ 99.9 %, zero unclosed segments, every stall attributed |

**Definition of done:** given a ≥2 s silence, the system states direction, family, UTC
start/end, missing-packet count, whether the client actually attempted to send those packets,
**which leg of each relayed packet died (`client_tx→server_rx` vs `server_tx→client_rx`)**, whether
gateway/external TCP and the opposite family shared the gap, the clock state, and its own
confidence — with raw packets plus the send and recv ledgers retained to re-derive it.

**Detection and grading are separate.** Detection uses the per-mode `gap_threshold_ms` (§3 axis 0b) so
a 1 Hz stream does not fire on every interval. **Grading uses fixed, mode-independent criteria**, so a
slower stream or a sampling factor cannot make a test pass vacuously:

| Test | Fixed pass criterion |
|---|---|
| T1 / T2 | no gap event with silence **> 100 ms**; `loss_pct < 0.5` |
| T4 | no gap event with silence **> 100 ms** under uplink load (stricter than the brief's 200 ms) |
| T3 | `resume_ms < 1000` after every scheduled pause |
| T8 (24 h) | **zero stalls ≥ 2 s**: with 1 Hz sampling that is ≥ 2 consecutive missing packets, evaluated independently of the 3000 ms detection threshold, so a 2–3 s outage cannot hide |

If sampling (`--every N`) makes a criterion unresolvable (e.g. per-packet reorder at 1 Hz), the result
is **`inconclusive`**, never a pass. T6/T7 stay informational (brief §3 already measured MTU and
throughput); cutting them is a stated scope decision, not an omission.

---

## 10. Risks

| Risk | Impact | Mitigation |
|---|---|---|
| Server IPv6 lost (wildcard record removed, node v6 changes on rebuild, ingress regresses to v4-only) | strongest H1 control unavailable, and the failure looks like a path fault | §0 records the verified state, §7a is the rebuild checklist, Phase 7 re-verifies `curl -6` → 200 after every upgrade; the dashboard shows `family_control: absent` rather than implying v4-only results are complete |
| UDP blocked at node firewall / provider | no measurement | Phase 1b proves reachability before analysis is built; `CD_UDP_HOST`/port override |
| LoadBalancer + `Cluster` policy SNATs | false "client re-bound" on T3 | hostNetwork default; `Cluster` forbidden; Local mandatory in the fallback |
| Client-side silence mistaken for network loss | repeat of brief §5.8 | send ledger with coverage/closure records + separate sender process + `provisional` verdicts + `client-send-stall`/`insufficient-attribution`; the ledger only ever claims "userspace send attempted" |
| Kernel RX queue overflow reported as loss | false CGNAT diagnosis | `SO_RXQ_OVFL` baselined and delta'd, `rxq_dropped`/`ring_dropped` separate, writer thread, 2000m CPU limit, `lost_verified` gating; a zero delta only ever claims "no instrument queue overflow" |
| Windows timer coalescing / Modern Standby | phantom client gaps | `timeBeginPeriod(1)`, sender child priority, `--keep-awake`, machine-sleep detection, ledger proves intent |
| Pod restart mid-session | lost capture | salt+pinned tuple persisted; `Recreate`; grace 45 s; UI banner; runbook "don't deploy mid-call" |
| Relay puts the server's own send path in the loop | a server-side send stall would look like downlink loss | `echo_tx_dropped`/`ENOBUFS` counted, `server_hold_us` measured, either one → `instrument-uncertain`/`server_hold_high`, never a downlink verdict |
| Echo could become a reflector/amplifier | abuse, blocklisting | MAC + pinned tuple only, `request + 24 B` cap, per-session echo bucket, no reply to unauthenticated traffic (§8.4) |
| PVC growth from raw capture | disk full kills instrument | retention + size cap + disk metric in `/api/status` |
| Reordering arrives faster than the timestamp floor (Windows ≈ 1 ms vs 6.7 ms spacing) | sub-2 ms inversions unmeasurable, or misread as loss | late window 200 ms before any gap, `reorder_below_floor` bucket instead of a guess, Linux client uses kernel timestamps for the fine-grained runs |
| Video mode bandwidth (1.5–4 Mbit/s × 2 families × hours) | GB-scale sessions, PVC growth, ISP-visible load | opt-in profile, per-session **byte** budget, retention cap, dashboard shows projected volume before start |
| Platform telemetry gaps (no kernel RX ts on Win/macOS; ICMP and Wi-Fi differ per OS) | overstated precision, or a missing corroborating layer read as evidence | declared matrix §4.5a, per-packet provenance, measured floor per OS, LAN verdict anchored on gateway TCP |
| Keyring unavailable (headless Linux, locked Keychain) | unattended run cannot authenticate | `0600` file fallback with a visible warning plus `--token`/env override; nothing secret is ever written to the repo or CWD |
| Long-lived WS through NAPT may idle-expire | that is the finding, not a bug — but it needs a baseline | idle duration recorded with every half-open event; `ws_reconnect_ms` reported so a working reconnect is not mistaken for an outage |
| The admin console is a write surface that can generate traffic | a stolen admin token means a 50 Mbit/s stream on your line | bootstrap-only Secret, last-admin guard, rate limits, write-ahead audit, typed confirmation enforced server-side, one-click `kill`; `load`/`mapping` still require approval |
| PVC destroyed → client registry lost | every device must be re-enrolled at the worst moment | `.backup` of `clients`/`admin_audit` in the runbook, "last backed up" age shown in the console |
| Token rotation mid-soak | a device silently loses access | rotation is a console action that invalidates the old token immediately; the client surfaces `DEVICE REVOKED` as itself; the runbook says rotate between runs, not during one |
| Over-claiming | repeats the brief's history | confidence field, `no-stall-observed`, raw retention, absolute-OWD never claimed |

---

## 11. Open questions for the owner (defaults chosen, not blocking)

1. ~~IPv6 / AAAA~~ — **resolved**: wildcard AAAA published, dual-stack verified (§0).
2. ~~Single-node?~~ — **resolved**: one Contabo VPS (§0).
3. ~~Which UDP port~~ — **resolved**: a **dedicated** UDP port owned by this pod alone (default
   `8443`, `CD_UDP_PORT`). Not 443/udp, and not because 443/udp would collide: it would not (nothing
   binds UDP/443 while Traefik HTTP/3 is off). It is rejected on three measured grounds, all in §7a:
   the socket is **exclusive on the host** (a shared number invites a silent bind collision with any
   future QUIC listener), it would make an **ingress regression indistinguishable from a measurement
   failure** because 443/udp is a privileged port and depends on the same
   `ip_unprivileged_port_start=0` sysctl that Traefik needs, and it puts the measurement behind the
   *web* port in the operator's mental model and in the firewall audit. A high port costs nothing
   operationally and needs no sysctl. **Accepted trade-off, stated not hidden:** a high port is more
   likely to be filtered by some middlebox, so "blocked by port policy" is a possible finding — the
   tool must then report total uplink silence as *not observed* rather than as path loss, which §3
   already requires. If field data ever shows that pattern, the next experiment is a **second
   port** (a port-differential axis), not a redesign — the client learns the port at registration.
4. Is Python + a per-OS service unit acceptable (Task Scheduler / launchd / systemd --user), or is a
   single signed, self-contained binary needed for Windows?
   *Default: pip/pipx install + checked-in service units.*
5. Which OSes need real field support beyond "it runs"? macOS is the weakest (no unprivileged ICMP,
   CoreWLAN telemetry via `system_profiler`, no thread-priority API), so it is scoped as best-effort.
   *Default: Windows = acceptance target, Linux = full, macOS = runs + declares gaps.*

6. Raw packet captures: local only (default), or also uploaded?

**Owner decisions already locked in:** per-device bearer tokens (D9, §8.6); cross-platform agent with
Windows as the field/acceptance target (D5, D15, D16, §4.5a).

---

## 12. Review log

**Pass 1 — `opencode-go/deepseek-v4.1-flash:high` — verdict: needs-rework.** All blockers adopted:

| Finding | Resolution |
|---|---|
| B1 client send stall indistinguishable from path stall | §3 attribution ladder, send ledger, separate sender process, new verdicts, `--demo-drop` moved to a sender-side test |
| B2 server drops counted as loss | `SO_RXQ_OVFL` (+ `/proc/net/udp`), `rxq_dropped`/`ring_dropped`, `lost_verified` gating, writer thread, 2000m CPU, gate rewritten |
| B3 header 36 B not 32 B; MAC missed part of the timestamp; HKDF salt claim false | 40-byte header with normative offsets, MAC over `header[0:32]`, salt+pinned tuple persisted |
| B4 `externalTrafficPolicy: Local` mandatory; `PreferDualStack` cannot create v6 | hostNetwork default, LB+Local fallback, `Cluster` forbidden, v6 prerequisite in 1b |
| B5 no v4/v6 differential | concurrent dual-family default profile, family scope axis on every verdict and bucket (now composed as `scope/direction`) |
| B6 external verification only in Phase 7; client too late; schema too late | Phase 1b spike, client moved to Phase 3, schema in Phase 1 |
| B7 no source pinning → reflector | pinning on first authenticated packet, per-source quotas, §8 invariants |

Should-fix adopted: clock domains/`SO_TIMESTAMPING` software ts, relative OWD + asymmetry bound,
socket-level clock endpoint, `IcmpSendEcho` (no raw sockets), Wi-Fi BSSID/RSSI/roam sampling,
in-call marker, client-local authority for T2, T3 pauses excluded, ≤1200 B datagrams, Helm/CI
fidelity list. Cuts adopted: T6, T7 from v1, SSE, login/cookie, raw upload queue, three of four
docs, 5000 pps gate.

**Owner amendment (after pass 2) — the relay/echo requirement.** The owner's stated priority is a
*continuous stream whose packets the server timestamps and returns*, i.e. a call simulation. The
reviewed plan had only independent one-way streams (T1/T2) plus a downlink pacer, which cannot
attribute a direction to a specific packet. Added as **R1** and made the default preset: §1 D14,
§2 relay task + receiver child, §3 rules 6a–6c (direct uplink/downlink split), §4.1 echo trailer
with arrival index and server RX/TX times, §4.4 relay metrics, §4.5 modes, Phase 2
relay fixtures, Phase 4 relay implementation and gate, §5/§8 echo-non-amplification invariants,
§9 relay verification row, §10 outbound-drop and reflector risks. Echo adds `echo_tx_dropped`,
`echo_suppressed` and `server_hold_us` to the integrity gate so the server can never blame the
path for its own send stall.

**Pass 2 — `opencode-go/kimi-k3.1-pro:medium` — verdict: needs-rework.** Adopted:

| Finding | Resolution |
|---|---|
| Ladder order broken (T3 pause → false `client-send-stall`; gateway-dark → false `WAN`) | §3 rewritten as a fixed order: integrity gate → pause exclusion → ledger → machine → gateway-local → beyond-gateway → family differential; `LAN/WIFI/CLIENT-LOCAL` no longer requires roam evidence |
| `SO_RXQ_OVFL` mishandled (cumulative, delayed visibility) | baseline+delta with wrap, gap finalization deferred to the next ancillary packet, zero-delta reworded as "rules out instrument queue overflow only", `lost_verified` now also requires clock/source/ledger conditions |
| 1 Hz realtime↔monotonic pairs cannot support precise arrival deltas; `/api/clock` cannot return its own TX timestamp | bracketing interpolation with a validity window + `ts_bound_ns`, `ts_uncertain` packets excluded; `/api/clock` becomes a two-request exchange with an explicit dwell bound |
| Ledger cannot prove live/complete ground truth | coverage/closure records, 10 s uploads, `provisional` verdicts, end-of-session reconciliation, userspace-only claim, unclosed → `insufficient-attribution` |
| Mandatory brief §7 criteria missing or wrong | ICMP mandatory; full 10/30/60/120 ladder; 24 h T8 gate; T1/T2/T3/T4 thresholds encoded as tests; T6/T7 cut declared as scope |

Should-fix adopted: hostNetwork claims softened and made empirical in Phase 1b; Helm deltas
corrected (resources now parity at 2000m/3072Mi, PVC 15Gi, `fsGroup: 10001`, UDP Service only on
the LB path, no `hostPort` under hostNetwork); Windows atomic-replace retry + WLAN API preferred
over `netsh` polling; §4.6 restart semantics; `no-stall-observed` requires per-second heartbeat
**and** ledger coverage.

**Owner decisions (after pass 2).**

1. **Per-device bearer tokens** instead of one shared token (D9, later moved to the DB by D25): the map
   `device_label → sha256(token)`, sessions carry the label, revocation is per device, rotation is
   additive. Auth invariants §8.6–8.9 and the audit line are new.
2. **The agent must run on Windows, macOS and Linux**, and Windows cannot be assumed (so DPAPI is
   out). Consequences written into the plan: D5/D15/D16, the platform capability matrix §4.5a,
   `platform/` modules (timer, priority, ICMP, Wi-Fi, credentials, service units), service units for
   systemd/launchd/Task Scheduler, a cross-OS CI matrix in §9, three new risks, and the rule that
   LAN/WAN verdicts never depend on ICMP or Wi-Fi telemetry because those are the parts that differ
   by OS. Windows remains the acceptance target because it is where the Teams stalls happen.
3. **Video-like traffic and reordering tolerance are requirements, not extras** (D17/D18, §4.7):
   V1 720p / V2 screen-share profiles with a synthetic frame model and frame-burst pacing; reordering,
   late-loss at simulated jitter-buffer depths, and frame damage as first-class metrics; the 200 ms
   late window before any gap is finalized; reorder-storm as its own class; the timing-floor caveat
   stated per OS; Phase 2 fixtures and Phase 4 gates extended accordingly.
4. **Modes instead of profiles, toggled individually** (D19/D20, §4.5): a session is a set of streams
   with `stream_id` in the header, per-stream sockets/pins/seq spaces, per-stream echo policy, and
   presets as shorthand only. Defaults are `audio + control + ws`; `video`, `mapping` and `load` are off. Metered links are out of scope, so bandwidth is a guard-railed budget rather than a
   cost limit — but a mode that is off is always reported `not measured`, never clean. Per-rate-class
   sender children keep a video burst or bulk saturation from delaying the audio pacer.
5. **Fail-closed admission** (D21–D23, §4.8): authentication was answering *who*, never *whether,
now, for what*. The server now boots `closed`; an operator grant (TTL, max sessions, byte budget,
allowed modes/devices) enables requests; `load`/`mapping` always require explicit approval;
device tokens cannot arm, approve, deny or kill (admin tokens are a separate authority); the
key is delivered once, to the requesting `device_label` only; `POST /api/admin/kill` stops everything;
grants die with the process. A closed server must render as `CLOSED` on the client, never as a
network fault.
6. **A real client UI is a requirement, not a log file** (D24, §4.9, Phase 3b): local web UI served
   by the agent on `127.0.0.1` from `state.json`, static assets in the wheel, no Electron/Tauri/Qt, no
   build step, no CDN. Five state-driven screens, dark-first, one accent, the live trace as the single
   bright element. `ui-ux-pro-max` was run and its *visual* direction (Orbitron, "minimal glow",
   cyberpunk) is explicitly rejected under `unslop` rules while its palette semantics, chart guidance
   and a11y fallbacks are adopted; `ui-styling` contributes a11y/dark-mode guidance only, not React.
   The UI is a separate process so it can never stall a capture.
7. **The server needs a real admin console, and clients must be managed there** (D25/D26, §4.10,
   Phase 5): admission, clients, sessions, retention and audit with admin-token auth. That forced a
   structural change — the client registry moves from the Secret into SQLite, because "add a client"
   cannot mean "edit a Secret and roll the pod". The Secret now holds only a bootstrap admin hash and
   `CD_HMAC_SECRET`. Added: token shown once, last-admin guard, write-ahead audit, server-side typed
   confirmation for dangerous actions, per-token/IP rate limits, and an honest backup requirement for
   the registry.
8. **A `ws` mode** (D27, §4.5/§4.4, Phase 4): long-lived WSS per family, 1 Hz frame + echo, on by
   default, with half-open/`idle-expiry` classification. Rationale: per-request HTTPS cannot observe a
   socket that stays ESTABLISHED while nothing traverses it, and that is precisely the shape of Teams
   signalling and of DS-Lite NAPT idle expiry.

**Pass A (re-review after relay/video/modes/ws/auth/console/UI) — `opencode-go/deepseek-v4.1-flash:high`
— verdict: needs-rework.** The reviewer's headline was right: the transport core held, but the four
new layers were bolted on without retro-fitting, and three could emit a wrong verdict.

| Finding | Resolution |
|---|---|
| B1 200 ms late window made the brief's own 100 ms T1 criterion unfalsifiable, and killed the `micro` class | §3 0b split into **`gap_ms` (100 ms, detection)** and **`late_window_ms` (200 ms, sequencing only)**; a straggler records `gap_closed_by_late_packet` and never deletes the gap; classes rekeyed to gap duration |
| B2 `ws` idle design contradicted itself three ways; 1 Hz keepalive made NAPT expiry unprovokable | `ws` gets a **scheduled idle ladder 30/120/300/600 s**, excluded by rule 1, with a **900 s** server idle timeout so the server can never be the cause |
| B3 `PATH-HALF-OPEN` was circular and unreachable behind rule 5 | rule **5b now precedes 5**, requires all four conditions, adds `ping_fresh` vs `ping_persistent`, and falls back to `PATH-STALL-UNCLASSIFIED` |
| B4 `every:4` echo sampling broke the per-packet downlink split in the very mode it was introduced for | echo default is **`all`** for every mode; sampling, if used, carries `direction_basis: sampled(N)` and normalises `arrival_index`; frame damage is **per leg** |
| B5 registry schema had no `scope`, so the two-authority rule and last-admin guard were unimplementable | `scope(request\|admin)` column added; bootstrap is **break-glass** (valid only while zero active admin tokens exist), audited as actor `bootstrap` |
| B6 `kill` claimed to revoke HKDF-derived keys, which cannot be revoked | kill **deletes session/registration/pin rows and purges rings**; the `closed`-state exception now states it applies to rows that still exist |

Should-fix adopted across the plan: `no-stall-observed` now needs ≥ 99.9 % heartbeat coverage,
`ledger_coverage_pct ≥ 99` and recent `rx` (plus a session rollup = weakest evidence);
`stream_id` pre-allocated with a spare per mode; key delivery via `GET /api/requests/{request_id}`;
`403 mode_not_granted`; `SO_RXQ_OVFL` + `/proc/net/udp` named correctly; defined thresholds for
`server_hold_high`, `ws_frame_timeout` and idle windows; recv ledger uploaded **on gap close**;
`CD_ADMIT_ALL=1` named for the 1b spike and a curl-arm recipe for Phase 3; the API port is **8180**, internal only, because
hostNetwork puts Traefik's hop in INPUT; the LB fallback labelled **IPv4-only**; client UI's read-only
claim narrowed to "no socket to the measurement server" (network checks arrive pre-computed); recovery and a reconnect are now distinct events.

Consistency defects fixed: `diag`/D14/D20 preset contents, duplicated D17 row and the non-existent
`call` preset, Secret-era additive rotation in §7/§10, §11 questions already resolved in §0, wrong
open-question number, D13's document and SSE claims, a dangling "§8 says" reference, `lost_verified`
omitting echo/hold conditions, duplicated reorder metric, server-side `bssid`/`rssi` in a UDP bucket,
`msg_type` vs the redundant `echo-reply` flag, `send_ts_ns` rewritten on echo, a non-existent ack,
live-vs-reconciled `arrival_index`, sender-child classes that did not own every mode, and the
v4/v6 "combination" row that D12 makes the default.

Cuts adopted: `screenshare` and `down` and `bulk` modes (echo already measures downlink; screen-share is
a parameter set; T7 is informational), the DSCP experiment, three console screens collapsed into two
phases, and **Phase 4 → 4a/4b and Phase 5 → 5a/5b** so no gate carries eight features.

**Pass B (second opinion on the fixes) — `opencode-go/deepseek-v4.1-flash:high` — verdict: needs-rework.**
Pass B's job was to judge the fixes, and it found two that landed in form but not in effect:

| Finding | Resolution |
|---|---|
| B1 half-landed: an absolute 100 ms gap threshold fires on **every** 1 Hz soak interval (100 % gap rate, T8 unpassable) and contradicts §4.3's nominal-spacing rule | axis 0b now defines `gap_threshold_ms = max(100, 3 × nominal_spacing_ms)` → 100 ms audio/video, **3000 ms soak**, scaled by `N` when sampling; a gap requires silence *strictly greater*, so the brief's "no gap > 100 ms" is falsifiable rather than vacuous |
| B3 self-defeating: the `PATH-STALL-UNCLASSIFIED` fallback terminated the ladder, so a **total** stall (the product's whole purpose) produced no `scope`/`direction` | ladder restructured from one first-match chain into **three independent axes** (who was silent / where it broke / how it broke) plus an integrity veto; a total stall now yields `path/beyond-gateway/uplink/both/hard-down`, and rule 5 can fire with `ws` on |
| B2: "excluded from stall statistics" was prose only; the active phase between idles was undefined | axis A step 1 excludes **any scheduled pause** (T3 *or* ws idle); `ws` gets a defined cycle — **120 s active**, then 30/120/300/600 s idle |
| B5: single-admin deployment could never rotate its token | revoking the last admin stays refused (409), but **atomic replace** is allowed; two-step is the audited recommendation |
| B4: `direction_basis` was missing from the metric list; sampling did not scale the gap threshold | added to §4.4; `nominal_spacing_ms` is `N`-scaled |
| new defect: one fault, two labels depending on ladder phase | resolved by the axis split — axis C annotates (`half-open` / `hard-down`), it never chooses the label |
| new defect: echo bucket could self-throttle, making every default session `instrument-uncertain` | bucket must be **≥ 2× configured rate**, validated at registration; in-headroom suppression yields `echo_throttled` and `direction: unknown`, not a poisoned bucket |
| new defect: datagram arithmetic (1208 B and 1232 B "≤ 1200 B") | exact sizing: payload **≤ 1160 B**, and **≤ 1136 B** with echo enabled |
| new defect: `ws` had no admission class; duration cap 6 h vs a 24 h gate; `STALE` 15 s vs 5 s | `ws` auto-approves; cap **6 h default / 25 h with a `soak` grant**; `STALE` unified at **5 s** |

Dangling references cleared: cut modes removed from D23 and the risk table, `uplink` → `soak` preset,
preset list completed with `mapping`, the phantom downlink pacer removed from §2, V1/V2 wording reduced
to `video`, the §4.2/§4.8 response fields aligned, and the grant example now includes `ws`.

**Pass C (final gate) — `opencode-go/kimi-k3.1-pro:medium` — verdict: needs-rework.** Every finding was
about a fix that worked in the specific case but failed in the general one:

| Finding | Resolution |
|---|---|
| Scheduled-pause exclusion also hid a **failed resume**, defeating T3's `<1 s` and the ws `idle-expiry` finding | only `t_start…t_end` is excluded; a **resume watch** opens at `t_end` and grades `resume_ms` against 1000 ms (T3) / 2000 ms (ws), emitting `failed-resume` and running it through axes B/C |
| Ledger completeness sat in the integrity veto **and** on axis A (contradiction; machine freeze would be mislabelled as a send stall) | ledger removed from the veto; **positive machine-freeze evidence now precedes the ledger** (`perf_counter` divergence, `machine_sleep`), and `client-sender-exit` is distinguished from `client-send-stall` by the sender heartbeat |
| The composed verdict **invented downlink evidence** during a total stall and had five parts against a four-part schema | `direction` is now **per leg** (`loss`/`flowing`/`unobserved`); a total uplink silence yields `down: unobserved`; the verdict is five explicit fields, `A:path B:beyond-gateway up:loss down:unobserved mode:hard-down`; `hard-down` requires a **failed** fresh probe *and* a ws timeout, otherwise `half-open`/`not-observed`, and `n/a` when axis A is not path |
| Detection thresholds leaked into **grading**, so a 2–3 s soak outage could hide and sampling could relax T1 | detection (per-mode `gap_threshold_ms`) is now separate from **fixed grading**: T1/T2/T4 >100 ms, T3 <1000 ms, T8 **≥2 s** (≥2 consecutive missing packets at 1 Hz); unresolvable-by-sampling → `inconclusive`, never pass. The Phase 2 fixture that said "no gap for a late packet" was corrected to match axis 0b |
| Echo bucket validated on rate only, so an I-frame burst or the second family could still throttle it | validation is now **aggregate**: `bucket_rate ≥ 2 × Σ(echo rates)` and `bucket_burst ≥ max frame packets × payload`, with a dual-family `meeting` + I-frame fixture; one suppression consequence stated once (`echo_throttled` → `direction: unobserved`) |
| `pkt_size ≤ 1168 B` still allowed 1208 B | **≤1160 B**, **≤1136 B with echo**, enforced at registration |
| "last admin cannot be revoked *or rotated*" contradicted atomic rotation | reworded to "cannot be revoked **without** an atomic replacement" (§4.10 and §8.14) |
| `kill` deleted sessions and so destroyed evidence | kill deletes **active registrations/pins**, marks sessions `stopped`, retains measurements, gaps and audit |
| Sampled `arrival_index ÷ N` was presented as reorder normalisation | sampled streams report **`reorder: unobserved`**; no scaled guess |
| Helm/CI drift: `udp.exposure` vs `service.udp.exposure`, missing `image.failOnErr`, "pushed tag deploys" without a tag trigger | keys reconciled, `image.failOnErr` added, and the workflow's real trigger (push to `main`) stated instead of a tag claim |
| First-run: no way to provision a grant before the console exists; `CD_ADMIT_ALL` was proposed on a public pod | **`src/cli.py` (`arm`/`client-create`/`kill`)** added to Phase 1, used via `kubectl exec` in 1b; `CD_ADMIT_ALL` is now refused unless the API binds loopback |

Confirmed sound by pass C and deliberately left untouched: the 100 ms audio/video threshold and its
strict `>`, the ws 120 s active / 30-120-300-600 s idle / 900 s server timeout cycle, echo `all` with
explicit `direction_basis`, per-leg frame damage, gap-close ledger upload, the `scope` column with
zero-active-admin break-glass, and the ShopBot chart mimic with the hostNetwork delta.
