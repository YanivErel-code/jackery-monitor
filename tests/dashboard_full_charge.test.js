'use strict';

// Periodic full charge on the V2 pages: the two settings in the grid
// charging form, the line under it, the excess-solar status line and the
// "Next charge" card.

const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const rules = fs.readFileSync(path.join(__dirname, '../web/v2_rules.js'), 'utf8');
const v2 = fs.readFileSync(path.join(__dirname, '../web/v2.js'), 'utf8');
const html = fs.readFileSync(path.join(__dirname, '../web/v2.html'), 'utf8');

function fn(source, name, context = {}) {
  const start = source.indexOf('  function ' + name + '(');
  assert.ok(start >= 0, name + ' not found');
  const end = source.indexOf('\n  }\n', start) + 4;
  const ctx = vm.createContext(context);
  vm.runInContext(source.slice(start, end), ctx);
  return ctx[name];
}

const PST = -8 * 3600;
const at = (iso) => Date.parse(iso) / 1000;
const line = fn(rules, 'fullChargeLine');
const base = { enabled: true, every_months: 3, last_full_ts: at('2026-10-16T15:29:00-07:00'),
  due_ts: at('2027-01-16T15:29:00-08:00'), due: false, state: 'idle', starts_ts: null, estimate_h: null,
  reason: '', sun_ts: null, failed_ts: null };

test('the form has the two settings with their wording and limits', () => {
  const start = rules.indexOf('  const SMART = [');
  const end = rules.indexOf("].map((s) => ({ ...s, form: 'smart' }));", start);
  const smart = vm.runInContext(rules.slice(start, end) + ']; SMART', vm.createContext({ MODES: [], plugOptions: () => [] }));
  const check = smart.find((s) => s.key === 'full_charge_enabled');
  const every = smart.find((s) => s.key === 'full_charge_every_months');
  assert.equal(check.type, 'check');
  assert.equal(check.label, 'Charge to 100% regularly');
  assert.equal(check.hint, 'Lets the battery reach 100% now and then so the packs balance. Solar counts; the grid finishes it when the sun can\'t, in one long charge. The car is not charged from excess solar while it is due. It replaces the car page\'s own balance rule.');
  assert.equal(every.label, 'Full charge every');
  assert.equal(every.unit, 'months');
  assert.deepEqual([every.min, every.max, every.whole], [1, 12, true]);
});

test('the months field takes whole numbers from 1 to 12 only', () => {
  const readForm = fn(rules, 'readForm');
  const spec = [{ key: 'full_charge_every_months', label: 'Full charge every', min: 1, max: 12, whole: true }];
  const root = (value) => ({ querySelector: () => ({ value }) });
  assert.deepEqual(JSON.parse(JSON.stringify(readForm(root('6'), spec))), { full_charge_every_months: 6 });
  assert.throws(() => readForm(root('2.5'), spec), /Full charge every must be a whole number/);
  assert.throws(() => readForm(root('13'), spec), /between 1 and 12/);
  assert.throws(() => readForm(root('0'), spec), /between 1 and 12/);
});

test('the line under the form: last and next', () => {
  assert.equal(line(base, PST), 'Last full charge: Oct 16. Next due: Jan 16.');
});

test('the line under the form: waiting for the sun', () => {
  assert.equal(line({ ...base, due: true, state: 'waiting_for_sun', sun_ts: at('2026-12-05T13:00:00-08:00') }, PST),
    'Due now: waiting for the sun on Saturday.');
});

test('the line under the form: charging to 100% from a time', () => {
  const fc = { ...base, due: true, state: 'scheduled', starts_ts: at('2026-12-04T23:10:00-08:00'), estimate_h: 7.94 };
  assert.equal(line(fc, PST), 'Due now: charging to 100% from 11:10 PM, about 7.9 h.');
  assert.equal(line({ ...fc, state: 'charging', estimate_h: 18.6 }, PST), 'Due now: charging to 100% from 11:10 PM, about 19 h.');
});

test('the line under the form: no full charge on record', () => {
  const never = { ...base, last_full_ts: null, due_ts: null };
  assert.equal(line({ ...never, enabled: false }, PST), 'No full charge in the recorded history: due as soon as this is on.');
  assert.equal(line({ ...base, enabled: false }, PST), 'Last full charge: Oct 16.');
});

