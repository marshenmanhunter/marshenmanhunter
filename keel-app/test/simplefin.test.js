const test = require('node:test'), assert = require('node:assert/strict');
const fs = require('fs'), os = require('os'), path = require('path'), Module = require('module');

const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'keel-test-')), file = path.join(dir, 'simplefin.bin');
const keychain = { on: true };
const electron = { app: { getPath: () => dir }, safeStorage: { isEncryptionAvailable: () => keychain.on,
  encryptString: s => Buffer.from(s).reverse(), decryptString: b => Buffer.from(b).reverse().toString() } };
const load = Module._load;
Module._load = (id, ...rest) => id === 'electron' ? electron : load(id, ...rest);
const simplefin = require('../electron/simplefin');
test.after(() => { Module._load = load; fs.rmSync(dir, { recursive: true, force: true }); });

const ACCESS = 'https://user:secret@bridge.simplefin.org/simplefin', TOKEN = Buffer.from('https://bridge.simplefin.org/simplefin/claim/x').toString('base64');

test('no keychain: refuses before spending the one-time token, and writes nothing', async t => {
  const f = t.mock.method(globalThis, 'fetch', async () => new Response(ACCESS));
  keychain.on = false;
  assert.equal((await simplefin.claim(TOKEN)).ok, false);
  assert.equal(f.mock.callCount(), 0);
  assert.equal(fs.existsSync(file), false);
  keychain.on = true;
  assert.deepEqual(await simplefin.claim(TOKEN), { ok: true });
  assert.ok(!fs.readFileSync(file, 'latin1').includes('secret'));
});

test('an old unencrypted key still works and gets encrypted', async () => {
  fs.writeFileSync(file, 'raw:' + ACCESS);
  assert.deepEqual(await simplefin.status(), { connected: true });
  assert.equal(fs.readFileSync(file).subarray(0, 4).toString(), 'enc:');
  assert.deepEqual(await simplefin.status(), { connected: true });
});

test('a timeout says so', async t => {
  t.mock.method(globalThis, 'fetch', async () => { throw new DOMException('slow', 'TimeoutError'); });
  assert.match((await simplefin.accounts({})).message, /too long/);
});
