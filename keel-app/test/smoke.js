// Opens the built app in real Electron, the way installed copies run it, and walks through it.
// Fails on any script error or blocked resource. Run: npm run build:web && npm run test:app
const { app, BrowserWindow } = require('electron');
const fs = require('fs'), os = require('os'), path = require('path');

app.setPath('userData', fs.mkdtempSync(path.join(os.tmpdir(), 'keel-smoke-'))); // never your real data
const problems = [];
const giveUp = setTimeout(() => finish('timed out'), 60000);
function finish(err) {
  clearTimeout(giveUp); if (err) problems.push(String(err));
  console.log(problems.length ? 'SMOKE FAILED\n' + problems.join('\n') : 'smoke test passed'); app.exit(problems.length ? 1 : 0);
}
require('../electron/main'); // the real shell: real window settings, preload and file loading
app.on('web-contents-created', (e, wc) => {
  wc.on('console-message', (ev, level, message) => { if (level >= 3) problems.push(message); });
  wc.on('preload-error', (ev, file, err) => problems.push('preload: ' + err.message));
  wc.once('did-finish-load', async () => {
    try {
      const seen = await wc.executeJavaScript(`(async () => {
        const wait = ms => new Promise(r => setTimeout(r, ms)), out = { bridge: !!window.keelNative, pages: {} };
        document.querySelector('[data-act=load-sample]').click(); await wait(400);
        // Every tab, then every section of that tab.
        for (const a of [...document.querySelectorAll('#nav a')].map(a => a.hash)) {
          location.hash = a; await wait(120); out.pages[a] = document.getElementById('main').innerText.length;
          for (const sub of [...document.querySelectorAll('.subtabs a')].map(x => x.hash)) { location.hash = sub; await wait(120); out.pages[sub] = document.getElementById('main').innerText.length; }
        }
        out.help = !!document.querySelector('[data-act=help]');
        document.getElementById('add-btn').click(); await wait(150); out.quick = document.querySelectorAll('.quick').length; document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }));
        await document.fonts.ready; out.fonts = [...document.fonts].filter(f => f.status === 'loaded').length;
        out.saved = !!localStorage.getItem('keel-budget-v1'); return out; })()`);
      console.log(JSON.stringify(seen));
      if (!seen.bridge) problems.push('the desktop bridge is missing');
      if (!seen.saved) problems.push('nothing was saved');
      if (!seen.fonts) problems.push('fonts did not load');
      if (Object.keys(seen.pages).length < 15) problems.push('pages are missing');
      if (!seen.help) problems.push('the page help button is missing');
      if ((seen.quick || 0) < 4) problems.push('the add button did not open its menu');
      for (const [p, n] of Object.entries(seen.pages)) if (n < 100) problems.push('page is empty: ' + p);
      finish();
    } catch (err) { finish(err); }
  });
});
