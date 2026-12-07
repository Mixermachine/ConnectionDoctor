# Gate record — Phase 1b: external reachability

Status: **transport proven on both families; the LAN-side probe still has to run.**
IPv4 and IPv6 both serve `/health` 200 with a verified certificate. The fault that blocked v6 was the
provider's next hop and it self-healed — see "IPv6: was broken upstream, now verified working".
H1 (CGNAT vs native path) is testable again, but only from the house client.

## Deployment verification — 2026-12-07

| Check | Result |
|---|---|
| `https://doctor.9d3.de/health` over **v4** | **200**, certificate verified, 118 ms |
| `https://doctor.9d3.de/health` over **v6** | **200**, certificate verified, 47 ms (from the house client) |
| `admission_state` on the deployed pod | `closed` (fail-closed) |
| UDP sockets on the node | **v4 and v6 bound**, `rx_clock_source=kernel_rt`, `rxq_available=true`, rcvbuf 8 MiB |
| Writer health | `errors=0 dropped=0` |

The node-level instrumentation is the important line: kernel RX timestamps and `SO_RXQ_OVFL` are
live on the deployment, which is precisely what a GitHub runner could not prove.

## IPv6: was broken upstream, now verified working

**Resolved 2026-12-08.** The fault was the provider's next hop, not the guest. It came back on its own
(~23:41) while the route was still `via fe80::1` and nothing in the VM had been changed.

Verified from the owner's house client, over IPv6:

| Check | Result |
|---|---|
| `curl -6 https://doctor.9d3.de/health` | **200**, certificate verified, 47 ms |
| `curl -6 https://shopbot.9d3.de/health` | **200** (the other project on the node) |
| `curl -6 https://[2a02:c207:2330:8324::1]/health` | **404** — reaches Traefik, no Host match. Not a timeout |
| Node: `curl -6 https://ipv6.google.com` | 200 |
| 37 samples over ~6 min | 0 failures, neighbour state stable |
| Durability | no runtime-only changes left behind (netplan untouched, no temp routes or sysctls), so boot state == verified-good state |

### Two premises from the earlier investigation were wrong

Recorded because both looked like evidence and both pointed away from the real cause:

1. **`00:c0:1d:c0:ff:ee` was read as a placeholder "c0ffee" MAC and therefore as a blackholed
   gateway.** It is Contabo's real gateway: simultaneously `fe80::1` and `161.97.176.1`, which answers
   ARP as REACHABLE the whole time. The `00:dc:00:00:00:02` device is a *different* upstream box
   (`161.97.176.2` / `2a02:c207::2`, whose EUI-64 link-local is `fe80::2dc:ff:fe00:2`), so
   "alternative next hop" was never an alternative — two distinct routers share the segment. That
   hypothesis cost real time.
2. **`ping6 fe80::1` → 100 % loss was treated as a failure signature.** It returns 100 % loss *now that
   IPv6 is fully healthy*: that gateway does not answer ICMPv6 echo on its link-local address. The
   datum was noise.

### Consequence for the runbook

**Never use ICMPv6 echo to the link-local gateway as an IPv6 health check.** Use an off-link v6
destination (`curl -6 https://ipv6.google.com`), or an inbound request with a Host header. The
in-guest route experiment (`via fe80::2dc:ff:fe00:2`) was noise on top of a provider outage; the
original config was correct throughout.

### Still not claimed

- **Reboot was not tested.** The config is durable by construction (nothing runtime-only was added),
  but "survives a reboot" remains an inference, not a measurement. It stays on the checklist.
- **The upstream outage has no root cause.** It self-healed, so there is nothing to fix, but it can
  recur — and if it does, the symptom set below is what it looks like, so nobody re-litigates the
  guest.

### What an upstream outage of that hop looks like (for the next time)

Every layer inside the VM looks correct — address `scope global`, not tentative, not dadfailed;
`*:443` listening; ufw allowing both families on 80/443; valid route; ARP for the gateway's IPv4 side
REACHABLE — while: `curl -6` to an off-link destination times out, `tcpdump` captures **0** inbound v6
packets, and an external traceroute dies one hop before the host. **All v6 services on the node are
affected, not one application.** That last point is the fastest discriminator between "our chart" and
"the provider".

## The two conclusions this gate exists to settle

1. **The observed v4 source is the CGNAT exit, and the observed v6 source is the native prefix.**
   If both look identical, the v4-vs-v6 differential — the instrument's primary hypothesis test —
   is not available and that must be said plainly rather than discovered in Phase 4.
2. **A 120 s silence does not remap the tuple.** If it does, that is hypothesis H1 confirmed and it
   is a *finding*, not a probe failure. It is recorded here either way.

## Deviations

Recorded explicitly, never papered over. Anything that differs from the plan goes on this list with
the measurement that shows it.
