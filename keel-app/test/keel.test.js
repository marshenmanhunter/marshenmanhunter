const test = require('node:test'), assert = require('node:assert/strict');
const loadKeel = require('./load-keel');

const plain = v => JSON.parse(JSON.stringify(v)); // values from the page's own context, made comparable
let n = 0;
const tx = (date, amount, categoryId, extra) => ({ id: 't' + n++, date, merchant: 'Shop', amount, categoryId, accountId: 'a1', notes: '', ...extra });
function budget(months, edit) {
  const k = loadKeel(), s = k.defaultSettings();
  s.accounts.push({ id: 'a1', name: 'Checking', type: 'checking', balance: 1000, history: {} });
  if (edit) edit(s);
  Object.assign(k.S, { settings: s, months, phase: 'ready' }); k.reindex();
  return k;
}

test('your share leaves out reimbursements and a partner\'s part', () => {
  const k = budget({}, s => { s.household = { enabled: true, partnerName: 'P', split: 60 }; });
  assert.equal(k.eff({ amount: -100 }), -100);
  assert.equal(k.eff({ amount: -100, shared: true }), -60);
  assert.equal(k.eff({ amount: -100, reimb: { amount: 40, status: 'pending' } }), -60);
  assert.equal(k.eff({ amount: -100, reimb: { amount: 40, status: 'written-off' } }), -100);
  assert.equal(k.eff({ amount: -100, reimb: { amount: 150, status: 'pending' } }), 0);
});

test('month totals skip transfers', () => {
  const k = budget({ '2026-03': [tx('2026-03-01', 2000, 'paycheck'), tx('2026-03-02', -50.25, 'groceries'), tx('2026-03-03', -500, 'transfer')] });
  const { income, expense, net } = k.monthStats('2026-03');
  assert.deepEqual([income, expense, net], [2000, 50.25, 1949.75]);
});

test('a spread payment loses no cents across its months', () => {
  const k = budget({ '2026-11': [tx('2026-11-10', -100, 'insurance', { spread: 3 })] });
  const per = ['2026-11', '2026-12', '2027-01'].map(ym => k.budgetStats(ym).expense);
  assert.deepEqual(per, [33.33, 33.33, 33.34]);
  assert.equal(k.budgetStats('2027-02').expense, 0);
  assert.equal(k.monthStats('2026-11').expense, 100); // cash flow still sees the whole payment
});

test('rollover carries what is left, and what is overspent', () => {
  const k = budget({ '2026-01': [tx('2026-01-05', -80, 'dining')], '2026-02': [tx('2026-02-05', -150, 'dining')] }, s => { s.budgets = { '2026-01': { dining: 100 } }; });
  const cat = { id: 'dining', rollover: true, rolloverStart: '2026-01' };
  assert.equal(k.carryFor(cat, '2026-01'), 0);
  assert.equal(k.carryFor(cat, '2026-02'), 20);
  assert.equal(k.carryFor(cat, '2026-03'), -30);
});

test('recurring dates handle short months and fixed steps', () => {
  const { occurrences } = loadKeel();
  assert.deepEqual(plain(occurrences({ cadence: 'monthly', anchor: '2026-01-31' }, '2026-01-01', '2026-04-30')), ['2026-01-31', '2026-02-28', '2026-03-31', '2026-04-30']);
  assert.deepEqual(plain(occurrences({ cadence: 'biweekly', anchor: '2026-02-20' }, '2026-03-01', '2026-03-31')), ['2026-03-06', '2026-03-20']);
  assert.deepEqual(plain(occurrences({ cadence: 'yearly', anchor: '2024-02-29' }, '2026-01-01', '2028-12-31')), ['2026-02-28', '2027-02-28', '2028-02-29']);
});

