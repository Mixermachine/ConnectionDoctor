# Matrix runs

The record of what the 31-cell matrix has actually been run against, what it produced, and — just as
important — what has **not** been run.

The distinction this file exists to preserve: a cell that ran on loopback proves the *machinery*, and a
cell that ran against the real line proves something about *the line*. They are never mixed, and a
loopback row is never quoted as network evidence.

## Runs so far

| # | date | target | cells | valid | notes |
|---|---|---|---|---|---|
| 1 | 2026-12-08 | loopback `127.0.0.1` | 31 | 28 | first full pass; found 4 harness bugs (below) |
| 2 | 2026-12-08 | loopback `127.0.0.1` | 31 | 28 | replay 21/21 agree, nothing attributed |
| 3 | 2026-12-08 | loopback `127.0.0.1` | 31 | 28 | regression after the echo/gap/jitter/state changes: replay 21/21 agree, nothing attributed, 352 buckets carrying jitter and 388 carrying `max_gap_ms` |
| 4 | 2026-12-08 | loopback `127.0.0.1` | 31 | 28 | after the per-family impairment rule (F21): nothing attributed, family differential never fired on a link where both families flow |
| 5 | 2026-12-08 | loopback `127.0.0.1` | 31 | 28 | after the downlink-silence and up-leg fixes (F22/F23): nothing attributed; 10 cells carry jitter |
| 6 | 2026-12-08 | loopback `127.0.0.1` | 31 | 28 | caught a false positive introduced the same hour: 1 packet short of 23 800 reported as `path` (F27). Fixed, re-run clean |
| 7 | 2026-12-08 | loopback `127.0.0.1` | 31 | 28 | after localising the machine-freeze veto (F28): nothing attributed |
| 8 | 2026-12-08 | loopback `127.0.0.1` | 31 | 28 | after treating a missing bucket as unobserved (F30). Caught a second false positive in the hour: `preset-meeting-dual` reported `path` from a 100.9 ms hole in replies, on a cell whose counts matched exactly (F31) |
| 9 | 2026-12-08 | loopback `127.0.0.1` | 31 | 28 | after giving the downlink silence a one-second floor (F31): nothing attributed. `667031c` |
| 10 | 2026-12-08 | loopback `127.0.0.1` | 31 | 28 | after giving `writer_dropped` a consumer and making `attributed` agree with the axis (F32): nothing attributed, no cell uncertain, no writer drops on this box. `fb1a843` |
| 11 | 2026-12-08 | loopback `127.0.0.1` | 31 | 28 | after `Writer.flush` stopped claiming rows before they were committed (F33): nothing attributed, nothing uncertain. `d3ba9f5` |
| 8 | 2026-12-08 | **real line** | **0** | — | **not run: needs an armed grant** |

Run 3 re-ran every cell after the per-family echo bucket, the gap recorder, the jitter columns and the
session-state persistence landed. Same result as run 2, which is what a regression check is for: 28
valid, the same three TLS cells failing for the same correct reason, every stored verdict reproducing
from its own evidence, and nothing attributed on a link that delivered everything.

In every loopback run the three `iso-tls-*` cells failed, correctly: there is no TLS listener on
loopback, so a handshake must fail. They failed for the right reason.

## Bugs found by running, not by reading

Each of these would have cost a night, or worse, produced a finding about the line that was really
about the tool.

| # | bug | how it would have read |
|---|---|---|
| 1 | the TLS probe wrapped an **unconnected** socket, so no handshake happened and it reported `ok: true` in 1.16 ms against a closed port | "TLS is fine" about a probe that could not fail |
| 2 | a preset applied one mode's rate to another (audio at 180 Hz, refused by the server) | three cells refused at creation |
| 3 | the stall watchdog used a fixed 250 ms, so every 1 Hz soak send looked late | 11 false `client-send-stall` exclusions in a 12 s run |
| 4 | the rate probe asked for 200 Hz **audio**, which the server refuses by design | three cells that could never start |

Plus, from the same loopback work: the shared echo bucket (`iso-video-dual` echoing 60 % of what it
received), the partial trailing second read as non-arrival (15 % "not arrived" on loopback), the
`not_arrived: 0` / `axis_a: path` contradiction, and the fixed hole threshold that made 1 Hz look like
a stop. All recorded in `docs/matrix-findings-so-far.md` with the failure each one prevented.

