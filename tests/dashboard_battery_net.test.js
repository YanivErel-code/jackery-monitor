'use strict';

// The "Battery filling / draining" figure. While the grid charges this unit
// it also carries the home; the home's use must not be taken from the
// battery's own input a second time.

const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const read = (file) => fs.readFileSync(path.join(__dirname, '../web', file), 'utf8');

function slice(file, signature, close) {
  const source = read(file);
  const start = source.indexOf(signature);
  assert.notEqual(start, -1, `${signature} not found in ${file}`);
  const context = vm.createContext({});
  vm.runInContext(source.slice(start, source.indexOf(close, start) + close.length), context);
  return context;
}

const { batteryNet } = slice('v2.js', 'function batteryNet(', '\n  }');
const { batteryNetW } = slice('app.js', 'function batteryNetW(', '\n}');

test('Live: the banner is what comes in less what the home uses, as shown', () => {
  // 30 November, 7:37 PM: grid 1,403 W of which the home takes 446 W.
  assert.equal(batteryNet(0, 1403, 446, 957), 957);
  assert.equal(batteryNet(1840, 0, 620, 1840), 1220);        // solar only
  assert.equal(batteryNet(0, 0, 786, 0), -786);              // running the home
  assert.equal(batteryNet(300, 1403, 446, 1257), 1257);      // both at once
  // More home use than the charger takes in: still filling, not draining.
  assert.equal(batteryNet(0, 2160, 1200, 960), 960);
});

test('Live: the three figures add up exactly as rounded on screen', () => {
  for (const [solar, grid, home] of [[0.4, 1403.4, 446.4], [12.5, 956.5, 445.5], [0, 1403.6, 446.5]]) {
    assert.equal(batteryNet(solar, grid, home, 0), Math.round(solar) + Math.round(grid) - Math.round(home));
  }
});

test('Live: with no solar or grid reading it falls back to the unit\'s own input', () => {
  assert.equal(batteryNet(null, null, 200, 900), 700);
  assert.equal(batteryNet(null, null, null, null), 0);
});

test('Classic: the home share the grid carries is not taken from the battery', () => {
  const charging = { input_power_w: 957, ac_input_w: 957, grid_w: 1403, output_power_w: 446 };
  assert.equal(batteryNetW(charging), 957);
  // Grid off, or a unit whose AC input already includes the home: as before.
  assert.equal(batteryNetW({ input_power_w: 0, ac_input_w: 0, grid_w: 0, output_power_w: 786 }), -786);
  assert.equal(batteryNetW({ input_power_w: 900, ac_input_w: 900, grid_w: 900, output_power_w: 300 }), 600);
  // Telemetry without the grid figure (other device types): as before.
  assert.equal(batteryNetW({ input_power_w: 500, output_power_w: 200 }), 300);
  assert.equal(batteryNetW({}), 0);
});

test('Live: input at the car port counts too', () => {
  assert.equal(batteryNet(0, 0, 60, 120, 120), 60);
  assert.equal(batteryNet(300, 1403, 446, 1377, 120), 1377);
  assert.equal(batteryNet(0, 1403, 446, 957, null), 957);
});

test('both pages use these calculations and nothing takes home use from input', () => {
  const live = read('v2.js'), classic = read('app.js');
  assert.match(live, /const net = batteryNet\(solar, grid, home, num\(t\.input_power_w\), num\(t\.car_input_w\)\);/);
  assert.doesNotMatch(live, /input_power_w\)[^;\n]*-\s*\(?home/);
  assert.equal(classic.match(/= batteryNetW\(t\);/g).length, 4);
  assert.doesNotMatch(classic, /inW\s*-\s*outW/);
  assert.doesNotMatch(classic, /\(solarW \+ gridW\) - loadW/);
});

test('Classic: the GRID figure is what is bought from the wall, as on Live', () => {
  const classic = read('app.js');
  assert.match(classic, /const gridW\s*=\s*Math\.max\(0, Math\.round\(Number\(t\.grid_w \?\? t\.ac_input_w \?\? 0\)\)\);/);
  assert.match(read('v2.js'), /grid = num\(t\.grid_w\) \?\? num\(t\.ac_input_w\)/);
});
