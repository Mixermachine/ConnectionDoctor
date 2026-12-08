# Matrix runbook

Everything needed to take one cell, or a whole night, from a laptop on the owner's Wi-Fi.

Read `docs/matrix-findings-so-far.md` first if you want to know what the matrix can and cannot claim.
This page is only the procedure.

---

## 0. What the matrix needs from the server

| Requirement | Why | How to check |
|---|---|---|
| Admission armed | every cell is refused while closed | `curl -s https://doctor.9d3.de/api/status \| jq -r .admission_state` |
| A known build sha | a result must name its code (D14) | `.build_sha` must not be `unknown` |
| A device token | the runner holds no admin credential | `.env` → `CD_DEVICE_TOKEN` |

Arming is an admin action and is deliberately **not** part of this runbook's automation:

```bash
kubectl exec -n connectiondoctor deploy/connectiondoctor -- \
  python -m src.cli --token '<bootstrap plaintext>' \
  arm --ttl 3600 --modes audio,soak,video --max-sessions 4
```

`--max-sessions 4` is required for the parallel cells; `--ttl` must exceed the whole night
(31 cells ≈ 4.8 h of traffic plus overhead) if you intend to leave it unattended.

---

## 1. Dry run first, always

```bash
python -m tools.matrix.cli --server https://doctor.9d3.de --token "$CD_DEVICE_TOKEN" --dry-run
```

Exit codes: `0` all cells runnable, `2` something blocked (the reason is printed per cell). A blocked
dry run means **do not start** — a runner that proceeds anyway fills the results directory with 503s
that look like data.

---

## 2. Gate 3: one cell, before any night

```bash
python -m tools.matrix.cli --server https://doctor.9d3.de \
  --token "$CD_DEVICE_TOKEN" --cell iso-audio-dual --duration 600 --results results/matrix
```

Ten minutes. Before the other 30 cells run, this one must show:

- `valid=True`,
- `residual_deficit` 0 on **both** families (or a deficit with `ring_dropped`/`rxq_dropped`/stalls
  explaining it),
- `echoes` ≈ `sent` on both families — this is the first time the return path is measured at all,
- a plausible `rtt_ms_p50` for a home line to a VPS (typically 5–40 ms).

If any of those fail, **stop**. The remaining cells would repeat the same defect 30 times.

---

## 3. The night

```bash
python -m tools.matrix.cli --server https://doctor.9d3.de \
  --token "$CD_DEVICE_TOKEN" --all --results results/matrix
```

- Order is fixed: isolation → presets → parallelism → rate probe. Cheapest first, so a
  misconfiguration is found in two minutes rather than after an hour.
- `--all` skips cells that are already valid **on the current commit**; a cell from another commit is
  re-run rather than averaged with the new one (D14).
- Progress is one line per cell. Any `ABORT` line ends the run: pod restart, writer errors, or an
  unexplained ring drop. Those are three different findings and continuing past them poisons the
  rest.

Resume after a crash: run the same command. Results on disk are read first.

---

## 4. While it runs

Do not:

- **push to the repo.** A deploy restarts the pod, which clears the grant and invalidates every cell
  in flight.
- **let the laptop sleep.** The client records a `stall` when its own clock jumps, and the analyser
  excludes those seconds — but a suspended laptop measures nothing, and the night is wasted rather
  than wrong.
- **run other heavy traffic.** The `video` and `rate` cells measure the path's capacity; a large
  download in the same hour changes what they measure.

Worth doing: leave the machine on mains, and note whether anything else on the LAN was streaming.

---

## 5. Reading the result

```bash
python -m tools.matrix.cli --report --results results/matrix
```

The table gives per cell: valid, commit, residual deficit, stalls, reason. Per-cell detail is in
`results/matrix/<cell>.json` and the raw evidence in `results/matrix/ledgers/<cell>.jsonl`.

**The only column that may be called path silence is `residual deficit`, and only when** ring drops,
kernel drops and stalls are all zero. Everything else is ours.

Vocabulary, per the plan's non-goals: `observed`, `not observed`, `client-side`, `ours`. There are no
verdicts — Phase 2 grading does not exist yet, so a cell says what arrived, never what it means.

---

## 6. Known limitations, stated every time

- **Wi-Fi vantage point.** This laptop is on WLAN. Every number is "Wi-Fi plus path". A stall that
  the matrix cannot explain could be the local access point, and no cell can tell you otherwise.
- **Single vantage point.** One client, one network. A path problem visible from here and not from
  another network is still unproven as "the internet".
- **Two modes do not exist.** `ws` and `control` have no server implementation
  (`docs/matrix-findings-so-far.md` F1, F2). The `tls` and `https` cells are labelled substitutes.
- **Rate probe is 120 s.** It answers "does something throttle above nominal", not "what is the
  sustained capacity".

---

## 7. If a cell is invalid

| Reason | Meaning | Action |
|---|---|---|
| `pod_restart` | the server restarted mid-cell | re-run the cell; if it repeats, stop |
| `writer_errors` | our own storage failed | stop; this is a server bug |
| `ring_dropped` | our own buffer overflowed | stop; the numbers for that cell are wrong |
| `client-side stall` | this laptop was descheduled | re-run; the analyser already excluded those seconds |
| `evidence unreadable` | the analysis route failed | check `/api/status`; do not retry blindly |
| `session refused` | admission closed or budget exhausted | re-arm with a longer TTL |
