# PROJECT BRIEF — ConnectionDoctor

**Audience:** the next AI/engineer picking this up. Everything below is established
fact from a multi-hour investigation, with the measurement method and confidence
stated. Read the "Misdiagnoses" section before proposing a cause — several
plausible-sounding theories were already tested and are wrong.

**Date of investigation:** 2026-12-07 (all times Europe/Berlin, CET/UTC+1).
**Repo state at handoff:** empty repository, `main` branch, no commits.

---

## 1. The problem, in the owner's words

> "sometimes my internet connection just takes very long to load"
> "When it runs, it is fast. But sometimes there is just nothing going through. Not slow, basically nothing."
> "Multiple devices experience bad connection in this network."
> "All fixes have to be in the network, not on this machine."

Then, the decisive symptom (two Teams calls, two different colleagues at two
different locations):

> "They stated that they had trouble understanding me. However, I did not see any
> dropped packages."
> "He understands me at the start when I speak, then he hears nothing and at the
> end hears me again."

**Refined problem statement:** intermittent, whole-house connectivity stalls
("nothing goes through"), plus an *outbound voice* stall during Teams calls with a
distinctive profile: audio flows → stops entirely for a period → returns. The
owner's tooling showed no dropped packets, because Teams audio is UDP with no
retransmission and degrades from jitter/burst loss that packet counters do not show.

The owner explicitly rejected client-side remediation. **All fixes must be
network-side** (router / ISP / configuration), and the owner is willing to host a
server to test from.

---

## 2. Environment and topology (verified)

| Item | Value | How verified |
|---|---|---|
| Connection type | **Fibre**, external ONT/modem, Ethernet WAN into the router | FRITZ!Box UPnP `WANAccessType=Ethernet`; owner statement "No DSL in sight. btw. Fiber connection" |
| Contracted speed | **600 / 300 Mbit** (down/up) | Owner |
| ISP | **Purtel** | Router log: `aftr.fra.purtel.com`, PoPs `mx.fra1/2/4/5/6` |
| Router | **FRITZ!Box 7530 AX** | UPnP device description + login page |
| Firmware | FRITZ!OS **8.50** (auto-updated from 8.25 on 15.11.26) | Event log |
| IPv4 WAN | **DS-Lite with CGNAT** | Log: `IPv4 wird über DS-Lite genutzt`; traceroute hop 2 = `100.83.43.13` (100.64/10) |
| IPv4 path MTU | **1452** (1452 ok, 1453 fails) | DF-ping bisection to 8.8.8.8; consistent with DS-Lite's 48-byte overhead |
| Public IPv4 (exit) | `194.99.110.231` — carrier AFTR pool, not the owner's | `curl -4 https://api.ipify.org` |
| IPv6 | Native, prefix `2a01:41e3:505a:7100::/56` | Log + `api64.ipify.org` |
| DHCP DNS | Hands out **only `192.168.1.1`** → every client resolves through the router | `Get-CimInstance Win32_NetworkAdapterConfiguration` |
| Wi-Fi | 3× FRITZ! repeaters, **all with 1 Gbit LAN backhaul** (AP mode) | Owner; router log names `fritzRepeaterOg/Eg/Heizraum/Klaus` |
| Second router | FRITZ!Box **7490** was on `192.168.1.62` — **removed** during the investigation | Log shows its UPnP churn 15.–20.11; host now unreachable, absent from ARP |
| Telephony | **IP/SIP telephone system on the LAN**; the **FRITZ!Box itself holds the provider trunk** | Owner; port **5060 open on 192.168.1.1**, no other host on .2–.120 listens on 5060 |
| Test client | Windows 11, Wi-Fi (Qualcomm FastConnect 6900), PowerShell 5.1, curl 8.12.1 | — |

---

## 3. Measured facts (with method and confidence)

