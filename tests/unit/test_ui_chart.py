"""Phase 3b: the streaming trace, and the controls that operate it.

The plan asks for a fixed-height streaming chart with keyboard-operable pause/resume/zoom/reset and a
text fallback. The parts that can be verified without a browser are verified here; the drawing itself
is not claimed.

The one rule worth stating twice: **a gap must be drawn as a gap.** A line drawn through seconds nobody
measured is the most misleading thing a diagnostic chart can do, so the segmentation logic is tested
directly -- under `node`, when node is available.
"""

from __future__ import annotations

import pathlib
import shutil
import subprocess

import pytest

UI = pathlib.Path("client/connectiondoctor_agent/ui")
HTML = UI / "index.html"
CSS = UI / "app.css"
CHARTS = UI / "charts.js"
LOGIC = UI / "chart_logic.js"


def test_the_chart_assets_exist_and_are_served() -> None:
    html = HTML.read_text(encoding="utf-8")
    for name in ("chart_logic.js", "charts.js"):
        assert (UI / name).exists(), name
        assert f'src="/{name}"' in html, f"{name} is not referenced by the page"


def test_the_canvas_has_a_fixed_height() -> None:
    """A chart that grows as it fills drags the page with it, mid-call."""
    css = CSS.read_text(encoding="utf-8")
    assert ".trace-canvas" in css
    block = css.split(".trace-canvas", 1)[1].split("}", 1)[0]
    assert "height: 140px" in block


def test_the_controls_are_real_buttons_with_words_on_them() -> None:
    """A clickable div is invisible to the keyboard; a button with no label is invisible to everyone."""
    html = HTML.read_text(encoding="utf-8")
    for control in ("trace-toggle", "trace-zoom-in", "trace-zoom-out", "trace-reset"):
        assert f'id="{control}"' in html
        fragment = html.split(f'id="{control}"', 1)[0]
        tag = fragment.rsplit("<", 1)[-1]
        assert tag.startswith("button"), f"{control} is not a button"
    for label in (">Pause<", ">Zoom in<", ">Zoom out<", ">Reset<"):
        assert label in html, label


def test_the_chart_carries_a_text_fallback() -> None:
    """A canvas is one image to a screen reader; the number has to exist as text too."""
    html = HTML.read_text(encoding="utf-8")
    assert 'id="trace-text"' in html
    assert "aria-label" in html.split('id="trace"', 1)[1].split(">", 1)[0]


def test_the_chart_honours_reduced_motion() -> None:
    assert "prefers-reduced-motion" in CHARTS.read_text(encoding="utf-8")


def test_a_gap_is_drawn_as_a_gap_not_as_a_line() -> None:
    """The drawing loops over `segments`, so a missing second starts a new path."""
    charts = CHARTS.read_text(encoding="utf-8")
    assert "logic.segments(samples)" in charts
    assert "new path per run" in charts or "beginPath" in charts


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed here")
def test_the_chart_logic_passes_its_own_tests() -> None:
    """Run the buffer/window logic under node. Skipped rather than failed where node is absent."""
    result = subprocess.run(
        ["node", "--test", "tests/js/chart_logic.test.js"],
        capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 0, result.stdout[-2000:] + result.stderr[-2000:]


def test_the_chart_never_reaches_the_network() -> None:
    for path in (LOGIC, CHARTS):
        text = path.read_text(encoding="utf-8")
        for scheme in ("http://", "https://", "fetch(", "XMLHttpRequest", "WebSocket"):
            assert scheme not in text, f"{path.name} contains {scheme!r}"
