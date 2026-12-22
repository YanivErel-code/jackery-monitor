'use strict';

// The page behind Cloudflare's sign-in, once that has run out: it must load
// again to reach the sign-in, and must not for any other lost connection.

const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const source = fs.readFileSync(path.join(__dirname, '../web/v2.js'), 'utf8');

function watch(answer, before = {}) {
  const start = source.indexOf('function signInWatch(');
  assert.notEqual(start, -1);
  const context = vm.createContext({});
  vm.runInContext(source.slice(start, source.indexOf('\n  }', start) + 4), context);
  const page = { answer, visible: true, busy: false, time: 1000, reloads: 0, requests: [], kept: null, ...before };
  const signIn = context.signInWatch({
    request: async (url, options) => {
      page.requests.push([url, options.redirect]);
      if (page.duringRequest) page.duringRequest();
      if (page.answer instanceof Error) throw page.answer;
      return page.answer;
    },
    visible: () => page.visible, busy: () => page.busy, now: () => page.time,
    reload: () => { page.reloads += 1; },
    kept: { read: () => page.kept, write: (at) => { page.kept = at; } },
  });
  return { page, signIn };
}
const EXPIRED = { type: 'opaqueredirect', status: 0 };

test('an expired sign-in loads the page again, once', async () => {
  const { page, signIn } = watch(EXPIRED);
  await signIn.check();
  assert.equal(page.reloads, 1);
  assert.deepEqual(page.requests, [['/api/auth/me', 'manual']]);
  // The sign-in was cancelled and the page is still there, retrying every 3 s.
  for (let i = 0; i < 40; i += 1) { page.time += 3000; await signIn.check(); }
  assert.equal(page.reloads, 1);
});

test('no network, a restarting monitor or its own answers never reload the page', async () => {
  for (const answer of [new TypeError('Load failed'), { type: 'basic', status: 502 },
    { type: 'basic', status: 401 }, { type: 'basic', status: 200 }]) {
    const { page, signIn } = watch(answer);
    await signIn.check();
    await signIn.shown();
    assert.equal(page.reloads, 0);
  }
});

test('nothing happens in the background or while someone is typing, and it is taken up after', async () => {
  const { page, signIn } = watch(EXPIRED);
  page.visible = false; await signIn.check();
  page.visible = true; page.busy = true; await signIn.check();
  assert.equal(page.reloads, 0);
  assert.equal(page.requests.length, 0);
  page.busy = false; await signIn.check();
  assert.equal(page.reloads, 1);
});

test('leaving or typing while the answer is on its way counts too', async () => {
  const { page, signIn } = watch(EXPIRED);
  page.duringRequest = () => { page.visible = false; };
  await signIn.check();
  assert.equal(page.reloads, 0);
  page.visible = true; page.duringRequest = () => { page.busy = true; };
  await signIn.check();
  assert.equal(page.reloads, 0);
});

test('a page that loads without a sign-in does not go round in circles', async () => {
  const first = watch(EXPIRED, { time: 100000 });
  await first.signIn.check();
  const next = watch(EXPIRED, { time: 101000, kept: first.page.kept });
  await next.signIn.check();
  assert.equal(next.page.reloads, 0);
  const later = watch(EXPIRED, { time: 161001, kept: first.page.kept });
  await later.signIn.check();
  assert.equal(later.page.reloads, 1);
  first.signIn.connected();
  assert.equal(first.page.kept, null);
});

test('two checks at once reload once', async () => {
  const { page, signIn } = watch(EXPIRED);
  await Promise.all([signIn.check(), signIn.shown()]);
  assert.equal(page.reloads, 1);
});

test('a cancelled sign-in is asked for again at a later opening, not at once', async () => {
  const { page, signIn } = watch(EXPIRED);
  await signIn.check();
  page.time += 5000; await signIn.shown();         // the sign-in sheet just closed
  assert.equal(page.reloads, 1);
  page.time += 60000; await signIn.shown();
  assert.equal(page.reloads, 2);
});

test('a live connection clears the way for the next time it runs out', async () => {
  const { page, signIn } = watch(EXPIRED);
  await signIn.check();
  signIn.connected();
  await signIn.check();
  assert.equal(page.reloads, 2);
});

// The page's own set-up of the above, with a stand-in browser around it.
function browser(storage = new Map()) {
  const start = source.indexOf('function signInWatch(');
  const listener = source.indexOf("document.addEventListener('visibilitychange'", start);
  const block = source.slice(start, source.indexOf('\n  });', listener) + 6);
  const b = { time: 5000000, answer: EXPIRED, requests: [], reloads: 0, timers: [], listeners: {}, storage };
  b.document = { visibilityState: 'visible', activeElement: { tagName: 'BODY' },
    addEventListener: (name, handler) => { b.listeners[name] = handler; } };
  const context = vm.createContext({
    document: b.document, location: { reload: () => { b.reloads += 1; } }, Date: { now: () => b.time },
    setTimeout: (handler, ms) => { b.timers.push([handler, ms]); },
    fetch: async (url, options) => { b.requests.push([url, options?.redirect]); return b.answer; },
    sessionStorage: { getItem: (k) => (storage.has(k) ? storage.get(k) : null),
      setItem: (k, v) => storage.set(k, v), removeItem: (k) => storage.delete(k) },
  });
  b.signIn = vm.runInContext(`(() => { ${block}\n return signIn; })()`, context);
  return b;
}

test('as set up on the page: an expired sign-in reloads it, and the next page does not repeat it', async () => {
  const b = browser();
  await b.signIn.check();
  assert.deepEqual(b.requests, [['/api/auth/me', 'manual']]);
  assert.equal(b.reloads, 1);
  const next = browser(b.storage);
  await next.signIn.check();
  assert.equal(next.reloads, 0);
  next.signIn.connected();
  assert.equal(b.storage.size, 0);
});

test('as set up on the page: not while hidden, nor in the first second back on screen', async () => {
  const b = browser();
  b.document.visibilityState = 'hidden';
  b.listeners.visibilitychange();
  await b.signIn.check();
  b.document.visibilityState = 'visible';
  b.listeners.visibilitychange();
  await b.signIn.check();
  assert.equal(b.reloads, 0);
  assert.equal(b.timers.length, 1);
  const [handler, ms] = b.timers[0];
  b.time += ms;
  await handler();
  await new Promise((done) => { setImmediate(done); });
  assert.equal(b.reloads, 1);
});

test('as set up on the page: writing holds it back, a tick box or menu left in focus does not', async () => {
  for (const [field, reloads] of [[{ tagName: 'INPUT', type: 'text' }, 0], [{ tagName: 'INPUT', type: 'number' }, 0],
    [{ tagName: 'TEXTAREA' }, 0], [{ tagName: 'INPUT', type: 'checkbox' }, 1], [{ tagName: 'SELECT' }, 1]]) {
    const b = browser();
    b.document.activeElement = field;
    await b.signIn.check();
    assert.equal(b.reloads, reloads, JSON.stringify(field));
  }
});

test('the page checks when its connection drops and when a reading fails', () => {
  const connect = source.slice(source.indexOf('  function connect() {'));
  assert.match(connect.slice(connect.indexOf('ws.onclose'), connect.indexOf('setTimeout(connect')), /signIn\.check\(\)/);
  assert.match(connect, /ws\.onopen = \(\) => signIn\.connected\(\)/);
  const load = source.slice(source.indexOf('async function loadOverview('), source.indexOf('async function loadHistory('));
  assert.match(load.slice(load.indexOf('catch (e)'), load.indexOf("getJson('/api/algorithm")), /signIn\.check\(\)/);
});