### 3.1 Throughput
| Measurement | Result | Method |
|---|---|---|
| Download | **427–467 Mbps** (both IPv4 and IPv6) | 25 MB GET from `speed.cloudflare.com` |
| Upload, single stream | **~96 Mbps** | 25 MB POST to `speed.cloudflare.com/__up` |
| Upload, 2 parallel streams | **185 Mbps aggregate** | Same, concurrently — proves the 96 Mbps is per-stream, not the link |
| Wi-Fi link rate | **573 Mbps ↔ 2.4 Gbps** depending on AP association | `Get-NetAdapter` sampled over time |
| Interpretation | Download is at the Wi-Fi 2×2 AX ceiling, not an ISP fault. Upload asymmetry vs 300 Mbit contract is unexplained but **not** shown to be a fault. | — |

### 3.2 Latency, loss, jitter
| Measurement | Result | Method |
|---|---|---|
| ICMP to 8.8.8.8 / 1.1.1.1 | 6–14 ms, **0 % loss** | 10–60 ping samples, repeated |
| Gateway 192.168.1.1 | 4–9 ms avg, max 71 ms | Repeated samples |
| Per-hop loss to 8.8.8.8 | **0 % on every hop** | `pathping -n -h 6 -q 30` |
| IPv4 vs IPv6 RTT | Statistically equal (v4 6.3 ms, v6 7.2 ms) | Interleaved sampling |
| Bufferbloat, **download** saturated | 8 ms avg / 14 ms max | Ping during 60 MB download |
| Bufferbloat, **upload** saturated | gateway 4 ms, internet 14 ms avg / **24 ms max** | Ping during 600 MB sustained POST |
| TCP retransmissions | **0** across 50 MB down + 33 MB up | `netsh interface ipv4 show tcpstats` deltas |
| ICMP "fragmentation needed" delivery | **15/15** | Repeated DF pings at 1440 bytes |
| DNS via router resolver | 22–32 ms avg, **216 ms worst** (cache hits 2–3 ms) | `Resolve-DnsName -Server` |
| DNS direct to 1.1.1.1 | 18 ms avg | Same |

### 3.3 HTTP probe baseline (client-side watcher, 07.12 13:41–14:05)
- **747 probes, 0 failures, 0 inconclusive**, 30 probes/minute, no sampling gaps
- Latency p50 123–163 ms, max < 1.1 s per minute, steady
- All four layer probes (gateway / CGNAT hop / IPv4 / IPv6) **0 lost**

### 3.4 UDP media path (client-side, at rest only)
- STUN binding requests over UDP succeed: `stun.cloudflare.com:3478` 19 ms,
  `stun1.l.google.com` 16 ms
- 1 Hz continuous probe: 36 probes, 0 lost, RTT p50 15 / p95 18 ms, jitter 5 ms
- **No stall has yet been captured during a call** — this is the main missing datum.

### 3.5 Router event log (export 15.11.–07.12.2026) — dated findings
| Finding | Date | Current? |
|---|---|---|
| Nightly provider forced disconnect + **13-minute IPv4-only gap** (07.12: IPv6 up `01:31:44`, IPv4/DS-Lite up `01:44:45`) | every night, 01:29–01:58 | **YES, ongoing** |
| SIP registration rejected, `Gegenstelle meldet Ursache 403` + a logged telephony outage | **20.11.26** | NO — ~17 days old, happened on the day the 7490 was removed |
| 5 GHz **DFS radar** blockages (channels 52–64, 100–128, 10-minute band loss) | 15.–18.11.26 | NO — none since |
| FRITZ!Box 7490 UPnP port churn (5060/443/7078-7079) | 15.–20.11.26 | NO — box removed |
| **No daytime WAN disconnect in the entire log** | 21.11–07.12 | — |

**Important caveat:** absence of daytime disconnects in the *router log* does not
prove the daytime stalls are not network — the box does not log UDP media stalls,
sub-second dropouts, or Wi-Fi client micro-stalls.

---

### 3.6 24-hour continuous run (2026-12-07 13:40 → 2026-12-08 13:40)

**HTTP/TCP watcher:** 43,136 URL probes — **99.96 % ok**, 9 failures, 7 inconclusive.
28,776 layer probes: **gateway 0 lost**, CGNAT 1, IPv4 1, IPv6 2 (one at the nightly
reconnect). Hourly p50 127–156 ms, p95 470–535 ms — **no diurnal or evening
pattern**, so ISP peak-hour congestion is not a factor.

