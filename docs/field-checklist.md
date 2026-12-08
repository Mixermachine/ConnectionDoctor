# Field checklist

One page, filled in around a call. The instrument records packets; this records the things packets
cannot tell you. Both are needed before any conclusion is worth stating — and the questions below are
the ones that decide which hypothesis is even possible.

Print it, or keep it open in a text file. Timestamps are the point: a stall at 21:47:03 is comparable
with a bucket row, an impression is not.

---

## 1. Before the call

| field | value |
|---|---|
| date | |
| grant id (from the console) | |
| session id (from the client) | |
| client build (`/api/status` `build_sha`) | |
| vantage point: this machine → `doctor.9d3.de` | |
| connected via (Wi-Fi or wired) | ☐ Wi-Fi ☐ wired |
| Wi-Fi SSID / band (if wireless) | |
| acceptance checks run and passed? | ☐ yes ☐ no — if no, stop here |

## 2. During the call

| question | answer |
|---|---|
| call started at | |
| first stall at | |
| how long was the silence? | ☐ ~1 s ☐ seconds ☐ tens of seconds ☐ minutes |
| which direction? | ☐ I could not hear them ☐ they could not hear me ☐ both ☐ unsure |
| did the other participants still hear each other? | ☐ yes ☐ no ☐ unsure |
| did the call recover on its own, or did it need a rejoin? | |
| did anything else fail at the same moment? (browser, other apps, whole house) | |
| did the video keep flowing while audio stopped? | ☐ yes ☐ no ☐ unsure |
| Teams *Call health* during the stall — packet loss | |
| Teams *Call health* — jitter | |
| Teams *Call health* — RTT | |
| Teams *Call health* — direction indicated | |
| was it near the 01:29–01:58 reconnect window? | ☐ yes ☐ no |

`teams_call_health` (paste the raw reading, do not summarise it):

```
<paste here>
```

## 3. Context that changes the diagnosis

| field | value |
|---|---|
| every call, or occasional? | |
| any fixed offset from call start? (e.g. always ~10 min in) | |
| did you move during the call? (roaming between the three APs) | |
| microphone selected in Teams | |
| Windows default *communications* device | |
| anything else unusual | |

## 4. After the call

| step | done |
|---|---|
| session stopped | ☐ |
| `stall-timeline.md` generated and attached | ☐ |
| summary block read: `seconds NOT measured` | |
| `What this run does not cover` read | |
| verdicts recorded with the words the tool used, not paraphrased | ☐ |

## Rules for filling this in

1. **Do not paraphrase the tool's verdicts.** If it said `client-send-stall`, write that, not "it
   thought the network was fine". The words carry what was and was not observed.
2. **"Unsure" is a valid answer** and a useful one. A guess recorded as fact will be quoted later.
3. **Never write "loss"** for something that was not observed. Write "did not arrive" and let the
   timeline say how many.
4. **If the tool saw nothing**, say so and keep the checklist. "Instrument live, saw nothing" during a
   stall you experienced is a real finding: it points at the vantage point.
