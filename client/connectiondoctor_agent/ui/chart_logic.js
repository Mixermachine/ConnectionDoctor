/* Chart ring buffer and view window: the pure part, with no DOM and no timers.
 *
 * Kept separate from the drawing so it can be tested without a browser (`node --test
 * tests/js/chart_logic.test.js`). The rendering and the keyboard controls live in `charts.js`.
 *
 * Three rules, all of them about not misleading the reader:
 *
 *  1. A gap in the data is a gap. If samples are missing, the series must break rather than draw a
 *     straight line through seconds nobody measured.
 *  2. The buffer is bounded, and the oldest sample is dropped first -- a diagnostic page that grows
 *     without limit eventually stops being a diagnostic page.
 *  3. Zoom selects a window; it never resamples time. A zoomed view shows fewer real samples, not the
 *     same samples spread wider.
 */
(function (root, factory) {
  if (typeof module === 'object' && module.exports) {
    module.exports = factory();
  } else {
    root.CDChartLogic = factory();
  }
})(typeof globalThis !== 'undefined' ? globalThis : this, function () {
  'use strict';

  var DEFAULT_CAPACITY = 300; // 5 minutes at 1 Hz, per plan §4.9

  function createBuffer(capacity) {
    var limit = Math.max(1, Number(capacity) || DEFAULT_CAPACITY);
    return { samples: [], capacity: limit };
  }

  /* Push one 1 Hz observation. `sent` and `echoes` are cumulative counters, so the buffer stores
   * deltas: a chart of cumulative counters is a line that only goes up and hides every stall. */
  function push(buffer, sample) {
    if (!buffer || !sample) return buffer;
    var elapsed = Number(sample.elapsed_s);
    if (!isFinite(elapsed)) return buffer;
    var last = buffer.samples[buffer.samples.length - 1];
    var previousSent = last ? last.sentTotal : null;
    var previousEchoes = last ? last.echoesTotal : null;
    var sentTotal = Number(sample.sent) || 0;
    var echoesTotal = Number(sample.echoes) || 0;
    buffer.samples.push({
      elapsed_s: elapsed,
      sentTotal: sentTotal,
      echoesTotal: echoesTotal,
      sent: previousSent === null ? 0 : Math.max(0, sentTotal - previousSent),
      echoes: previousEchoes === null ? 0 : Math.max(0, echoesTotal - previousEchoes),
      observed: sample.observed !== false,
    });
    while (buffer.samples.length > buffer.capacity) {
      buffer.samples.shift();
    }
    return buffer;
  }

  /* The window to draw, given a zoom factor. factor 1 = the whole buffer. */
  function windowFor(buffer, factor) {
    var samples = (buffer && buffer.samples) || [];
    if (!samples.length) return { from: 0, to: 0, samples: [] };
    var zoom = Math.min(1, Math.max(0.05, Number(factor) || 1));
    var count = Math.max(2, Math.round(samples.length * zoom));
    var slice = samples.slice(Math.max(0, samples.length - count));
    return { from: slice[0].elapsed_s, to: slice[slice.length - 1].elapsed_s, samples: slice };
  }

  /* Split into runs of consecutive observed seconds. A run of length 1 still gets drawn: a single
   * measured second is a real observation, and dropping it would make the chart disagree with the
   * gap list. */
  function segments(samples) {
    var out = [];
    var current = null;
    for (var i = 0; i < samples.length; i += 1) {
      var sample = samples[i];
      var contiguous = current && i > 0
        && Math.abs(sample.elapsed_s - samples[i - 1].elapsed_s) <= 1.5;
      if (!sample.observed) {
        current = null;
        continue;
      }
      if (!current || !contiguous) {
        current = [];
        out.push(current);
      }
      current.push(sample);
    }
    return out;
  }

  function peak(samples, key) {
    var best = 0;
    for (var i = 0; i < samples.length; i += 1) {
      var value = Number(samples[i][key]) || 0;
      if (value > best) best = value;
    }
    return best;
  }

  /* A text summary, for a reader who cannot use the canvas: current rate and trend word. */
  function describe(buffer) {
    var samples = (buffer && buffer.samples) || [];
    if (!samples.length) {
      return { current: null, trend: 'no samples yet', peak: 0 };
    }
    var last = samples[samples.length - 1];
    var previous = samples.length > 1 ? samples[samples.length - 2] : null;
    var trend = 'steady';
    if (previous) {
      if (last.echoes < previous.echoes) trend = 'falling';
      else if (last.echoes > previous.echoes) trend = 'rising';
    }
    return { current: last.echoes, trend: trend, peak: peak(samples, 'echoes') };
  }

  return {
    DEFAULT_CAPACITY: DEFAULT_CAPACITY,
    createBuffer: createBuffer,
    push: push,
    windowFor: windowFor,
    segments: segments,
    peak: peak,
    describe: describe,
  };
});