**Rare but severe stalls exist:** 14 probes >2.5 s (0.032 %), including **two 15 s
stalls** (youtube 07:15 and 11:03 — one with TTFB 13.9 s, i.e. the stall was mid-
body, not connect) and several 4–8.7 s TTFB stalls (serverfault ×4, all IPv4 to the
same IP; letsencrypt 8.0 s; dhl 4.8 s; gitlab 4.6 s).

**UDP media probe (1 Hz, one persistent socket):** 82,958 probes, **8 lost
(0.01 %)**, jitter 4 ms. Exactly **one real stall: 5 s at 01:43:47**, coincident
with the nightly WAN reconnect (public IPv6 prefix changed at 01:44:04). Three
single-packet losses clustered 17:10–17:14 on 07.12.

**Conclusion so far: no daytime multi-second UDP stall was captured.** Two readings,
both open: (a) the fault is specific to the **Teams media path** (Microsoft relays,
UDP 3478–3481) and does not show on Cloudflare STUN, or (b) no affected call
occurred inside the window. This is the strongest argument for the server project:
measure a Teams-like stream to an endpoint we control, on the route Teams uses.

**Tooling caveat found and fixed:** the classifier used **p95 only**, so the two
15-second stalls did **not** flip the verdict — it reported HEALTHY throughout. A
rare 15 s stall is exactly the symptom the owner reports, so p95 is the wrong
statistic on its own. Fixed: any probe >5 s forces `DEGRADED`, every >5 s probe is
written to `events.log`, and the verdict now shows the worst probe in the window.

## 4. Hypotheses, ranked (with what would confirm each)

**H1 — UDP media-path stall (best fit for the Teams symptom).**
Audio flows, stops, resumes. Candidate mechanisms:
- CGNAT/AFTR **UDP mapping expiry** → return or outbound audio path dies until
  re-binding (matches "silence in the middle, then back").
- Burst loss on the uplink that TCP/ICMP sampling never sees.
- Teams ICE re-negotiating to a dead relay path.
*Confirm with:* a server-side UDP stream that records per-packet arrival gaps and
timestamps the stall; correlate with call time. **Not yet measured.**