test('debt payoff: interest, order and a debt that never ends', () => {
  const { simulatePayoff } = loadKeel();
  const one = simulatePayoff([{ bal: 1000, apr: 12, min: 500 }], 0, 'avalanche');
  assert.deepEqual([one.months, one.interest], [3, 15.25]); // 10 + 5.10 + 0.15
  const debts = [{ id: 'big', bal: 3000, apr: 25, min: 50 }, { id: 'small', bal: 500, apr: 5, min: 25 }];
  const av = simulatePayoff(debts, 200, 'avalanche'), sn = simulatePayoff(debts, 200, 'snowball');
  assert.ok(av.interest < sn.interest);
  assert.ok(sn.debts[1].done < av.debts[1].done);
  assert.equal(simulatePayoff([{ bal: 1000, apr: 30, min: 10 }], 0, 'avalanche').stuck, true);
});

test('CSV and money parsing', () => {
  const k = loadKeel();
  assert.deepEqual(plain(k.parseCSV('a,b\r\n"x, ""y""","1\n2"\r\n\r\n')), [['a', 'b'], ['x, "y"', '1\n2']]);
  for (const [s, v] of [['$1,234.50', 1234.5], ['(20.00)', -20], ['-3', -3], ['−3', -3], ['', null], ['abc', null]]) assert.equal(k.parseMoney(s), v, s);
});

test('dates: one order per file, and impossible dates are refused', () => {
  const k = loadKeel();
  assert.equal(k.parseAnyDate('02/13/2026'), '2026-02-13');
  assert.equal(k.parseAnyDate('05/02/26', true), '2026-02-05');
  assert.equal(k.parseAnyDate('31.12.2026', true), '2026-12-31');
  assert.equal(k.parseAnyDate('2026-12-31T10:00'), '2026-12-31');
  assert.equal(k.parseAnyDate('13/02/2026'), null); // used to become month 13
  assert.equal(k.parseAnyDate('02/30/2026'), null);
  assert.equal(k.guessDayFirst(['05/02/2026', '13/02/2026']), true);
  assert.equal(k.guessDayFirst(['02/05/2026', '02/13/2026']), false);
  assert.equal(k.guessDayFirst(['05/02/2026', '2026-01-01', '']), null);
});

test('CSV export disarms formulas but keeps amounts as numbers', () => {
  const { csvCell } = loadKeel();
  assert.equal(csvCell('=cmd|x'), "'=cmd|x");
  assert.equal(csvCell('@SUM(A1,A2)'), '"\'@SUM(A1,A2)"');
  assert.equal(csvCell('-12.34'), '-12.34');
  assert.equal(csvCell('-1+cmd'), "'-1+cmd");
  assert.equal(csvCell('Shop "A"'), '"Shop ""A"""');
});

const DAY = 86400, at = d => Math.floor(new Date(2026, 5, d, 12).getTime() / 1000);
const feed = transactions => ({ accounts: [{ id: '1', org: { id: 'bank' }, name: 'Checking', balance: '900.00', transactions }] });
const linked = s => { s.bank.links = { 'bank:1': 'a1' }; };

test('bank sync: repeat syncs add nothing and keep your edits', () => {
  const k = budget({}, linked), data = feed([{ id: 'x', posted: at(10), amount: '-5.00', payee: 'Cafe' }]);
  assert.equal(k.applyBankData(data, at(1)).added, 1);
  k.S.months['2026-06'][0].categoryId = 'coffee';
  const again = k.applyBankData(data, at(1));
  assert.deepEqual([again.added, again.updated, k.S.months['2026-06'].length, k.S.months['2026-06'][0].categoryId], [0, 0, 1, 'coffee']);
  assert.equal(k.S.settings.accounts[0].balance, 900);
});

test('bank sync: two equal purchases typed by hand match two bank rows, with no duplicates', () => {
  const k = budget({ '2026-06': [tx('2026-06-10', -5, 'coffee'), tx('2026-06-10', -5, 'coffee')] }, linked);
  const r = k.applyBankData(feed([{ id: 'x', posted: at(10), amount: '-5.00' }, { id: 'y', posted: at(10), amount: '-5.00' }]), at(1));
  assert.equal(r.added, 0);
  assert.equal(k.S.months['2026-06'].length, 2);
});

