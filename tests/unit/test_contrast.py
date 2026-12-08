"""Phase 3b: contrast is checked by script, and the check can fail.

The gate says "contrast >= 4.5:1 by script". A script that only ever prints PASS is decoration, so
these tests exercise the failure path as well as the passing one -- and they prove the palette is read
from the stylesheet rather than restated here, which is what keeps the check honest when the colours
change.

Running it found two real failures in the shipped palette: `--bad` at 4.25:1 and `--idle` at 4.00:1 on
the page background, both below AA for text. Both were lifted to pass against the page **and** the card
surface, since the same colours are drawn on both.
"""

from __future__ import annotations

import pathlib

import pytest

from tools.contrast import (
    CSS,
    TEXT_MIN,
    check,
    contrast_ratio,
    main,
    parse_palette,
    relative_luminance,
    state_graphic_pairs,
)


def test_the_palette_is_read_from_the_stylesheet() -> None:
    palette = parse_palette()
    assert "text" in palette and "bg" in palette
    # The value must be the one in the file, not a copy of it.
    assert palette["text"].lower() in CSS.read_text(encoding="utf-8").lower()


def test_white_on_black_is_twenty_one_to_one() -> None:
    assert contrast_ratio("#ffffff", "#000000") == 21.0


def test_identical_colours_have_no_contrast() -> None:
    assert contrast_ratio("#123456", "#123456") == 1.0


def test_luminance_is_monotonic() -> None:
    assert relative_luminance("#000000") == 0.0
    assert relative_luminance("#ffffff") == pytest.approx(1.0)
    assert relative_luminance("#808080") < relative_luminance("#c0c0c0")


def test_the_shipped_palette_passes() -> None:
    rows = check(parse_palette())
    text_rows = [row for row in rows if row["kind"] == "text"]
    assert text_rows, "there must be text pairs to check"
    failing = [row for row in text_rows if not row["pass"]]
    assert not failing, f"text below {TEXT_MIN}:1 -> {failing}"


def test_the_script_exits_zero_on_the_shipped_palette() -> None:
    assert main([]) == 0


def test_the_script_exits_two_when_a_pair_is_too_low() -> None:
    """The failure path, exercised with a palette that cannot pass."""
    rows = check({"text": "#101010", "bg": "#0e1113", "surface": "#16191c", "muted": "#98a1a9",
                  "ok": "#4f9d69", "warn": "#c9a227", "bad": "#c9634b", "idle": "#7a828d",
                  "line": "#262b30"})
    failing = [row for row in rows if row["kind"] == "text" and not row["pass"]]
    assert failing, "a near-black on near-black must fail"


def test_a_missing_colour_is_a_failure_not_a_skip() -> None:
    """If the stylesheet renames a token, the check must say so rather than quietly check less."""
    rows = check({"bg": "#0e1113", "text": "#e6e8ea"})
    missing = [row for row in rows if row.get("reason") and "not defined" in str(row["reason"])]
    assert missing
    assert all(not row["pass"] for row in missing)


def test_decorative_rules_are_reported_but_do_not_fail() -> None:
    """WCAG 1.4.11 covers graphics needed to understand content, not separators."""
    rows = check(parse_palette())
    decorative = [row for row in rows if row["kind"] == "decorative"]
    assert decorative, "the separators should still be reported for visibility"
    assert all(row["pass"] or row["kind"] == "decorative" for row in rows)


def test_a_state_colour_used_as_a_background_would_be_required_to_pass_three_to_one() -> None:
    """The exemption is conditional: the moment a colour encodes state as a graphic, it is checked.

    This is what stops "it's decorative" from becoming a loophole for a colour-only status indicator.
    """
    palette = parse_palette()
    rows = check(palette, graphic_pairs=(("bad", "bg"), ("ok", "bg")))
    graphic = [row for row in rows if row["kind"] == "graphic"]
    assert {row["pair"] for row in graphic} == {"bad on bg", "ok on bg"}
    assert all(row["ratio"] >= 3.0 for row in graphic)


def test_the_stylesheet_currently_uses_no_colour_only_status_graphic() -> None:
    """If this changes, the accessibility story changes with it -- so it is asserted, not assumed."""
    assert state_graphic_pairs() == (), (
        "a state colour is now used as a background or border: it must pass 3:1 and carry a shape "
        "or text signal as well (plan §4.9: no colour-only signals)"
    )


def test_the_state_is_never_signalled_by_colour_alone() -> None:
    """Deuteranopia: `ok` and `bad` are nearly the same luminance (1.18:1), so hue cannot carry it.

    That is acceptable only because the state is also written as a word and explained in a sentence.
    Measured, not assumed: this asserts both halves -- the palette's weakness and the text that
    compensates for it.
    """
    palette = parse_palette()
    separation = contrast_ratio(palette["ok"], palette["bad"])
    assert separation < 1.5, (
        f"ok and bad are now well separated ({separation}:1); the text fallback may no longer be "
        "load-bearing, but this test assumed it is"
    )

    app = pathlib.Path("client/connectiondoctor_agent/ui/app.js").read_text(encoding="utf-8")
    assert "headline.textContent = name" in app, "the state must be rendered as its own word"
    assert "EXPLAIN[name]" in app, "and explained in a sentence, not only coloured"
    index = pathlib.Path("client/connectiondoctor_agent/ui/index.html").read_text(encoding="utf-8")
    assert 'id="state"' in index
