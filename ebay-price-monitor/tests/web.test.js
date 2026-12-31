// Tests for the web page's helpers. Run: node --test tests/web.test.js
const test = require('node:test'), assert = require('node:assert/strict'), fs = require('fs'), path = require('path'), vm = require('vm');

const src = fs.readFileSync(path.join(__dirname, '../pricewatch/web/app.js'), 'utf8').replace(/\(async function start\(\)[\s\S]*$/, '');
const noop = () => {};
const w = vm.runInNewContext(src + '\n;({ ago, until, pct, money, niceTicks })', { document: { addEventListener: noop }, addEventListener: noop, Intl, Date, Math, console });

test('times read in plain words', () => {
  assert.equal(w.until(Date.now() / 1000 + 600), 'in 10 min');
  assert.equal(w.until(Date.now() / 1000 - 5), 'any moment');
  assert.match(w.ago(new Date(Date.now() - 2 * 3600e3).toISOString()), /^2 h ago$/);
});

test('missing numbers show n/a, not NaN', () => {
  assert.equal(w.money(null), 'n/a');
  assert.equal(w.pct(undefined), 'n/a');
});

test('chart ticks are round and stay in range, also for a flat line', () => {
  for (const [lo, hi] of [[380, 520], [0.4, 0.9], [100, 100]]) {
    const t = w.niceTicks(lo, hi, 6);
    assert.ok(t.length >= 2 && t.length <= 7, String(t));
  }
});

test('model colors follow the saved order, and a 9th model reuses a color with a dashed line', () => {
  const w2 = vm.runInNewContext(src + '\n;({ modelStyle, modelSeries })', { document: { addEventListener: noop }, addEventListener: noop, Intl, Date, Math, console });
  const styles = Array.from({ length: 10 }, (_, i) => w2.modelStyle(i));
  assert.deepEqual(styles.slice(0, 8).map((x) => x.color), [1, 2, 3, 4, 5, 6, 7, 8].map((n) => 'var(--m' + n + ')'));
  assert.ok(styles.slice(0, 8).every((x) => !x.dashed));
  assert.equal(styles[8].color, 'var(--m1)');
  assert.ok(styles[8].dashed && styles[8].cls.includes('dash'));
  const series = w2.modelSeries([{ name: 'RTX 4080 Super', series: [['2026-05-01', 1050], ['2026-05-02', 1040]] }, { name: 'RTX 4070', series: [] }]);
  assert.deepEqual(series.map((x) => x.name), ['RTX 4080 Super', 'RTX 4070']);
  assert.equal(series[1].color, 'var(--m2)');  // a model with no data keeps its own color
  assert.equal(new Date(series[0].pts[0].t).getDate(), 1);  // the day it was measured, in any time zone
  assert.equal(series[0].pts[1].v, 1040);
});