## What has not been run, and why

Every one of the 31 cells is unrunnable without a grant armed by the owner:

```bash
kubectl exec -n connectiondoctor deploy/connectiondoctor -- \
  python -m src.cli --token '<bootstrap plaintext>' arm \
  --ttl 3600 --modes audio,soak,video --max-sessions 4
```

Then, before any night run, the acceptance checks:

```bash
python -m tools.acceptance --server https://doctor.9d3.de --token "$CD_DEVICE_TOKEN" \
  --duration 20 --rate 20
```

A failure there means the instrument is not fit to measure yet, and no matrix cell should be started.

## The first real cell

`iso-audio-dual` for 600 s is the gate cell: one mode, both families, one stream per family.

```bash
python -m tools.matrix.cli --server https://doctor.9d3.de --token "$CD_DEVICE_TOKEN" \
  --cell iso-audio-dual --duration 600 --results ./matrix-results
```

It is a gate because a **clean** result on a dual-family audio run is the cheapest possible evidence
that the whole chain — session, streams, echo, buckets, ledger, analysis — works against a real path.
Expected: `valid=True`, residual deficit 0 on both families, echoes ≈ sent, a plausible RTT p50.

If that cell is not clean, the other 30 will not be either, and the fault is almost certainly ours.

## How to record a run here

Every result must record the deployed SHA, because the instrument is expected to change between runs
(D14) and a cell from another SHA is `stale`, not `valid`. The runner enforces this: a server that does
not report `build_sha` refuses to start a cell.

```bash
python -m tools.matrix.cli --report --results ./matrix-results > docs/matrix-runs-<date>.md
```

Then add a row to the table above with: date, target, cells run, valid count, and every cell that was
excluded with its reason. A cell that was excluded is still evidence — of what the run could not
measure.

## The rule for the write-up

No verdict beyond what the analyser produced. If it said `unattributed`, that is what gets written. If
the tool saw nothing, the write-up says *instrument live, saw nothing* — which is a finding about the
vantage point, not a clean bill of health for the line.

## A cancelled run is not a failed run

GitHub reported run 48017678016 as failed. It was **cancelled**, and the annotation says so:
`Canceling since a higher priority waiting request for tests-refs/heads/main exists`.

The mechanism, verified by reading the workflow rather than guessing: `deploy.yml`'s `gate` job calls
`./.github/workflows/tests.yml` as a reusable workflow, and *that* file declares

```yaml
concurrency:
  group: tests-${{ github.ref }}
  cancel-in-progress: true
```

So a newer push to `main` cancels the older run's gate, and its deploy with it. Two consequences worth
knowing:

* an intermediate SHA never deploys — only the newest push does, which is what you want;
* after a red run, the live deployment legitimately sits on an older SHA than `HEAD`, because the
  newest commit did not pass its gate. That is the gate working, not a stale deployment.

`deploy.yml` itself deliberately declares no concurrency group; its own comment explains why (a run
GitHub never starts would sit at the head of the group and silently block later runs). Serialising
deploys is left to the k3s side: `Recreate` plus an exclusive UDP bind means two deploys cannot both
take effect.

## Watching a deploy: use the commit, not the newest run

A watcher attached with `.workflow_runs[0].id` immediately after a push reported a failure that never
happened: it was watching run `48032797211`, which does not exist. The API returned the *previous*
run's id at the moment of the query, and `gh run watch` exits non-zero on a 404.

The reliable form selects the run whose `head_sha` is this commit, which was verified in this session:

```bash
# one line, deliberately: a backslash continuation written through a heredoc was silently eaten
gh run list -R <owner>/<repo> --limit 10 --json databaseId,headSha --jq ".[] | select(.headSha == \"$(git rev-parse HEAD)\") | .databaseId"
gh run watch <id> -R <owner>/<repo> --exit-status
```

`gh run list --commit <sha>` looked like the obvious answer and returned **nothing** when tried; it is
not written here as if it worked. `--jq --arg` is also not supported by this version of `gh`.

Same lesson as the cancellation note above: a red X in a watcher is a claim about *something*, and it is
worth confirming which thing before believing it. Here the code was fine, the deploy succeeded, and live
matched `HEAD` afterwards.