test('the line under the form: a run that could not finish', () => {
  const failed = { ...base, state: 'could_not_finish', failed_ts: at('2026-12-04T09:00:00-08:00'),
    due_ts: at('2026-12-11T09:00:00-08:00') };
  assert.equal(line(failed, PST), 'Full charge stopped: could not reach 100%. Trying again on Dec 11.');
  const weak = { ...base, due: true, state: 'could_not_finish',
    reason: 'full charge cannot reach 100%: the grid charge does not exceed what the home uses' };
  assert.equal(line(weak, PST), 'Full charge cannot reach 100%: the grid charge does not exceed what the home uses.');
});

test('the line under the form: no grid run, and the week of holding the car is over', () => {
  const released = { ...base, due: true, state: 'waiting_for_sun', car_released: true };
  assert.equal(line(released, PST), 'Full charge due: grid charging is off, so the car is charging again.');
  assert.equal(line({ ...released, car_released: false }, PST), 'Due now: waiting for the sun, as grid charging is not on.');
});

test('the line sits under the form next to the measured charging power', () => {
  assert.match(html, /<p id="smart-rate" class="muted small"><\/p>\s*<p id="smart-full" class="muted small"><\/p>/);
  assert.match(rules, /\$\('smart-full'\)\.textContent = fullChargeLine\(smartFull, window\.V2\.tz\(\)\);/);
});

test('the excess-solar status line names a full charge that holds the car off', () => {
  const hold = fn(rules, 'solarHoldText');
  assert.equal(hold({ ...base, due: true, state: 'waiting_for_sun' }),
    'Car charging is held off until the battery reaches 100%: a full charge is due.');
  assert.equal(hold({ ...base, due: true, state: 'charging' }),
    'Car charging is held off: the battery is charging to 100% so the packs balance.');
  assert.equal(hold({ ...base, due: false }), '');
  assert.equal(hold({ ...base, due: true, enabled: false, state: 'charging' }), '');
  assert.equal(hold({ ...base, due: true, state: 'could_not_finish' }), '');
  assert.equal(hold({ ...base, due: true, state: 'waiting_for_sun', car_released: true }),
    'Full charge due: grid charging is off, so the car is charging again.');
  assert.equal(hold(null), '');
});

test('the next-charge card says when the full charge runs', () => {
  const next = fn(v2, 'fullChargeNext');
  const clock = (ts) => 'T' + ts;
  assert.deepEqual({ ...next({ full_charge: { state: 'charging' }, charging_now: true, charging_until_ts: 900, blocks: [{ start: 0, end: 900 }] }, clock) },
    { title: 'Charging to 100% now, until about T900', note: 'One long charge to 100% so the packs balance; it stops when the battery is full.' });
  assert.equal(next({ full_charge: { state: 'scheduled', starts_ts: 500 }, charging_now: false, blocks: [{ start: 500, end: 900 }] }, clock).title,
    'Charging to 100% from T500');
  // A planner block ahead of it is still the next charge.
  assert.equal(next({ full_charge: { state: 'scheduled', starts_ts: 5000 }, charging_now: false, blocks: [{ start: 500, end: 900 }] }, clock), null);
  assert.equal(next({ full_charge: null, charging_now: true, blocks: [] }, clock), null);
});

test('the line under the form: test mode shows what it would do', () => {
  const dry = { ...base, due: true, dry_run: true };
  assert.equal(line({ ...dry, state: 'scheduled', starts_ts: at('2026-12-04T23:10:00-08:00'), estimate_h: 7.94 }, PST),
    'Test mode: would charge to 100% from 11:10 PM, about 7.9 h.');
  assert.equal(line({ ...dry, state: 'waiting_for_sun', sun_ts: at('2026-12-05T13:00:00-08:00') }, PST),
    'Test mode: would wait for the sun on Saturday.');
  assert.equal(line({ ...dry, state: 'scheduled' }, PST), 'Test mode: the start time is set at the next plan check.');
});

test('the line under the form: paused by the hold, the plug switching off, the packs quiet', () => {
  const run = { ...base, due: true, state: 'charging', starts_ts: at('2026-12-04T23:10:00-08:00'), estimate_h: 19 };
  assert.equal(line({ ...run, paused: true }, PST),
    'Due now: the charge to 100% is paused by the hold; it carries on when the hold ends.');
  assert.equal(line({ ...run, paused: true, car_released: true,
    reason: 'full charge due: grid charging is on hold, so the car is charging again' }, PST),
  'Full charge due: grid charging is on hold, so the car is charging again.');
  assert.equal(line({ ...base, stopping: true }, PST), 'Full charge done: grid charging is switching off.');
  const quiet = { ...base, state: 'could_not_finish', failed_ts: at('2026-12-04T09:00:00-08:00'),
    due_ts: at('2026-12-11T09:00:00-08:00'),
    reason: 'full charge could not confirm 100% (pack readings missing); trying again on Dec 11' };
  assert.equal(line(quiet, PST),
    'Full charge stopped: the packs stopped reporting, so 100% could not be confirmed. Trying again on Dec 11.');
});

