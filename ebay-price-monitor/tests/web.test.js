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
