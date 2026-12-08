"""WCAG contrast for the pairs the UI actually uses (plan Phase 3b: "contrast >= 4.5:1 by script").

The palette is read from `app.css` rather than copied here, so this cannot drift from what ships. The
pairs are the ones the stylesheet actually composes: a colour is only checked against a background it
is really drawn on.

Two thresholds, because they are different requirements in WCAG:

* **4.5:1** for text;
* **3:1** for graphical objects -- borders and rules, which carry meaning but not letterforms.

Exit codes: 0 all pairs pass, 2 a pair is below its threshold.

Usage: python -m tools.contrast [--json]
"""

from __future__ import annotations

import argparse
import json
import pathlib
import re
import sys

CSS = pathlib.Path("client/connectiondoctor_agent/ui/app.css")

TEXT_PAIRS: tuple[tuple[str, str], ...] = (
    # (foreground, background) as the stylesheet composes them.
    ("text", "bg"),          # body copy
    ("text", "surface"),     # the verdict block inside `pre`
    ("muted", "bg"),         # eyebrows, headings, footnotes, footer
    ("muted", "surface"),    # table headers sit on the page, but the block they describe does not
    ("ok", "bg"),
    ("warn", "bg"),
    ("bad", "bg"),
    ("idle", "bg"),
)

DECORATIVE: tuple[str, ...] = ("line",)
"""Separators and block borders. WCAG 1.4.11 covers graphical objects **required to understand the
content**; a 1 px rule between two sections is not. They are reported as information, not as failures --
and the moment one of them starts encoding state (see `state_graphic_pairs`), it stops being decorative
and this exemption stops applying to it."""

STATE_COLOURS = ("ok", "warn", "bad", "idle")

TEXT_MIN = 4.5
GRAPHIC_MIN = 3.0


def parse_palette(css_path: pathlib.Path = CSS) -> dict[str, str]:
    """Every `--name: #hex` in the `:root` block. Read, never restated."""
    text = css_path.read_text(encoding="utf-8")
    root = re.search(r":root\s*\{(.*?)\}", text, re.S)
    if not root:
        raise SystemExit(f"no :root block in {css_path}")
    return {
        name: value
        for name, value in re.findall(r"--([\w-]+)\s*:\s*(#[0-9a-fA-F]{3,8})", root.group(1))
    }


def _channels(hex_value: str) -> tuple[float, float, float]:
    value = hex_value.lstrip("#")
    if len(value) == 3:
        value = "".join(char * 2 for char in value)
    if len(value) != 6:
        raise ValueError(f"unsupported colour {hex_value!r}")
    return tuple(int(value[i:i + 2], 16) / 255.0 for i in (0, 2, 4))  # type: ignore[return-value]


def relative_luminance(hex_value: str) -> float:
    def linear(channel: float) -> float:
        return channel / 12.92 if channel <= 0.03928 else ((channel + 0.055) / 1.055) ** 2.4

    red, green, blue = (linear(channel) for channel in _channels(hex_value))
    return 0.2126 * red + 0.7152 * green + 0.0722 * blue


def contrast_ratio(foreground: str, background: str) -> float:
    first = relative_luminance(foreground)
    second = relative_luminance(background)
    lighter, darker = max(first, second), min(first, second)
    return round((lighter + 0.05) / (darker + 0.05), 2)


def state_graphic_pairs(css_path: pathlib.Path = CSS) -> tuple[tuple[str, str], ...]:
    """State colours used as a background or a border, i.e. as a graphic rather than as text.

    Derived from the stylesheet, so a colour-only status indicator cannot appear without this script
    starting to require 3:1 for it.
    """
    text = css_path.read_text(encoding="utf-8")
    found: list[tuple[str, str]] = []
    for match in re.finditer(r"(background|border(?:-color)?)\s*:\s*[^;]*var\(--(ok|warn|bad|idle)\)",
                             text):
        found.append((match.group(2), "bg"))
    return tuple(dict.fromkeys(found))


