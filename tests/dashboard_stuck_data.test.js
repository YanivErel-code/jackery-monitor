'use strict';

// Jackery's cloud repeating an old reading, on the V2 Live and Charging pages.

const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const v2 = fs.readFileSync(path.join(__dirname, '../web/v2.js'), 'utf8');
const html = fs.readFileSync(path.join(__dirname, '../web/v2.html'), 'utf8');

function fn(name) {
  const start = v2.indexOf('  function ' + name + '(');
  assert.ok(start >= 0, name + ' not found');
  const ctx = vm.createContext({});
  vm.runInContext(v2.slice(start, v2.indexOf('\n  }\n', start) + 4), ctx);
  return ctx[name];
}

test('the power card says how old its numbers are', () => {
  const title = fn('nowTitle');
  assert.equal(title(null, () => 'x'), 'Right now');
  assert.equal(title({ last_real_ts: 5 }, (ts, minutes) => ts + (minutes ? ' with minutes' : '')), 'Last real reading, 5 with minutes');
  assert.equal(title({ last_real_ts: null }, () => 'x'), 'Old reading');
  assert.match(html, /<h3 id="now-title">Right now<\/h3>/);
});

test('a stuck cloud is not reported as a lost connection', () => {
  const note = fn('connectionNote');
  assert.equal(note(null), null);
  assert.equal(note({ connection_status: 'connected' }), null);
  const stuck = note({ connection_status: 'error', data_stuck: { last_real_ts: 5 },
    connection_error: "Jackery's cloud is stuck. Last real reading 7:58 PM." });
  assert.equal(stuck[0], 'warn');
  assert.match(stuck[2], /Last real reading 7:58 PM\. The levels/);
  assert.equal(note({ connection_status: 'error' })[1], 'Not connected to the Jackery');
});

test('readings that stopped are not blamed on the cloud', () => {
  const lost = fn('connectionNote')({ connection_status: 'error', data_stuck: { last_real_ts: 5, cause: 'no_readings' },
    connection_error: 'No live readings since 10:22 PM.' });
  assert.equal(lost[0], 'alert');
  assert.equal(lost[1], 'No live readings');
  assert.match(lost[2], /since 10:22 PM\. The levels/);
  assert.doesNotMatch(lost[1] + lost[2], /cloud/);
});

test('the charge check does not claim to be ready without readings', () => {
  const check = fn('verificationCheck');
  assert.equal(check({ status: 'telemetry_unavailable' })[0], 'warn');
  assert.equal(check({ status: 'idle' })[1], 'Charge check is ready');
});