test('bank sync: edits on a pending charge move to the posted one', () => {
  const k = budget({}, linked);
  k.applyBankData(feed([{ id: 'p', pending: true, transacted_at: at(10), amount: '-40.00', payee: 'Diner' }]), at(1));
  Object.assign(k.S.months['2026-06'][0], { categoryId: 'dining', notes: 'birthday' });
  k.applyBankData(feed([{ id: 'q', posted: at(10) + DAY, amount: '-48.00', payee: 'Diner' }]), at(1));
  const [t, ...rest] = k.S.months['2026-06'];
  assert.deepEqual([rest.length, t.amount, t.categoryId, t.notes], [0, -48, 'dining', 'birthday']);
});

test('setup tokens must point at SimpleFIN', () => {
  const { sfinDecodeToken } = loadKeel();
  for (const ok of ['https://beta-bridge.simplefin.org/simplefin/claim/x', 'https://bridge.simplefin.org/simplefin/claim/x']) assert.equal(sfinDecodeToken(btoa(ok)), ok);
  for (const bad of ['https://evil.example/claim', 'https://simplefin.org.evil.example/x', 'https://evilsimplefin.org/x', 'http://bridge.simplefin.org/x', 'junk']) assert.equal(sfinDecodeToken(btoa(bad)), null, bad);
});

test('a dead connection ends in a message, not a stuck Sync button', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const hang = (url, { signal }) => new Promise((_, no) => signal.addEventListener('abort', () => no(signal.reason)));
  const k = loadKeel({ fetch: hang });
  k.S.settings = k.defaultSettings(); k.S.phase = 'ready'; k.reindex();
  k.disk.set('keel-sfin-access', 'https://u:p@bridge.simplefin.org/simplefin'); k.Bank.connected = true;
  const done = k.syncBank(false);
  assert.equal(k.Bank.busy, true);
  t.mock.timers.tick(60000); await done;
  assert.equal(k.Bank.busy, false);
  assert.match(k.S.settings.bank.lastError, /too long/);
});

test('a full disk keeps the last good save, keeps warning, and recovers', () => {
  const s = loadKeel().defaultSettings(), k = loadKeel({ stored: { settings: s, months: {} } }), before = k.disk.get('keel-budget-v1');
  k.localStorage.full = true; k.S.settings.currency = 'EUR'; k.Store.saveLocal();
  assert.equal(k.disk.get('keel-budget-v1'), before);
  assert.match(k.sampleBanner(), /cannot save/);
  k.localStorage.full = false; k.Store.persist('settings'); k.fire('pagehide'); // closing at once still saves
  assert.equal(JSON.parse(k.disk.get('keel-budget-v1')).settings.currency, 'EUR');
  assert.doesNotMatch(k.sampleBanner(), /cannot save/);
});

test('bank sync: a match prefers the same merchant, then the closest day', () => {
  const k = budget({ '2026-06': [tx('2026-06-11', -5, 'dining', { id: 'far', merchant: 'Deli' }), tx('2026-06-08', -5, 'coffee', { id: 'cafe', merchant: 'Cafe Uno' })] }, linked);
  k.applyBankData(feed([{ id: 'x', posted: at(10), amount: '-5.00', payee: 'CAFE UNO #12' }]), at(1));
  assert.equal(k.S.months['2026-06'].find(t => t.extId).id, 'cafe');
});

test('bank sync: two pending charges never hand their edits to the same posted one', () => {
  const k = budget({}, linked);
  k.applyBankData(feed([{ id: 'p1', pending: true, transacted_at: at(10), amount: '-40.00', payee: 'Diner' }, { id: 'p2', pending: true, transacted_at: at(10), amount: '-42.00', payee: 'Bistro' }]), at(1));
  for (const t of k.S.months['2026-06']) t.notes = t.merchant;
  k.applyBankData(feed([{ id: 'q1', posted: at(11), amount: '-42.00', payee: 'Bistro' }, { id: 'q2', posted: at(11), amount: '-40.00', payee: 'Diner' }]), at(1));
  assert.deepEqual(plain(k.S.months['2026-06'].map(t => t.notes === t.merchant)), [true, true]);
});