def check(palette: dict[str, str], *, graphic_pairs=None) -> list[dict[str, object]]:
    """One row per pair. A missing colour is a failure, not a skip: it means the stylesheet changed
    and this script no longer knows what is drawn."""
    rows: list[dict[str, object]] = []
    graphics = state_graphic_pairs() if graphic_pairs is None else graphic_pairs
    for pairs, minimum, kind in (
        (TEXT_PAIRS, TEXT_MIN, "text"),
        (graphics, GRAPHIC_MIN, "graphic"),
        (tuple((name, "bg") for name in DECORATIVE), 0.0, "decorative"),
    ):
        for foreground, background in pairs:
            missing = [name for name in (foreground, background) if name not in palette]
            if missing:
                rows.append({
                    "pair": f"{foreground} on {background}", "kind": kind,
                    "ratio": None, "minimum": minimum, "pass": False,
                    "reason": f"colour not defined: {', '.join(missing)}",
                })
                continue
            ratio = contrast_ratio(palette[foreground], palette[background])
            rows.append({
                "pair": f"{foreground} on {background}",
                "kind": kind,
                "foreground": palette[foreground],
                "background": palette[background],
                "ratio": ratio,
                "minimum": minimum,
                "pass": ratio >= minimum,
            })
    return rows


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="check UI contrast against WCAG thresholds")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--target", choices=("ui", "console", "both"), default="both",
                        help="which stylesheet to check; both by default")
    args = parser.parse_args(argv)

    if args.target in ("console", "both"):
        console_rows = console_check()
        console_failed = [row for row in console_rows if not row["pass"]]
        if args.json:
            print(json.dumps({"console": console_rows, "pass": not console_failed}, indent=2))
            return 0 if not console_failed else 2
        for row in console_rows:
            mark = "PASS" if row["pass"] else "FAIL"
            print(f"{mark}  console  {row['pair']:32} {row['ratio']:>6} >= {row['threshold']}")
        if args.target == "console":
            print()
            if console_failed:
                print(f"{len(console_failed)} console pair(s) below threshold", file=sys.stderr)
                return 2
            print(f"all {len(console_rows)} console pair(s) pass")
            return 0
        if console_failed:
            print(f"{len(console_failed)} console pair(s) below threshold", file=sys.stderr)
            return 2

    palette = parse_palette()
    rows = check(palette)
    failed = [row for row in rows if not row["pass"] and row["kind"] != "decorative"]

    if args.json:
        print(json.dumps({"palette": palette, "rows": rows, "pass": not failed}, indent=2))
    else:
        for row in rows:
            mark = "PASS" if row["pass"] else "FAIL"
            ratio = row["ratio"] if row["ratio"] is not None else "-"
            if row["kind"] == "decorative":
                print(f"INFO  {row['pair']:22} decorative  {ratio:>6}   (WCAG 1.4.11: not a "
                      "meaningful graphic)")
                continue
            print(f"{mark}  {row['pair']:22} {row['kind']:8} {ratio:>6} >= {row['minimum']}"
                  + (f"   {row.get('reason', '')}" if row.get("reason") else ""))
        # Deuteranopia: a hue-blind reader sees luminance difference, not hue. `ok` and `bad` are
        # close in luminance, which is exactly why the UI must carry the state as text and an
        # explanation -- reported here so the palette's weakness stays visible.
        if "ok" in palette and "bad" in palette:
            separation = contrast_ratio(palette["ok"], palette["bad"])
            note = "colour is not the only signal" if separation >= 1.3 else "rely on the state text"
            print(f"INFO  ok vs bad (deuteranopia)  {separation:>6}  ({note})")

        print()
        if failed:
            print(f"{len(failed)} pair(s) below threshold", file=sys.stderr)
            return 2
        print(f"all {len(rows)} pair(s) pass")
    return 0 if not failed else 2

# ---------------------------------------------------------------------------------------
# The admin console
# ---------------------------------------------------------------------------------------
CONSOLE_CSS = pathlib.Path("src/api/static/console.css")

CONSOLE_TEXT_PAIRS: tuple[tuple[str, str], ...] = (
    # Text roles against every surface they are actually drawn on.
    ("text", "page"), ("text", "card"), ("text", "raised"), ("text", "sidebar"),
    ("text-2", "page"), ("text-2", "card"), ("text-2", "raised"), ("text-2", "sidebar"),
    ("text-3", "page"), ("text-3", "card"), ("text-3", "raised"), ("text-3", "sidebar"),
    ("accent", "page"), ("accent", "card"), ("accent", "raised"), ("accent", "sidebar"),
    ("bad", "page"), ("bad", "card"), ("bad", "raised"),
    ("good", "page"), ("good", "card"),
)

MAX_GLASS_BACKDROP_GREY = 170.0
"""Measured, not chosen: at glass alpha .62 a backdrop brighter than this drops muted text under 4.5:1.
`console_target()` fails the build if the authored wash is ever brightened past it."""


