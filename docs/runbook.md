# Runbook: running a session around a call

This is the operational document. It assumes you have the client on the machine that stalls, a device
token, and a grant armed by whoever holds the admin token.

## Before the call

1. **Arm a grant** (admin only, on the server):

   ```bash
   kubectl exec -n connectiondoctor deploy/connectiondoctor -- \
     python -m src.cli --token '<bootstrap plaintext>' arm \
     --ttl 3600 --modes audio,soak,video --max-sessions 4
   ```

   A grant is process-lifetime state. **A deploy restarts the pod and clears it**, so do not deploy
   while a session is armed or in flight.

2. **Run the acceptance checks** against the server, with the device token:

   ```bash
   python -m tools.acceptance --server https://doctor.9d3.de --token "$CD_DEVICE_TOKEN" \
     --duration 20 --rate 20
   ```

   All three must pass before you trust anything that follows:

   | check | what it proves |
   |---|---|
   | `R1_echo` | replies come back on each family, so the downlink is observed at all |
   | `T3_pause` | a silence we caused is attributed to us, not to the path |
   | `T5_control` | UDP and TCP were measured in the same window |

   A failure here is not a network finding. It means the instrument is not fit to measure yet.

3. **Start the session before the call**, not during it. The interesting seconds are the first ones.

## During the call

Leave it running. Do not restart the client mid-call: a restart ends the session and the ledger, and
the next run starts a new one.

Record, in your own words and with a timestamp: when the call stalled, what you saw (Teams went silent
in one direction? both? the whole house?), and whether anything else was affected.

## After the call

1. Stop the session.
2. Generate the ticket document:

   ```bash
   curl -H "Authorization: Bearer $CD_ADMIN_TOKEN" \
     "https://doctor.9d3.de/api/admin/sessions/<id>/stall-timeline" -o stall-timeline.md
   ```

3. Read the **Summary** block first. In particular:

   * `seconds NOT measured` — if this is large, the run is weaker than it looks;
   * `What this run does not cover` — a mode that was granted and never ran;
   * `Silences` — each with duration and the attribution the analyser recorded.

## What each verdict proves, and what it does not

| verdict | proves | does **not** prove |
|---|---|---|
| `client-send-stall` | the client was not sending during that window | anything about the network |
| `path` (axis A) | the client sent and the server did not receive | *where* it was lost, or why |
| `hard-down` | **not produced by this version.** The verdict exists and is tested in isolation, but its two inputs are not measured: `ws` has no server-side implementation and the fresh probe is the client's. The fifth field is therefore always `n/a` or `not-observed` | — |
| `half-open` | **not produced by this version**, for the same reason: it needs a `ws` timeout, and no `ws` socket is opened | — |
| `not-observed` | nothing was measured in that window | that nothing happened |
| `unobserved` (any field) | the instrument did not look | that the value was zero |

A clean run certifies **this probe's path only**. It does not formally exclude a Teams-specific route,
a different NAT mapping, or a problem that only occurs when you are not measuring.

## Known limits

* **Python timing floor.** Measured on this box: 200 ns resolution, ~26 µs loopback p50. Sub-millisecond
  differences are not resolvable and the tool says so rather than reporting them.
* **One vantage point.** Everything is measured from one machine to one server. A problem on the path
  between your router and the ISP's first hop looks identical to a problem further out.
* **No router or NAT counters.** The tool cannot see your router's WAN interface, so it cannot say
  "the router dropped it".
* **CGNAT exit IP.** If your ISP uses CGNAT, the public address the server sees is shared. A
  `source_change` event is therefore interesting but not necessarily about you.
* **The fifth field is mostly `not-observed`.** `hard-down` and `half-open` are implemented and cannot
  fire yet, because `ws` is not implemented server-side. A report that never shows them is not a clean
  bill of health for signalling -- it is a report that did not measure it.
* **`load` and `mapping` never auto-approve.** They need an explicit admin approval, every time.
* **Windows Wi-Fi telemetry needs Location services.** Without it the radio cannot be reported, and
  the client says `unobserved` rather than guessing.
* **Delay is measured, not judged.** A line that delivers every packet with heavy jitter is reported
  as numbers (jitter p50/p95, max gap) and produces **no verdict**. Phase 2 classifies silences; there
  is no defensible jitter threshold, and inventing one would produce findings nobody can argue with an
  ISP. If the call sounds bad but the tool reports flowing, read the jitter columns — that is the
  evidence, and the verdict is correctly silent.
* **A deploy destroys a grant.** See the warning above.

## When the tool says nothing

`instrument live, saw nothing` is a real and useful result: it means the instrument ran, covered the
window, and observed no silence. It is not proof that the line is perfect — it is proof that nothing
happened on the measured path during the measured window.

If the stall happened and the tool saw nothing, that is itself a finding worth recording, and it points
at the vantage point rather than the line.