test('undo brings back a delete, but never overwrites a later change', () => {
  const k = budget({ '2026-06': [tx('2026-06-10', -5, 'coffee', { id: 'a' }), tx('2026-06-11', -7, 'coffee', { id: 'b' })] });
  const del = id => k.withUndo('x', () => { const t = k.S.months['2026-06'].find(t => t.id === id); k.changed('m-' + k.removeTx(t)); });
  del('a'); k.undoDelete();
  assert.deepEqual(plain(k.S.months['2026-06'].map(t => t.id)), ['a', 'b']);
  del('a'); k.insertTx(tx('2026-06-12', -9, 'coffee', { id: 'c' })); k.changed('m-2026-06'); k.undoDelete();
  assert.deepEqual(plain(k.S.months['2026-06'].map(t => t.id)), ['c', 'b']);
});

test('layout: old links land on the right section, and each tab remembers its last section', () => {
  const k = loadKeel();
  const go = h => { k.location.hash = h; k.readHash(); return k.S.route + '/' + k.viewKey(); };
  assert.equal(go('#recurring'), 'budget/bills');
  assert.equal(go('#settle-up'), 'transactions/owed');
  assert.equal(go('#cash-flow'), 'reports/cashflow');
  assert.equal(go('#categories'), 'prefs/categories');
  assert.equal(go('#accounts-bank'), 'prefs/bank', 'bank sync now lives in Settings');
  assert.equal(go('#nonsense'), 'overview/overview');
  assert.equal(go('#budget-goals'), 'budget/goals');
  assert.equal(go('#budget'), 'budget/goals', 'returns to the last section used');
  assert.equal(go('#budget-nope'), 'budget/goals', 'an unknown section falls back');
});

test('layout: every section has a page and help text', () => {
  const k = loadKeel();
  for (const id of Object.keys(k.SECTIONS)) {
    assert.equal(typeof k.VIEWS[id], 'function', 'page for ' + id);
    assert.ok(k.HELP[id] && k.HELP[id].how.length, 'help for ' + id);
  }
});

test('layout: sections move between tabs, hide, and reorder; tabs hide and reorder', () => {
  const k = loadKeel();
  k.S.settings = k.normalizeSettings(k.defaultSettings());
  assert.ok(!k.navShown().includes('reports'), 'Reports starts hidden');
  assert.equal(k.navShown().length, 5);
  const nav = k.S.settings.nav;
  nav.place = { combine: 'accounts', general: 'budget' };
  assert.equal(k.placeOf('combine'), 'accounts', 'a section moves');
  assert.equal(k.placeOf('general'), 'prefs', 'General never leaves Settings');
  nav.hiddenSections = ['owed', 'general'];
  assert.deepEqual([...k.tabSections('transactions')], ['all']);
  assert.ok(k.tabSections('prefs').includes('general'), 'General cannot be hidden');
  nav.secOrder = ['goals', 'bills'];
  assert.deepEqual([...k.tabSections('budget')].slice(0, 2), ['goals', 'bills']);
  nav.hidden = ['reports', 'prefs']; nav.order = ['budget'];
  assert.equal(k.navShown()[0], 'budget', 'custom tab order');
  assert.ok(k.navShown().includes('prefs'), 'Settings can never be hidden');
  nav.place = { cashflow: 'budget', forecast: 'budget' }; nav.hidden = [];
  assert.ok(!k.navShown().includes('reports'), 'an empty tab leaves the nav');
  k.location.hash = '#forecast'; k.readHash();
  assert.equal(k.S.route + '/' + k.viewKey(), 'budget/forecast', 'links follow a moved section');
  const again = k.normalizeSettings(JSON.parse(JSON.stringify(k.S.settings)));
  assert.ok(!again.nav.hidden.includes('reports'), 'bringing Reports back sticks after reload');
});
