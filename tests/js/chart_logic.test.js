/* The chart's ring buffer and window logic, verified without a browser.
 *
 * Run with: node --test tests/js/
 *
 * This is a local check, not a CI gate: the project deliberately has no node toolchain for BUILDING.
 * Running the logic under node here is honest verification of the part that has no DOM; the drawing
 * itself still needs a browser and is not claimed to be verified.
 */
const test = require('node:test');
const assert = require('node:assert');
const logic = require('../../client/connectiondoctor_agent/ui/chart_logic.js');

function buffer() {
  return logic.createBuffer(300);
}

function pushAll(target, series) {
  series.forEach((sample) => logic.push(target, sample));
  return target;
}

test('cumulative counters become per-second deltas', () => {
  const b = buffer();
  pushAll(b, [
    { elapsed_s: 1, sent: 50, echoes: 50 },
    { elapsed_s: 2, sent: 100, echoes: 99 },
  ]);
  assert.strictEqual(b.samples[0].echoes, 0, 'the first sample has no predecessor to difference');
  assert.strictEqual(b.samples[1].echoes, 49);
  assert.strictEqual(b.samples[1].sent, 50);
});

test('the buffer is bounded and drops the oldest first', () => {
  const b = logic.createBuffer(5);
  for (let i = 1; i <= 9; i += 1) logic.push(b, { elapsed_s: i, sent: i * 10, echoes: i * 10 });
  assert.strictEqual(b.samples.length, 5);
  assert.strictEqual(b.samples[0].elapsed_s, 5);
  assert.strictEqual(b.samples[b.samples.length - 1].elapsed_s, 9);
});

test('a counter that goes backwards does not produce a negative rate', () => {
  const b = buffer();
  pushAll(b, [
    { elapsed_s: 1, sent: 100, echoes: 100 },
    { elapsed_s: 2, sent: 40, echoes: 40 },
  ]);
  assert.strictEqual(b.samples[1].sent, 0);
  assert.strictEqual(b.samples[1].echoes, 0);
});

test('an unobserved second is kept as unobserved, not as zero', () => {
  const b = buffer();
  pushAll(b, [
    { elapsed_s: 1, sent: 10, echoes: 10 },
    { elapsed_s: 2, sent: 20, echoes: 20, observed: false },
    { elapsed_s: 3, sent: 30, echoes: 30 },
  ]);
  assert.strictEqual(b.samples[1].observed, false);
});

test('a gap splits the line instead of being drawn through', () => {
  const b = buffer();
  pushAll(b, [
    { elapsed_s: 1, sent: 10, echoes: 10 },
    { elapsed_s: 2, sent: 20, echoes: 20 },
    { elapsed_s: 9, sent: 30, echoes: 30 },
    { elapsed_s: 10, sent: 40, echoes: 40 },
  ]);
  const runs = logic.segments(b.samples);
  assert.strictEqual(runs.length, 2, 'a seven-second hole must break the series');
  assert.deepStrictEqual(runs.map((run) => run.length), [2, 2]);
});

test('a single measured second is not dropped', () => {
  const b = buffer();
  pushAll(b, [
    { elapsed_s: 1, sent: 10, echoes: 10 },
    { elapsed_s: 5, sent: 20, echoes: 20 },
    { elapsed_s: 9, sent: 30, echoes: 30 },
  ]);
  const runs = logic.segments(b.samples);
  assert.strictEqual(runs.length, 3);
  assert.ok(runs.every((run) => run.length === 1));
});

test('zoom selects fewer real samples rather than spreading the same ones', () => {
  const b = buffer();
  for (let i = 1; i <= 100; i += 1) logic.push(b, { elapsed_s: i, sent: i, echoes: i });
  const full = logic.windowFor(b, 1);
  const zoomed = logic.windowFor(b, 0.25);
  assert.strictEqual(full.samples.length, 100);
  assert.strictEqual(zoomed.samples.length, 25);
  assert.ok(zoomed.from > full.from, 'the window starts later');
  assert.strictEqual(zoomed.to, full.to, 'and still ends at the newest sample');
});

test('zoom is clamped so the window can never be empty', () => {
  const b = buffer();
  for (let i = 1; i <= 10; i += 1) logic.push(b, { elapsed_s: i, sent: i, echoes: i });
  assert.ok(logic.windowFor(b, 0).samples.length >= 2);
  assert.strictEqual(logic.windowFor(b, 99).samples.length, 10);
});

test('an empty buffer describes itself honestly', () => {
  const summary = logic.describe(buffer());
  assert.strictEqual(summary.current, null, 'null, not zero: nothing was measured');
  assert.strictEqual(summary.trend, 'no samples yet');
});

test('the summary reports trend from the data, not from a guess', () => {
  const b = buffer();
  pushAll(b, [
    { elapsed_s: 1, sent: 100, echoes: 100 },
    { elapsed_s: 2, sent: 200, echoes: 190 },
    { elapsed_s: 3, sent: 300, echoes: 200 },
  ]);
  const summary = logic.describe(b);
  assert.strictEqual(summary.current, 10);
  assert.strictEqual(summary.trend, 'falling');
  assert.strictEqual(summary.peak, 90);
});
