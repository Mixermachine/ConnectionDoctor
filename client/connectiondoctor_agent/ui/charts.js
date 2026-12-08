/* The streaming trace: a fixed-height canvas and keyboard-operable controls.
 *
 * The chart is the only element allowed to carry colour weight (plan §4.9), and the one rule that
 * matters more than any of that: **a gap is drawn as a gap**. A line drawn through seconds nobody
 * measured is the single most misleading thing a diagnostic chart can do.
 *
 * Controls are real <button> elements with a text label, not clickable divs, so they are focusable,
 * operable with Enter and Space, and announceable. Zoom changes which real samples are shown; it never
 * resamples time.
 */
'use strict';

(function () {
  var logic = window.CDChartLogic;
  if (!logic) return;

  var state = {
    buffer: logic.createBuffer(logic.DEFAULT_CAPACITY),
    zoom: 1,
    paused: false,
    frozen: false,
  };

  function prefersReducedMotion() {
    return window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  }

  function css(name, fallback) {
    var value = getComputedStyle(document.documentElement).getPropertyValue(name);
    return (value && value.trim()) || fallback;
  }

  function draw() {
    var canvas = document.getElementById('trace');
    if (!canvas || !canvas.getContext) return;
    var ratio = window.devicePixelRatio || 1;
    var cssWidth = canvas.clientWidth || 600;
    var cssHeight = canvas.clientHeight || 140;
    if (canvas.width !== Math.round(cssWidth * ratio) || canvas.height !== Math.round(cssHeight * ratio)) {
      canvas.width = Math.round(cssWidth * ratio);
      canvas.height = Math.round(cssHeight * ratio);
    }
    var ctx = canvas.getContext('2d');
    ctx.setTransform(ratio, 0, 0, ratio, 0, 0);
    ctx.clearRect(0, 0, cssWidth, cssHeight);

    var window_ = logic.windowFor(state.buffer, state.zoom);
    var samples = window_.samples;
    var summary = logic.describe(state.buffer);
    var text = document.getElementById('trace-text');
    if (text) {
      text.textContent = summary.current === null
        ? 'No samples yet. The trace fills as the agent reports once a second.'
        : 'Echoes per second: ' + summary.current + ' now, trend ' + summary.trend
          + ', peak ' + summary.peak + ' over the last ' + state.buffer.samples.length + ' seconds'
          + (state.paused ? ' (paused)' : '');
    }
    if (!samples.length) return;

    var peak = Math.max(1, logic.peak(samples, 'echoes'));
    var top = 8;
    var bottom = cssHeight - 18;
    var usable = Math.max(1, bottom - top);
    var span = Math.max(1, window_.to - window_.from);

    /* Grid: three fixed horizontal rules. Fixed height and fixed bands mean no layout shift when the
     * numbers change, which is a requirement rather than a preference. */
    ctx.strokeStyle = css('--line', '#262b30');
    ctx.lineWidth = 1;
    for (var row = 0; row <= 2; row += 1) {
      var y = top + (usable * row) / 2;
      ctx.beginPath();
      ctx.moveTo(0, y + 0.5);
      ctx.lineTo(cssWidth, y + 0.5);
      ctx.stroke();
    }

    ctx.strokeStyle = css('--ok', '#4f9d69');
    ctx.lineWidth = 1.5;
    /* Each contiguous run is stroked separately: a new path per run is what makes a gap visible. */
    logic.segments(samples).forEach(function (run) {
      ctx.beginPath();
      run.forEach(function (sample, index) {
        var x = ((sample.elapsed_s - window_.from) / span) * cssWidth;
        var y = bottom - (sample.echoes / peak) * usable;
        if (index === 0) ctx.moveTo(x, y);
        else ctx.lineTo(x, y);
      });
      ctx.stroke();
    });

    ctx.fillStyle = css('--muted', '#98a1a9');
    ctx.font = '11px ui-monospace, monospace';
    ctx.fillText('echoes/s, peak ' + peak, 4, cssHeight - 5);
    ctx.fillText(window_.to.toFixed(0) + 's', cssWidth - 40, cssHeight - 5);
  }

  function announce(message) {
    var live = document.getElementById('live-status');
    if (live) live.textContent = message;
  }

  function toggle() {
    state.paused = !state.paused;
    var button = document.getElementById('trace-toggle');
    if (button) button.textContent = state.paused ? 'Resume' : 'Pause';
    announce(state.paused ? 'Trace paused. The measurement continues.' : 'Trace running.');
    draw();
  }

  function zoom(direction) {
    state.zoom = Math.min(1, Math.max(0.1, state.zoom * (direction > 0 ? 0.75 : 1 / 0.75)));
    announce('Zoom ' + Math.round(state.zoom * 100) + ' per cent of the buffer.');
    draw();
  }

  function reset() {
    state.zoom = 1;
    state.paused = false;
    var button = document.getElementById('trace-toggle');
    if (button) button.textContent = 'Pause';
    announce('Trace reset to the full buffer.');
    draw();
  }

  function wire() {
    var toggleButton = document.getElementById('trace-toggle');
    var zoomIn = document.getElementById('trace-zoom-in');
    var zoomOut = document.getElementById('trace-zoom-out');
    var resetButton = document.getElementById('trace-reset');
    if (toggleButton) toggleButton.addEventListener('click', toggle);
    if (zoomIn) zoomIn.addEventListener('click', function () { zoom(1); });
    if (zoomOut) zoomOut.addEventListener('click', function () { zoom(-1); });
    if (resetButton) resetButton.addEventListener('click', reset);

    /* Reduced motion: no animation at all, just a redraw on each update. */
    state.frozen = prefersReducedMotion();
    draw();
  }

  /* The page calls this on every 1 Hz state update. A paused trace keeps its buffer and stops
   * growing, so "pause" means "stop showing me new data", not "stop measuring". */
  window.CDTrace = {
    update: function (state_json) {
      if (state.frozen) return;
      if (!state_json || state.paused) return;
      var counters = state_json.counters || {};
      var families = counters.families || {};
      var sent = 0;
      var echoes = 0;
      Object.keys(families).forEach(function (family) {
        sent += Number(families[family].sent) || 0;
        echoes += Number(families[family].echoes) || 0;
      });
      if (!sent && !Object.keys(families).length) {
        draw();
        return;
      }
      logic.push(state.buffer, {
        elapsed_s: Number(counters.elapsed_s) || state.buffer.samples.length,
        sent: sent,
        echoes: echoes,
        observed: true,
      });
      draw();
    },
    reset: reset,
  };

  document.addEventListener('DOMContentLoaded', wire);
  window.addEventListener('resize', draw);
})();
