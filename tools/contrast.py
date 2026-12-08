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
    args = parser.parse_args(argv)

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


if __name__ == "__main__":
    raise SystemExit(main())
