"""Phase 3b: the keyboard and screen-reader structure, checked rather than asserted in prose.

These are static checks on purpose. They prove what can be proven without a browser -- that the page
has a language, one polite atomic live region that fires on transitions, a visible focus ring, a skip
link, and no keyboard-invisible handlers. The appearance of a focus ring and the experience with a
screen reader need a person, and the tool says so in its own output rather than implying otherwise.
"""

from __future__ import annotations

import pytest

from tools.a11y_static import _checks, main


def test_every_structural_check_passes() -> None:
    failing = [row for row in _checks() if not row["pass"]]
    assert not failing, failing


def test_the_tool_exits_zero_on_the_shipped_page() -> None:
    assert main([]) == 0


def test_the_checks_are_not_vacuous() -> None:
    """A checker that finds nothing to check is worse than none: it certifies by accident."""
    rows = _checks()
    assert len(rows) >= 10
    assert all(isinstance(row["check"], str) and row["detail"] for row in rows)


@pytest.mark.parametrize("needle", ["lang=", 'role="status"', ":focus-visible", "prefers-reduced-motion"])
def test_the_page_really_contains_what_is_being_checked(needle) -> None:
    from tools.a11y_static import CSS, HTML

    combined = HTML.read_text(encoding="utf-8") + CSS.read_text(encoding="utf-8")
    assert needle in combined


def test_the_live_region_announces_a_state_word_not_a_counter() -> None:
    from tools.a11y_static import JS

    js = JS.read_text(encoding="utf-8")
    assert 'live.textContent = "State: "' in js
    # And it must be gated on a change, not written every tick.
    assert "data-announced" in js
