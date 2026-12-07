# Handover: IPv6 on the VPS — RESOLVED

**Status: fixed, and it was never in the guest.** An upstream next hop was down and recovered on its
own at ~23:41 on 2026-12-07. Verified from the house client afterwards: `curl -6` → 200 for both
`doctor.9d3.de` and `shopbot.9d3.de`, and an IPv6 literal reaches Traefik (404 = no Host match, not a
timeout). No guest-side change was left behind.

Two premises in the text below turned out to be **wrong** and cost investigation time — kept here
because they are lessons, not because they are true:

1. The `00:c0:1d:c0:ff:ee` MAC is **not** a placeholder. It is Contabo's real gateway, simultaneously
   `fe80::1` and `161.97.176.1`, and its IPv4 side answers ARP as REACHABLE the whole time.
2. `ping6 fe80::1` → 100 % loss is **not** a failure signature; it returns 100 % loss even when IPv6 is
   fully healthy.

Detection rule recorded in plan §7a: never use ICMPv6 echo to the link-local gateway as an IPv6 health
check. Use an off-link v6 destination, or an inbound request with a Host header, and test **two**
projects on the node — if every v6 service is affected, it is the provider, not the chart.

Still unproven: a reboot. The config is durable by construction, but "survives a reboot" remains an
inference.

---

<details><summary>Original handover (superseded, kept for the evidence trail)</summary>

## Context

`ConnectionDoctor` is a network-diagnostic instrument that measures a home-fibre path from a client
in the house to a server we control. Its **primary hypothesis test** is a v4-vs-v6 differential: if
IPv4 (CGNAT/DS-Lite) stalls while native IPv6 flows, the path is the problem. So working IPv6 on the
server is not cosmetic — without it the instrument can only measure one family and must say so.

**IPv4 is live and verified. IPv6 is dead, below the guest.** Your job is to find out why and fix or
definitively attribute it.

## Environment

| | |
|---|---|
| Host | Contabo VPS `vmi3308324`, single node, k3s |
| IPv4 / IPv6 | `161.97.177.220` / `2a02:c207:2330:8324::1/64` on `eth0`, configured gateway `fe80::1` |
| Ingress | Traefik, `hostNetwork: true`, owns 80/443 (TCP). cert-manager, wildcard `*.9d3.de` |
| Our app | ns `connectiondoctor`, release `connectiondoctor`, `hostNetwork` pod: **8180/tcp** (API, node-internal; Traefik fronts it on 443) and **8443/udp** (measurement) |
| App health now | `https://doctor.9d3.de/health` → 200 over **v4**, valid cert |

## Already eliminated — do not redo

- **ufw**: 80/443 ALLOW IN on **both** families; 8443/udp ALLOW on both. Default deny incoming.
- **Traefik**: HelmChartConfig has `hostNetwork: true`; `ss -tlnp | grep :443` → `*:443` (dual-stack).
- **Address**: `scope global`, **not** `tentative`, **not** `dadfailed`; link-local present.
- **DNS**: AAAA → `2a02:c207:2330:8324::1`.
- **Inbound**: `tcpdump -i any -n "ip6 and (tcp port 443 or tcp port 80 or icmp6)"` during an external
  connection attempt → **0 packets**.
- **Egress from the node**: `curl -6 https://ipv6.google.com` → timeout (`000`).
- **Gateway `fe80::1`**: `ping6 -c3 fe80::1%eth0` → 100% loss; neighbour entry lladdr
  `00:c0:1d:c0:ff:ee` (a "c0ffee" placeholder), state PROBE/STALE.
- **Alternative next hop** `fe80::2dc:ff:fe00:2` (lladdr `00:dc:00:00:00:02`, STALE, resolves at L2):
  `ip -6 route replace default via fe80::2dc:ff:fe00:2 dev eth0` → still `000`, no egress.
- **From outside**: `tracert -6` reaches `2a02:c207::2:2101` (Contabo edge) and never the host.
  Google/Cloudflare answer over v6 from the same client, so the client's v6 works.
- **Regression, not a never-worked**: `shopbot.9d3.de` served over v6 earlier the same day; now it
  times out too. Every v6 service on the box is affected, not just ours.

## Worth trying next

1. **Is the c0ffee entry shadowing the real gateway?** `ip -6 neigh flush dev eth0`, then watch
   `ip -6 neigh show dev eth0` while pinging something off-link. A real NDP reply for `fe80::1` with a
   *different* MAC than `00:c0:1d:c0:ff:ee` would mean a static/stale entry was poisoning resolution.
2. **Router Advertisements**: `tcpdump -i eth0 -n icmp6 and ip6[40] == 134` — does anything RA on this
   link, and what gateway/prefix does it advertise? Cross-check
   `/proc/sys/net/ipv6/conf/eth0/{accept_ra,autoconf,disable_ipv6,forwarding}`.
3. **Config provenance**: compare the guest's v6 config (`/etc/network/interfaces`, netplan,
   cloud-init, any static neighbour entries) against Contabo's documented gateway for this VM.
4. **Route/rules tables**: `ip -6 route show table all`, `ip -6 rule`, `ip -6 addr show eth0`
   (valid/preferred lifetimes).
5. **Guest logs**: `dmesg | grep -i ipv6`, and whether the interface ever had a `REACHABLE` gateway.

## Guardrails

- SSH is over **IPv4**; v6 route experiments cannot lock you out. Original route to restore:
  `default via fe80::1 dev eth0 proto static metric 1024 onlink`.
- **Do not** `helm upgrade` or restart the `connectiondoctor` pod casually: the chart's
  `randAlphaNum` annotation restarts it on any values change, and it is meant to be measuring.
- **Do not** open new firewall ports without recording why. 443/udp was considered and rejected;
  **8080 belongs to Traefik**, which is why our API is 8180.
- The pod's `hostNetwork` binds 8180/tcp and 8443/udp **exclusively**; don't move them without
  updating `helm/values.yaml`, the Service and `CD_API_PORT`.
- Leave other namespaces alone.

## Done looks like

1. `curl -6 https://ipv6.google.com` on the node → 200.
2. `curl -6 https://doctor.9d3.de/health` from outside → 200, cert verified.
3. **It survives a reboot** — check both again after `sudo reboot`. A gateway fix that isn't persisted
   is the exact failure the plan already lists as an unverified prerequisite.
4. If it cannot be fixed from inside: hand Contabo the evidence above (address healthy, no egress,
   gateway unreachable with a placeholder MAC, 0 inbound packets, external traceroute dying at their
   edge, all services affected, regressed today).

## Records

- `docs/gate-phase1b.md` — the deviation, with every measurement above.
- `.pi/plans/2026-12-07-connectiondoctor-build.md` §0 (the withdrawn dual-stack fact) and §7a
  (host prerequisites).

</details>
