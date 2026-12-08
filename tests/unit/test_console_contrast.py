"""The console's own gates: contrast over glass, and the a11y checks, extended to this page.

Both are *shared* tools rather than checks written beside the page, because a rule that lives only in
the page's own test can be deleted with the page. These read the shipped stylesheet and markup.

The important half of this file is not "the palette passes". It is the tests that make a passing check
prove something: a brightened backdrop must fail, and a missing glass declaration must fail rather than
skip itself. A guard nobody exercises is a guard that quietly stops working.
"""

from __future__ import annotations

import pathlib
import shutil

import pytest

from tools.a11y_static import _checks as a11y_checks
from tools.contrast import (
    CONSOLE_CSS,
    _composite,
    _rgba_var,
    console_backdrop_budget,
    console_check,
    contrast_ratio,
    parse_palette,
    wash_brightest,
)


def test_every_console_text_role_passes_on_every_surface_it_is_drawn_on() -> None:
    rows = console_check()
    failed = [row for row in rows if not row["pass"]]
    assert not failed, f"below 4.5:1: {[(r['pair'], r['ratio']) for r in failed]}"
    assert len(rows) >= 30, "the pair list shrank; a removed pair is a check that stopped running"


def test_text_on_glass_is_checked_against_what_it_is_composited_onto() -> None:
    """Glass is `rgba`, so the flat-palette pass says nothing about it. These pairs must exist and be
    measured against the resolved composite, not skipped."""
    pairs = {row["pair"] for row in console_check()}
    for name in ("page", "card", "raised"):
        assert any(f"glass over {name}" in pair for pair in pairs), (
            f"no composited check for glass over {name}"
        )


def test_a_missing_glass_declaration_fails_instead_of_skipping(
    tmp_path: pathlib.Path,
) -> None:
    """The glass checks once sat behind `if 'glass' in palette:` and silently did nothing, because the
    palette parser only collects `#hex` and the glass is `rgba(...)`. This pins the fix: without the
    declaration the tool reports a failure, not a pass."""
    css = tmp_path / "console.css"
    css.write_text(
        CONSOLE_CSS.read_text(encoding="utf-8").replace("--glass: rgba", "--glass: #101014 /* rgba"),
        encoding="utf-8",
    )
    rows = console_check(css)
    assert any(
        row["pair"] == "glass is declared" and not row["pass"] for row in rows
    ), "a stylesheet with no rgba glass reported success"


def test_brightening_the_backdrop_behind_the_glass_fails_the_check(
    tmp_path: pathlib.Path,
) -> None:
    """This is the number the design rests on: the backdrop may not get bright enough to swallow muted
    text. Proven by showing the composite actually fails at a bright backdrop, rather than by trusting
    the current wash."""
    palette = parse_palette(CONSOLE_CSS)
    glass = _rgba_var(CONSOLE_CSS.read_text(encoding="utf-8"), "glass")
    assert glass is not None
    assert contrast_ratio(palette["text-3"], _composite(glass, palette["page"])) >= 4.5
    # A near-white backdrop is what a page with no brightness budget would look like under the glass.
    ratio = contrast_ratio(palette["text-3"], _composite(glass, "#c8c8c8"))
    assert ratio < 4.5, (
        "muted text stayed legible over a near-white backdrop, so the composite maths is wrong and "
        "the budget above is meaningless"
    )


def test_the_a11y_checks_pass_for_the_console() -> None:
    rows = a11y_checks("console")
    failed = [row for row in rows if not row["pass"]]
    assert not failed, f"a11y failures: {[r['check'] for r in failed]}"
    names = {row["check"] for row in rows}
    for expected in (
        "a single live region, polite and atomic",
        "an unimplemented mode is disabled, not merely unchecked",
        "navigation is real links, not click-handled elements",
        "glass never sits behind a measurement",
    ):
        assert expected in names, f"the console-specific check {expected!r} disappeared"


def test_the_authored_wash_stays_under_the_budget_that_was_derived() -> None:
    """The whole glass argument rests on one claim: the backdrop is authored and bounded, so text on it
    can be certified. Both halves are computed from the shipped stylesheet, and the relationship between
    them is asserted -- so brightening the wash fails here rather than in someone's eyes.

    The earlier hand-written budget of 170 was wrong: it came from maths that mis-scaled the backdrop,
    and the honest figure is ~69. The wash sits at ~38.
    """
    wash = wash_brightest()
    budget = console_backdrop_budget()
    assert budget > 0, "the budget could not be derived, so this test would prove nothing"
    assert wash < budget, (
        f"the authored wash reaches {wash:.1f} but muted text on glass fails at {budget:.0f}; "
        "dim the wash or raise the glass alpha"
    )
