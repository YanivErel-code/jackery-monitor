'use strict';

// The "Next charge" card while a charge is running. It gives the end time the
// server worked out for the charge in progress, and none when there is none:
// taking the first planned block's end instead named a block that had not
// started whenever the plug had not answered the command to stop.

const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const source = fs.readFileSync(path.join(__dirname, '../web/v2.js'), 'utf8');

function title(plan) {
  const start = source.indexOf("    if (p.charging_now) $('next-title')");
  assert.notEqual(start, -1, 'charging line not found in v2.js');
  const lines = source.slice(start).split('\n').slice(0, 3).join('\n');
  const shown = {};
  const context = vm.createContext({
    p: plan, next: plan.blocks[0],
    $: () => shown,
    clock: (ts) => 'T' + ts,
  });
  vm.runInContext(lines, context);
  return shown.textContent;
}

test('a running charge shows the end time of the charge in progress', () => {
  assert.equal(title({ charging_now: true, charging_until_ts: 700, blocks: [{ start: 100, end: 700 }] }), 'Charging now, until T700');
});

test('a running charge with no end time does not borrow the next block\'s', () => {
  assert.equal(title({ charging_now: true, charging_until_ts: null, blocks: [{ start: 900, end: 1500 }] }), 'Charging now');
  assert.equal(title({ charging_now: true, charging_until_ts: null, blocks: [] }), 'Charging now');
});

test('with no charge running the card still shows the next block', () => {
  assert.equal(title({ charging_now: false, charging_until_ts: null, blocks: [{ start: 900, end: 1500 }] }), 'T900 – T1500');
  assert.equal(title({ charging_now: false, charging_until_ts: null, blocks: [] }), 'No grid charging planned');
});
