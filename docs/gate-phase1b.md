# Gate record — Phase 1b: external reachability

Status: **not yet run.** This file is the template that gets filled in with measurements, not
intentions. Nothing about the transport is claimed until it appears here.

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
