// Runs the script inside src/keel-budget.html, the one that ships, against a stand-in page.
// Nothing is copied or extracted by hand, so the tests cannot drift from the app.
const fs = require('fs'), path = require('path'), vm = require('vm');

const EXPORTS = ['S', 'Store', 'Bank', 'reindex', 'defaultSettings', 'normalizeSettings', 'eff', 'monthStats', 'budgetStats', 'buildSpread',
  'carryFor', 'occurrences', 'simulatePayoff', 'parseCSV', 'parseAnyDate', 'guessDayFirst', 'parseMoney', 'csvCell', 'addM', 'applyBankData',
  'sfinDecodeToken', 'syncBank', 'sampleBanner', 'insertTx', 'withUndo', 'undoDelete', 'removeTx', 'changed', 'readHash', 'navShown', 'viewKey', 'TABS', 'HELP', 'VIEWS', 'SECTIONS', 'tabSections', 'placeOf', 'normalizeSettings', 'defaultSettings'];

function element() {
  const el = { innerHTML: '', textContent: '', dataset: {}, style: {}, classList: { add() {}, remove() {}, toggle() {} },
    setAttribute() {}, addEventListener() {}, contains: () => false, querySelector: () => null, querySelectorAll: () => [], getBoundingClientRect: () => ({ width: 0, height: 0 }) };
  return el;
}

module.exports = function loadKeel({ stored = null, fetch = null } = {}) {
  const html = fs.readFileSync(path.join(__dirname, '..', 'src', 'keel-budget.html'), 'utf8').replace(/\r\n/g, '\n');
  const script = html.match(/<script>([\s\S]*)<\/script>/)[1];
  const parts = script.split('\nboot();\n');
  if (parts.length !== 2) throw new Error('load-keel: expected exactly one boot() line');
  const els = {}, listeners = {}, disk = new Map(stored ? [['keel-budget-v1', JSON.stringify(stored)]] : []);
  const localStorage = { full: false, getItem: k => disk.has(k) ? disk.get(k) : null, removeItem: k => disk.delete(k),
    setItem(k, v) { if (this.full) throw new Error('QuotaExceededError'); disk.set(k, v); } };
  const on = (name, f) => { (listeners[name] = listeners[name] || []).push(f); };
  const ctx = { console, structuredClone, setTimeout, clearTimeout, setInterval() {}, Intl, URL, URLSearchParams, AbortController, atob, btoa, fetch, localStorage,
    location: { hash: '' }, addEventListener: on, scrollTo() {}, getComputedStyle: () => ({ getPropertyValue: () => '' }), requestAnimationFrame() {},
    matchMedia: () => ({ matches: false, addEventListener() {} }), ResizeObserver: class { observe() {} disconnect() {} },
    document: { getElementById: id => els[id] || (els[id] = element()), body: element(), documentElement: element(), createElement: element, addEventListener() {}, querySelectorAll: () => [], querySelector: () => null, visibilityState: 'visible' } };
  ctx.window = ctx;
  vm.runInNewContext(`${parts[0]}\nwindow.keel = { ${EXPORTS.join(', ')} };\nboot();\n${parts[1]}`, ctx, { filename: 'keel-budget.html' });
  return { ...ctx.keel, disk, localStorage, location: ctx.location, fire: name => (listeners[name] || []).forEach(f => f({})) };
};