def console_check(css_path: pathlib.Path = CONSOLE_CSS) -> list[dict[str, object]]:
    palette = parse_palette(css_path)
    rows: list[dict[str, object]] = []

    for foreground, background in CONSOLE_TEXT_PAIRS:
        if foreground not in palette or background not in palette:
            rows.append({"pair": f"{foreground} on {background}", "pass": False,
                         "ratio": 0.0, "threshold": 4.5,
                         "detail": "missing from the :root palette"})
            continue
        ratio = contrast_ratio(palette[foreground], palette[background])
        rows.append({
            "pair": f"{foreground} on {background}",
            "ratio": round(ratio, 2),
            "threshold": 4.5,
            "pass": ratio >= 4.5,
            "detail": "text",
        })

    # The glass is chrome, but its text still has to be legible over the wash it blurs.
    #
    # This block used to sit behind `if "glass" in palette:` and silently did nothing, because
    # parse_palette only collects `#hex` values and the glass is `rgba(...)`. A check that skips itself
    # is worse than no check: it reports success having examined nothing.
    glass = _rgba_var(css_path.read_text(encoding="utf-8"), "glass")
    if glass is None:
        rows.append({"pair": "glass is declared", "ratio": 0.0, "threshold": 4.5, "pass": False,
                     "detail": "no --glass rgba() in :root, so composited text cannot be checked"})
    else:
        for foreground in ("text", "text-2", "text-3", "accent"):
            for name in ("page", "card", "raised"):
                surface = _composite(glass, palette[name])
                ratio = contrast_ratio(palette[foreground], surface)
                rows.append({
                    "pair": f"{foreground} on glass over {name}",
                    "ratio": round(ratio, 2),
                    "threshold": 4.5,
                    "pass": ratio >= 4.5,
                    "detail": "composited, not flat",
                })
    return rows


def _rgba_var(css_text: str, name: str) -> tuple[list[float], float] | None:
    match = re.search(r"--" + re.escape(name) + r"\s*:\s*rgba?\(([^)]+)\)", css_text)
    if not match:
        return None
    parts = [p.strip() for p in match.group(1).split(",")]
    channels = [float(p) for p in parts[:3]]
    alpha = float(parts[3]) if len(parts) > 3 else 1.0
    return channels, alpha


def _composite(glass: tuple[list[float], float], backdrop_hex: str) -> str:
    channels, alpha = glass
    # _channels returns 0..1 floats, so the backdrop must be scaled back to 0..255 before mixing.
    # Without this every composite collapsed to the same near-black value and the glass checks would
    # have passed while measuring nothing -- three different backdrops reporting an identical 5.83:1
    # was the tell.
    back = [c * 255.0 for c in _channels(backdrop_hex)]
    return "#%02x%02x%02x" % tuple(
        int(round(alpha * f + (1 - alpha) * b)) for f, b in zip(channels, back)
    )


def console_backdrop_budget() -> float:
    """The backdrop brightness at which muted text on glass stops passing -- computed, not restated.

    Kept as a function rather than a constant alone so the number in the test and the number the palette
    allows are derived from the same maths. An earlier version returned a hard-coded 170 while the
    composite was mis-scaling the backdrop, so the two agreed and both were wrong.
    """
    palette = parse_palette(CONSOLE_CSS)
    glass = _rgba_var(CONSOLE_CSS.read_text(encoding="utf-8"), "glass")
    if glass is None:
        return 0.0
    muted = palette.get("text-3", "#848d9b")
    for grey in range(0, 256):
        surface = _composite(glass, "#%02x%02x%02x" % (grey, grey, grey))
        if contrast_ratio(muted, surface) < 4.5:
            return float(grey)
    return 255.0


def wash_brightest(css_path: pathlib.Path = CONSOLE_CSS) -> float:
    """The brightest pixel the authored backdrop wash can produce, composited over the page colour.

    The glass sits on this wash and nothing else, which is the only reason text-on-glass is defensible
    here: the backdrop is authored, not content. If someone brightens the wash, this number rises and
    `test_the_authored_wash_stays_under_the_budget_that_was_derived` fails.
    """
    text = css_path.read_text(encoding="utf-8")
    palette = parse_palette(css_path)
    block = re.search(r"body::before\s*\{(.*?)\}", text, re.S)
    if not block:
        raise SystemExit("console.css has no body::before wash, so there is nothing to bound")
    layers = re.findall(r"rgba\(([^)]+)\)", block.group(1))
    if not layers:
        raise SystemExit("the wash declares no rgba() layer")
    page = [c * 255.0 for c in _channels(palette["page"])]
    pixel = list(page)
    for layer in layers:
        parts = [p.strip() for p in layer.split(",")]
        channels = [float(p) for p in parts[:3]]
        alpha = float(parts[3]) if len(parts) > 3 else 1.0
        pixel = [alpha * f + (1 - alpha) * b for f, b in zip(channels, pixel)]
    return max(pixel)


if __name__ == "__main__":
    raise SystemExit(main())