**H2 — Wi-Fi/AP layer stall.** Roaming across 3 APs, power-save wake-up, DFS
channel vacating. *Confirm with:* gateway ICMP/TCP sampled at 1 Hz during a stall
(if the gateway also goes dark, it's local RF, not the line). Partially excluded:
the HTTP watcher saw no gaps, but its 12 s cadence is too coarse.

**H3 — Uplink shaping/policing.** Single-stream upload caps at 96 Mbps against a
300 Mbit contract while 2 streams reach 185 Mbps — consistent with a token bucket.
Such shapers can add jitter to small packets. *Confirm with:* server-side
inter-arrival jitter measurement on a Teams-like stream, with and without
concurrent upload load.

**H4 — DS-Lite tunnel fragility.** The tunnel is CPU-bound on this router class,
re-establishes 13 minutes slower than IPv6 each night, and forces MTU 1452.

**H5 — Local audio capture.** Three capture endpoints are ACTIVE on the client:
`CABLE Output (VB-Audio Virtual Cable)`, `Microphone (Realtek)`,
`Microphone Array (AMD)`; Steam Streaming Microphone endpoints also installed.
A virtual-cable or mute-on-idle device can produce silence mid-stream. **Lower
priority** — the owner says the setup always works as expected, and the
"start → silence → back" profile with *two independent* remote parties fits a
path stall better. Keep it as a control, not the primary theory.

---

## 5. Misdiagnoses already made — do not repeat these

1. **"It's DNS."** Real but minor (22–32 ms vs 18 ms direct). Cannot produce a blackout.
2. **"It's MTU/PMTUD."** Measured: path MTU 1452, ICMP frag-needed delivered 15/15,
   0 retransmits both directions. No fragmentation fault exists.
3. **"It's the DS-Lite tunnel's jitter."** An early 60-ping sample suggested 3.4×
   jitter vs IPv6; a later, larger sample showed the opposite. **Retracted** — it
   was noise. The DS-Lite case rests on MTU 1452, CGNAT and the nightly 13-min gap,
   not on jitter.
4. **"It's bufferbloat."** Tested both directions under saturation: no bloat.
5. **"It's the FRITZ!Box 7490 double NAT."** It was real in November, but the box
   has been removed. Stale finding.
6. **"It's the SIP 403 / telephony fault."** Logged **20.11.26**, ~17 days before
   the investigation, during the 7490 changeover. No telephony event since. Stale.
7. **"It's DFS radar."** Logged 15.–18.11 only, nothing in the following three
   weeks. Plausible risk, not current evidence.
8. **"It's the microphone."** Asserted from clean TCP probes at 12 s intervals —
   structurally unable to see a multi-second UDP stall. The owner correctly
   rejected this. **This is the mistake that motivated this project.**

**Lesson for the next AI:** TCP/ICMP sampling at multi-second intervals cannot
diagnose UDP voice stalls. Measure the media path, at 1 Hz or better, on both
directions, from a vantage point that can see one-way loss.

---

## 6. Why a server is the right instrument

Every client-side test so far shares one blind spot: the client can only measure
*round trips it initiates*, and mostly over TCP. A server you control unlocks:

1. **One-way measurement.** The client sends a continuous UDP stream; the server
   records per-packet arrival, so it can state *"packets stopped arriving at
   T+312 s and resumed at T+318 s"* — precisely the Teams symptom.
2. **Direction separation.** Uplink-only loss vs downlink-only loss becomes
   distinguishable (the colleague "can't hear me" = uplink).
3. **NAT/CGNAT mapping lifetime.** Pause the stream for N seconds, resume, and
   observe whether the mapping survives — this directly tests H1.
4. **Load interaction.** Saturate the uplink while the media stream runs, mirroring
   a call during a backup/sync, without the client guessing.
5. **A ground truth timeline** to correlate with router logs and call times.

---

## 7. Proposed test suite for the server

Media-like profile throughout: 20 ms packets, 40–64 kbps (Opus-like), sequence
numbers + sender timestamps, 10-minute sessions minimum.

| ID | Test | Metrics | Pass criteria |
|---|---|---|---|
| T1 | **UDP uplink stream**, client→server, 1 Hz–50 Hz | inter-arrival gaps, loss %, burst-loss distribution, one-way jitter, per-second timeline | no gap > 100 ms; loss < 0.5 % |
| T2 | **UDP downlink stream**, server→client | same, reverse | same |
| T3 | **Mapping-lifetime probe**: stream, pause 10/30/60/120 s, resume | does traffic resume without re-binding? time to resume | resume < 1 s, no server-side silence |
| T4 | **Media under load**: T1 concurrent with uplink saturation | gap/loss/jitter delta vs idle | no gap > 200 ms under load |
| T5 | **Control channel**: TCP + ICMP at 1 Hz in the same window | correlate layer: if UDP dies but TCP/ICMP live → CGNAT/UDP-specific; if all die → WAN or Wi-Fi | — |
| T6 | **Path characterisation**: path MTU from both ends, DS-Lite/AFTR detection, per-hop loss | MTU, hop loss, RTT | informational |
| T7 | **Asymmetry**: bulk up vs down | sustained Mbps each way, single and parallel streams | informational |
| T8 | **24 h soak** with 1 Hz sampling and a live status endpoint | stall count, durations, timeline | zero unexplained stalls |

**Deliverables**
- **Server component:** UDP listener + TCP control, raw per-packet CSV/JSONL,
  `/status` JSON, small HTML dashboard, stall alerting (gap > 2 s).
- **Client agent (Windows):** runs in background, streams to the server, writes a
  live local verdict file (same pattern as below), survives restarts.
- **Analysis:** stall timeline joined with client-side and router-log timestamps.

**Requirements**
- UTC timestamps end-to-end; client and server clocks must be comparable
  (report clock offset).
- Low bandwidth by default (< 1 Mbit/s), explicit opt-in for load tests.
- Must work over **both** IPv4 (through DS-Lite/CGNAT) and IPv6, and report which
  family each measurement used — an IPv4-only stall is the CGNAT signature.
- Non-invasive: no router configuration changes required to run tests.
- Live, always-readable status (see §8) — the owner repeatedly needs to check
  state without stopping a run.

---

## 8. Existing tooling built during the investigation (Windows, PowerShell 5.1)

Location: `C:\test123\netdiag\`. Reuse the design patterns; the code is
PowerShell-specific and not intended to ship as-is.

| File | Purpose | Notes |
|---|---|---|
| `watch-connection.ps1` | 48-host HTTP probe rotation, 6 URLs / 12 s, layer probes (gateway TCP+ICMP, CGNAT hop, IPv4, IPv6), DNS probe, WAN-reconnect detection via public IPv6 prefix | Writes `verdict.md`, `state.json` (strict JSON), `probes.csv`, `failed-<run>.csv`, `events.log`. Classifies `HEALTHY / DEGRADED / PARTIAL / OUTAGE / STALE` |
| `watch-media.ps1` | **1 Hz UDP STUN probe on one persistent socket**, stall detection (≥2 consecutive failures), jitter/loss, stall history | Writes `media-verdict.md`, `media-state.json`, `media.csv`, `media-events.log`. Validated against a dead port |
| `catch-outage.ps1` | Layer-discriminating outage catcher (gateway / CGNAT / IPv4 / IPv6 / DNS / HTTPS per family) | Predecessor of the above |
| `catch.ps1`, `summarize.ps1`, `mon.ps1` | Earlier latency loggers and CSV aggregator | Superseded |
| `report.md`, `log-analysis.md`, `network-fixes.md`, `box-checklist.md`, `watch-README.md` | Analysis write-ups | Contain the numbers in §3 |

**Design patterns worth keeping**
- Atomic verdict writes (temp file + rename), never hold files open → a reader can
  check status at any moment without disturbing or killing the run.
- `STALE` status when writes fail, plus `updated_epoch` and per-layer `age` so a
  frozen verdict is never mistaken for a live one.
- Consecutive-failure **streaks** for fast outage detection (2 cycles), rather than
  a large sliding window (a 600-sample window delayed outage detection by ~10 min
  and made a total IPv4 failure invisible).
- 4xx classified **inconclusive**, excluded from both numerator and denominator;
  a 204/0-byte canary detects captive portals and block pages.
- Named mutex for single-instance safety; preflight check for required binaries.

---

## 9. Open questions to answer before/while building

1. **How long is the silence?** Seconds (mapping/ICE recovery) vs minutes (relay or
   one-way audio). Changes the diagnosis materially.
2. **Every call or occasional?** Any fixed offset from call start (e.g. 5 or 10 min)?
3. **In a group call, do the other participants still hear each other?** Separates
   the owner's uplink from the meeting itself.
4. **Is the call on Wi-Fi or wired?** Wi-Fi is the default here; a wired call is a
   clean A/B test.
5. **What does Teams *Call health* report** (packet loss, jitter, RTT, direction)
   during an affected call? This is per-call ground truth that no external probe has.
6. **Which microphone is selected** in Teams and as the Windows default
   *communications* device — needed only as a control, not as the primary theory.
7. Does the stall correlate with the **nightly 01:29–01:58 reconnect window** or
   with **Wi-Fi roaming** between the three APs?

---

## 10. Next steps

1. Stand up the server listener (T1/T2/T3 are the highest value) and a Windows
   client agent that writes a live verdict file.
2. Reproduce a stall: run T1 + T5 during a Teams call and correlate timestamps.
3. If T1 shows uplink gaps while T5's TCP/ICMP stay clean → **CGNAT/UDP-specific**;
   escalate to the ISP as a DS-Lite/CGNAT media-path defect, and request a native
   public IPv4.
4. If all channels die together → **Wi-Fi/AP or WAN**; check the AP association and
   DFS state at that timestamp.
5. If nothing reproduces over a 24 h soak while the colleague still cannot hear →
   the audio never left the client correctly; then investigate the Teams media
   stack and the capture device, with the network formally excluded by evidence.
