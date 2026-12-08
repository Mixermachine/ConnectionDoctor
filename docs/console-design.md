# Admin console: the design, and why it is shaped this way

The reasoning, so the next person changing this page does not have to reconstruct it from commit
messages. Two files: `src/api/pages.py` (the shell) and `src/api/static/console.{css,js}`.

## Structure

**Token access, not "login".** There is no server session. The token lives in `sessionStorage`, is sent as
an `Authorization` header, and every request is refused without it. So the gate is described as what it
does — keeps data off a page you have not unlocked — rather than implying authenticated routing. Any URL
can be requested directly; only the bearer check protects anything. The shell is shown only after the
server has accepted the token, because an empty console that looks like a broken console is worse than
being told the token is wrong.

**A shell, not a scroll.** Seven sections in one document was the original defect. Now: a labelled rail
with two groups in work order —

- **Operate**: Overview, Admission, Requests, Sessions
- **Maintain**: Clients, Retention, Audit

— a top bar carrying the admission state and a real fetch timestamp, and one content pane. Navigation is
`<a href="#section">`, so it is keyboard reachable, linkable, and survives reload; below 1024 px the rail
becomes a labelled drawer, never an icon-only strip.

**Per-section state.** Each section owns `loading / error / updatedAt / data`, and `refreshAll` uses
`allSettled`. One endpoint failing must never blank the others: a refusal is shown next to the section
that was refused, and good evidence is never replaced by an apparent zero.

## Glassmorphism, and the one rule that makes it defensible

Glass here is pure CSS (`backdrop-filter`), so it ships in the repo: no CDN, no web font, no asset.

**The rule: glass is chrome only; data surfaces are opaque.** Text on a blurred backdrop cannot be
certified by flat-colour contrast maths, because blur makes the backdrop's brightness local and
unknown. So the rail, top bar, drawer and access card are glass — their backdrop is the authored wash in
`body::before`, whose brightness is known — and every surface carrying a measurement, a table or the
report is opaque `--card`. No measurement is ever drawn on glass.

Two numbers run this, both computed from the shipped stylesheet by `tools/contrast.py`:

| | value | source |
| --- | --- | --- |
| backdrop brightness at which muted text on glass fails | **grey 69** | `console_backdrop_budget()`, searched, not remembered |
| brightest pixel the authored wash can produce | **grey 38** | `wash_brightest()` |

The margin between them is asserted (`test_the_authored_wash_stays_under_the_budget_that_was_derived`),
so brightening the wash fails the build rather than failing in someone's eyes.

### Three mistakes this cost, recorded because they are the useful part

1. **The glass checks silently skipped themselves.** They sat behind `if "glass" in palette:`, the palette
   parser collects only `#hex`, and glass is `rgba(...)`. A check that skips itself reports success having
   examined nothing.
2. **The composites were then wrong**, letting the backdrop contribute almost nothing: page, card and
   raised all reported an identical `5.83:1`. Three different inputs producing the same number was the
   tell. `_channels` returns 0–1 floats; the backdrop needed scaling to 0–255.
3. **The hand-written budget of 170 was arithmetic from that faulty composite.** Derived properly it is
   69. The constant is gone; the number is now computed.

## Colour and type

One ink ramp for every surface: sidebar `#07080d`, page `#0b0d14`, card `#11141c`, raised `#1a1e28`,
hairlines at 8 % of the primary text. Text roles `#eef0f5` / `#a3a9b8` / `#848d9b`; the tightest pairing
(muted on raised) is 4.5:1+. One accent, `#d8a657`, on the primary action, the selected nav item and the
focus ring — a few percent of the screen. Semantic colour only with meaning, always beside the word.

System sans for the interface; system mono for figures, identifiers, timestamps and the report, with
tabular numerals. No web fonts: `font-src 'self'` would allow self-hosting, but there is no need and no
licensing question to answer.

## What the console must never do

- Render an unreported value as `0`, a tick or a green badge. It says `unobserved`.
- Show a mode that did not run as anything other than **not measured** in words.
- Offer an unimplemented mode as clickable: `ws` and `control` are `disabled` and say *measures nothing*.
- Announce every refresh. One polite live region speaks transitions and refusals only.
- Hide the provenance. The deployed SHA and version are in Overview and in exported reports, so a reader
  can say which software produced the reading.

## Gates

`tools/contrast.py --target console` (33 pairs, including text composited onto glass) and
`tools/a11y_static.py --target console` (13 checks, including "navigation is real links" and "an
unimplemented mode is disabled"). Both run in CI. Neither proves what a browser proves: the a11y tool
says in its own output that a focus ring's appearance and a screen reader's experience need a person.
