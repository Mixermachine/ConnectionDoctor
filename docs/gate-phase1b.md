# Gate record — Phase 1b: external reachability

Status: **IPv6 unavailable — recorded, not papered over.** IPv4 is live and verified; the v6 half of
the differential is blocked below the node, so H1 (CGNAT vs native path) cannot be tested yet.

## Deployment verification (IPv4) — 2026-12-07

| Check | Result |
|---|---|
| `https://doctor.9d3.de/health` over **v4** | **200**, certificate verified, 118 ms |
| `admission_state` on the deployed pod | `closed` (fail-closed) |
| UDP sockets on the node | **v4 and v6 bound**, `rx_clock_source=kernel_rt`, `rxq_available=true`, rcvbuf 8 MiB |
| Writer health | `errors=0 dropped=0` |

The node-level instrumentation is the important line: kernel RX timestamps and `SO_RXQ_OVFL` are
live on the deployment, which is precisely what a GitHub runner could not prove.

## IPv6: blocked below the node (open)

| Observation | Value |
|---|---|
| `curl -6 https://doctor.9d3.de/health` | connection timeout |
| `curl -6 https://shopbot.9d3.de/health` | connection timeout — **an existing project, so node/provider level** |
| `curl -6 https://ipv6.google.com` and `cloudflare.com` | 200 — the measuring client's v6 egress works |
| `curl -6 -k https://[2a02:c207:2330:8324::1]/` | timeout — rules out DNS |
| `tracert -6` | path reaches Contabo (`2a02:c207::2:2101`), dies one hop before the host |
| `tcpdump` on the node during the attempt | **0 packets captured** |
| `ufw status` | 80/443 allowed on **both** families — not a firewall drop |
| `ip -6 route` | `default via fe80::1 dev eth0` — route exists |
| `kubectl get helmchartconfig traefik` | `hostNetwork: true` — config is correct |
| `ss -tlnp \| grep :443` | `*:443` — Traefik is dual-stack |

Conclusion: every layer we control is correct. IPv6 does not arrive at the interface, so no chart,
Traefik, or firewall change can recover it. Next discriminator on the node is
`ip -6 addr show dev eth0` — a **`tentative` or `dadfailed`** address after a reboot would explain
both the silent inbound drops and the unresponsive provider gateway.

**Impact, stated plainly:** the v4-vs-v6 differential is the instrument's primary hypothesis test.
Until this is fixed, H1 cannot be tested at all, and any verdict that would have said "v4 broken,
v6 clean" is unavailable. The instrument is not wrong in that state — it is *narrower*, and it must
say so rather than report a single-family result as a complete one.

## Pre-flight (node, outside Helm)

| Item | Value | How |
|---|---|---|
| ufw state | `active`, `IPV6=yes`, default `deny (incoming)` | `ufw status verbose` |
| Port free | `ss -lunp \| grep -w 8443` → nothing bound | measured |
| Rule added | `Rule added` + **`Rule added (v6)`** | `ufw allow 8443/udp` |
| Both families in the chains | _fill in_ `iptables -S ufw-user-input \| grep 8443` and `ip6tables -S ufw6-user-input \| grep 8443` | ground truth, not the rendered view |
| `ip_unprivileged_port_start` | _fill in_ (needed by Traefik, **not** by us: our port is unprivileged) | `sysctl net.ipv4.ip_unprivileged_port_start` |
| Traefik listeners | _fill in_ `ss -tlnp \| grep ':443'` → `*:443` | |
| Traefik HTTP/3 | _fill in_ absent (if present, UDP/443 is taken — irrelevant at 8443, but record it) | `helmchartconfig traefik -o yaml` |
| Wildcard DNS | _fill in_ `dig +short A/AAAA doctor.9d3.de` | |
| Survives reboot | _fill in_ sysctl + `*:443` + AAAA re-checked after `reboot` | the one item that is currently assumption, not fact |

## Probe run (`tools/phase1b_probe.py`, from the owner's LAN)

Paste the `--json` output verbatim. The interesting fields are `observed_after_first_burst`,
`local_ports_before_pause`, `local_ports_after_pause` and `observed_after_pause`.

| Question | Answer | Evidence |
|---|---|---|
| HTTPS over v4 → 200 | | |
| HTTPS over v6 → 200 | | |
| Certificate valid for `doctor.9d3.de` | | |
| UDP arrives over v4 | | observed tuple |
| UDP arrives over v6 | | observed tuple |
| v4 observed address class | | CGNAT (`100.64/10`) vs public |
| v6 observed address class | | native prefix vs ULA |
| Local socket port unchanged across the pause | | `local_ports_*` |
| Server counted **zero** source changes across the pause | | `observed_after_pause[].pinned.source_change` |

## The two conclusions this gate exists to settle

1. **The observed v4 source is the CGNAT exit, and the observed v6 source is the native prefix.**
   If both look identical, the v4-vs-v6 differential — the instrument's primary hypothesis test —
   is not available and that must be said plainly rather than discovered in Phase 4.
2. **A 120 s silence does not remap the tuple.** If it does, that is hypothesis H1 confirmed and it
   is a *finding*, not a probe failure. It is recorded here either way.

## Deviations

Recorded explicitly, never papered over. Anything that differs from the plan goes on this list with
the measurement that shows it.
