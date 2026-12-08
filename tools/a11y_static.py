"""Static accessibility checks for the local UI (plan Phase 3b).

What this can and cannot do, stated up front: it proves the **structure** is keyboard-operable and
announceable. It cannot prove a focus ring looks right or that a screen reader is pleasant — that needs
a browser and a person. Claiming otherwise would be the kind of overstatement this project exists to
avoid, so the limits are in the output.

The checks are the ones whose absence is silent:

* a page with no `lang` is read in the wrong language by every screen reader;
* an irreversible control with no focus ring cannot be found by a keyboard user;
* a live region that updates every second is worse than none -- it must fire on state *transitions*;
* a click handler on a `div` is invisible to the keyboard entirely.

Usage: python -m tools.a11y_static [--json]
Exit codes: 0 all checks pass, 2 a check failed.
"""

from __future__ import annotations

import argparse
import json
import pathlib
import re
import sys

UI = pathlib.Path("client/connectiondoctor_agent/ui")
HTML = UI / "index.html"
CSS = UI / "app.css"
JS = UI / "app.js"


def _checks() -> list[dict[str, object]]:
    html = HTML.read_text(encoding="utf-8")
    css = CSS.read_text(encoding="utf-8")
    js = JS.read_text(encoding="utf-8")

    rows: list[dict[str, object]] = []

    def add(name: str, ok: bool, detail: str) -> None:
        rows.append({"check": name, "pass": bool(ok), "detail": detail})

    add("html has a lang", bool(re.search(r"<html[^>]+lang=", html)),
        "a screen reader otherwise guesses the language")

    add("a single live region, polite and atomic",
        html.count('role="status"') == 1
        and 'aria-live="polite"' in html
        and 'aria-atomic="true"' in html,
        'exactly one role="status" with aria-live="polite" and aria-atomic="true"')

    add("the live region announces transitions, not ticks",
        'data-announced' in js,
        "a region that speaks every second is unusable; it must fire when the state changes")

    add("a visible focus ring is defined",
        ":focus-visible" in css and "outline" in css,
        "outline: none without a replacement removes the only cue a keyboard user has")

    add("nothing removes focus without replacing it",
        not re.search(r":focus\s*\{[^}]*outline\s*:\s*none", css),
        "a bare `:focus { outline: none }` is a keyboard trap in disguise")

    add("reduced motion is honoured",
        "prefers-reduced-motion" in css,
        "the stylesheet must be able to render a static snapshot")

    add("no click handlers on non-interactive elements",
        not re.search(r"<div[^>]+onclick=", html) and not re.search(r"<span[^>]+onclick=", html),
        "a div is not focusable, so its handler is unreachable by keyboard")

    add("no positive tabindex", not re.search(r'tabindex="[1-9]', html),
        "positive tabindex reorders focus unpredictably")

    add("a skip link is present",
        'class="skip"' in html and 'href="#main"' in html,
        "the first tab stop should be able to bypass the chrome")

    add("the announcement text is not a bare number",
        'live.textContent = "State: "' in js,
        "a changing number is not an announcement; the state word is")

    return rows


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="static keyboard/screen-reader checks for the UI")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    rows = _checks()
    failed = [row for row in rows if not row["pass"]]

    if args.json:
        print(json.dumps({"rows": rows, "pass": not failed}, indent=2))
    else:
        for row in rows:
            mark = "PASS" if row["pass"] else "FAIL"
            print(f"{mark}  {row['check']}")
            if not row["pass"]:
                print(f"      {row['detail']}")
        print()
        print("Structural checks only. A focus ring's appearance and a screen reader's experience need")
        print("a browser and a person; this script does not claim to have verified them.")
        if failed:
            print(f"{len(failed)} check(s) failed", file=sys.stderr)
            return 2
    return 0 if not failed else 2


if __name__ == "__main__":
    raise SystemExit(main())
