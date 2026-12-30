'use strict';

// The manual hold ("Hold charging now") on the pages. It holds grid charging
// with no appliance running, so it must not be worded as laundry: "Charging
// is held while laundry runs" sent the reader looking for a washer.

const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const v2 = fs.readFileSync(path.join(__dirname, '../web/v2.js'), 'utf8');
const rules = fs.readFileSync(path.join(__dirname, '../web/v2_rules.js'), 'utf8');
const html = fs.readFileSync(path.join(__dirname, '../web/v2.html'), 'utf8');
const classic = fs.readFileSync(path.join(__dirname, '../web/app.js'), 'utf8');

function fn(name) {
  const start = v2.indexOf('  function ' + name + '(');
  assert.ok(start >= 0, name + ' not found');
  const ctx = vm.createContext({});
  vm.runInContext(v2.slice(start, v2.indexOf('\n  }\n', start) + 4), ctx);
  return ctx[name];
}

const clock = (ts) => 'T' + ts;
// The overview's laundry block, as the server sends it.
const block = (over) => ({ enabled: true, blocked: false, manual_hold: false, names: null,
  expected_finish_ts: null, charge_not_before_ts: null, monitoring_degraded: false, ...over });

test('a manual hold names the switch and where to turn it off', () => {
  const check = fn('laundryCheck');
  const line = check(block({ blocked: true, manual_hold: true, names: 'laundry' }), clock);
  assert.deepEqual(Array.from(line), ['warn', 'Grid charging on hold: "Hold charging now" is on',
    'Charging stays off until you turn that off in Rules & plugs.']);
  assert.doesNotMatch(line[1] + line[2], /laundry|runs|washer|dryer/);
  // An appliance running as well changes nothing: the switch still holds.
  const both = check(block({ blocked: true, manual_hold: true, names: 'the dryer', expected_finish_ts: 700 }), clock);
  assert.deepEqual(Array.from(both), Array.from(line));
});

test('the line names the switch and the page as the dashboard does', () => {
  const [, title, detail] = fn('laundryCheck')(block({ blocked: true, manual_hold: true }), clock);
  const label = title.match(/"([^"]+)"/)[1];
  assert.ok(rules.includes("key: 'lg_manual_hold', type: 'check', label: '" + label + "'"), label);
  const page = detail.match(/ in (.+)\.$/)[1];
  assert.ok(html.includes('<h1>' + page.replace('&', '&amp;') + '</h1>'), page);
});

test('an appliance hold reads as before', () => {
  const check = fn('laundryCheck');
  assert.deepEqual(Array.from(check(block({ blocked: true, names: 'the dryer', expected_finish_ts: 700 }), clock)),
    ['warn', 'Grid charging on hold for laundry', 'Charging is held while the dryer runs, expected to finish around T700.']);
  assert.deepEqual(Array.from(check(block({ blocked: true, names: 'laundry' }), clock)),
    ['warn', 'Grid charging on hold for laundry', 'Charging is held while laundry runs.']);
  // A page built before the flag existed sends none.
  const older = block({ blocked: true, names: 'the washer' });
  delete older.manual_hold;
  assert.equal(check(older, clock)[2], 'Charging is held while the washer runs.');
});

test('with nothing held the line is the same as before', () => {
  const check = fn('laundryCheck');
  assert.deepEqual(Array.from(check(block({ enabled: false }), clock)),
    ['warn', 'Laundry hold is off', 'Charging is not paused while the washer or dryer runs.']);
  assert.deepEqual(Array.from(check(block({ monitoring_degraded: true }), clock)),
    ['warn', 'Laundry status is uncertain', 'The washer or dryer is not reporting reliably.']);
  assert.deepEqual(Array.from(check(block({}), clock)),
    ['ok', 'Laundry is clear', 'Charging is held whenever the washer or dryer runs.']);
  // The flag means nothing unless charging is held.
  assert.equal(check(block({ manual_hold: true }), clock)[1], 'Laundry is clear');
});

test('the charging page takes its hold line from that function', () => {
  assert.match(v2, /const checks = \[laundryCheck\(o\.laundry, clock\)\];/);
});

// ---------- the classic page ----------
function classicPlan(lg) {
  const element = { innerHTML: '', hidden: true };
  const context = vm.createContext({ $: () => element });
  for (const name of ['escapeHtml', 'renderSmartChargePlan']) {
    const start = classic.indexOf('function ' + name + '(');
    assert.ok(start >= 0, name + ' not found');
    vm.runInContext(classic.slice(start, classic.indexOf('\n}', start) + 2), context);
  }
  context.renderSmartChargePlan({ action: 'off', mode: 'active', target_sunrise_soc_pct: 32,
    reason: 'LG 240 V interlock: manual reservation keeps 240 V available', lg_protection: lg });
  return element.innerHTML;
}

test('the classic page does not wait for an appliance during a manual hold', () => {
  const shown = classicPlan({ blocked_now: true, manual_hold: true, timing_uncertain: true,
    expected_finish_ts: null, charge_not_before_ts: null, soc_at_finish_pct: null });
  assert.match(shown, /LG estimated finish<\/span><span>None — the manual hold keeps charging OFF</);
  assert.match(shown, /LG planning constraint<\/span><span>No charging until the manual hold is turned off</);
  assert.doesNotMatch(shown, /Unknown — charging held OFF|reliable finish estimate/);
});

test('the classic page words an appliance hold as before', () => {
  const untimed = classicPlan({ blocked_now: true, manual_hold: false, timing_uncertain: true,
    expected_finish_ts: null, charge_not_before_ts: null, soc_at_finish_pct: null });
  assert.match(untimed, /LG estimated finish<\/span><span>Unknown — charging held OFF</);
  assert.match(untimed, /LG planning constraint<\/span><span>No charging assumed until a reliable finish estimate or eligible status</);
  assert.doesNotMatch(untimed, /manual hold keeps|manual hold is turned off/);
  const clear = classicPlan({ blocked_now: false, manual_hold: false });
  assert.match(clear, /All selected appliances OFF or LG-disconnected/);
  assert.match(clear, /LG planning constraint<\/span><span>No hold</);
});