test('the excess-solar status line: test mode, the plug switching off, a hold', () => {
  const hold = fn(rules, 'solarHoldText');
  assert.equal(hold({ ...base, due: true, state: 'scheduled', dry_run: true }), '');
  assert.equal(hold({ ...base, stopping: true }),
    'Car charging is held off until grid charging has switched off after the full charge.');
  assert.equal(hold({ ...base, due: true, state: 'charging', paused: true }),
    'Car charging is held off: the charge to 100% is paused by the hold.');
  assert.equal(hold({ ...base, due: true, state: 'charging', paused: true, car_released: true }),
    'Full charge due: grid charging is on hold, so the car is charging again.');
});

test('the excess-solar page says the full charge replaces its balance settings while it is on', () => {
  const note = fn(rules, 'solarBalanceNote');
  assert.equal(note({ ...base, enabled: true }),
    '"Charge to 100% regularly" (Grid charging page) is on, so it replaces these balance settings: the car waits only while that full charge is due.');
  assert.equal(note(null), '');
  assert.equal(note({ ...base, enabled: false }), '');
  // It sits in the advanced settings just before the first balance field.
  assert.match(rules, /const balanceAt = adv\.findIndex\(\(s\) => s\.key\.startsWith\('balance_'\)\);/);
  assert.match(rules, /if \(note && balanceAt >= 0\) advanced\.splice\(balanceAt, 0, el\('p', \{ class: 'muted small', text: note \}\)\);/);
});

test('a full charge cut short with the grid plug on: the line and the car page say why the car waits', () => {
  const hold = fn(rules, 'solarHoldText');
  const cut = { ...base, due: true, state: 'scheduled', dry_run: true, stopping: true, plug_left_on: true,
    reason: 'full charge cut short with the grid plug on; car charging waits until automatic grid charging switches the plug off, or until Dec 11' };
  assert.equal(line(cut, PST),
    'Full charge cut short with the grid plug on; car charging waits until automatic grid charging switches the plug off, or until Dec 11.');
  assert.equal(hold(cut),
    'Car charging is held off: a full charge was cut short with the grid plug on, so the car waits until grid charging switches it off (at most a week).');
  // A given-up run cut short the same way says the same.
  assert.equal(line({ ...cut, state: 'could_not_finish', failed_ts: base.due_ts, due_ts: base.due_ts }, PST), line(cut, PST));
});

test('a full charge ended by leaving automatic mode whose plug did not switch off: the pages say it is still on', () => {
  const hold = fn(rules, 'solarHoldText');
  const stuck = { ...base, due: true, state: 'scheduled', dry_run: true, stopping: true, plug_left_on: true,
    plug_off_unconfirmed: true,
    reason: 'full charge ended as grid charging left automatic mode, but the grid plug did not switch off: it is still on, so car charging waits until it is off' };
  assert.equal(line(stuck, PST),
    'Full charge ended as grid charging left automatic mode, but the grid plug did not switch off: it is still on, so car charging waits until it is off.');
  assert.equal(line({ ...stuck, reason: '' }, PST),
    'Full charge ended, but the grid plug did not switch off: it is still on, so car charging waits until it is off.');
  assert.equal(hold(stuck),
    'Car charging is held off: the grid plug did not switch off when the full charge ended, so it is still on; the car waits until it is off.');
  // No week's limit here, unlike a run cut short with the plug last on.
  assert.doesNotMatch(hold(stuck), /week/);
  assert.equal(hold({ ...stuck, enabled: false }), '');
});

test('the charge check line: the sun covering the battery during the charge to 100% is not a fault', () => {
  const check = fn(v2, 'verificationCheck');
  assert.deepEqual(Array.from(check({ status: 'solar', waiting_on: 'sun' })), ['ok', 'Plug is on, the sun is charging the battery',
    'During the charge to 100% the battery takes the sun first, so the grid input reads 0 W for now. Nothing needs fixing.']);
  assert.equal(check({ status: 'not_charging' })[0], 'alert');
  assert.equal(check({ status: 'charging' })[1], 'Charging confirmed');
  assert.equal(check({ status: 'pending', waiting_on: 'weak_sunlight' })[0], 'warn');
  assert.equal(check({ status: 'idle' })[1], 'Charge check is ready');
  assert.match(v2, /checks\.push\(verificationCheck\(o\.verification\)\);/);
});
