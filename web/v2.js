/* Jackery Monitor — V2 dashboard.
 *
 * Live readings arrive on the same /ws feed the classic view uses. The
 * plan, rates, laundry hold and activity come from /api/v2/overview, which
 * the server builds from the latest saved smart-charge decision.
 */
(function () {
  'use strict';

  const $ = (id) => document.getElementById(id);
  const SVG = 'http://www.w3.org/2000/svg';
  const OVERVIEW_MS = 30000;
  const HISTORY_MS = 60000;
  const TIER_NAME = { low: 'Off-peak', mid: 'Partial-peak', peak: 'Peak' };
  const PORTS = [['ac', 'AC outlets'], ['dc', 'DC'], ['usb', 'USB'], ['car', 'Car port']];

  let status = null;       // latest /ws payload
  let overview = null;     // latest /api/v2/overview
  let history6 = [];       // 6 h of samples for the battery chart
  let powerHours = 6;
  let powerRows = [];
  let attention = { review: null, lg: [], forecast: null };
  const pendingPorts = new Set();

  // ---------- small helpers ----------
  function el(tag, props, ...kids) {
    const node = document.createElement(tag);
    for (const [k, v] of Object.entries(props || {})) {
      if (k === 'class') node.className = v;
      else if (k === 'text') node.textContent = v;
      else node.setAttribute(k, v);
    }
    for (const kid of kids) if (kid != null) node.append(kid);
    return node;
  }
  function svgEl(tag, attrs, text) {
    const node = document.createElementNS(SVG, tag);
    for (const [k, v] of Object.entries(attrs || {})) node.setAttribute(k, v);
    if (text != null) node.textContent = text;
    return node;
  }
  const num = (v) => (typeof v === 'number' && isFinite(v) ? v : null);
  const pct = (v) => (num(v) == null ? '—' : Math.round(v) + '%');
  const watts = (v) => (num(v) == null ? '—' : Math.round(v).toLocaleString('en-US') + ' W');
  const usd = (v) => (num(v) == null ? '—' : '$' + v.toFixed(2));
  const tz = () => (overview ? overview.tz_offset_seconds : -new Date().getTimezoneOffset() * 60);
  function clock(ts, withMinutes) {
    const d = new Date((ts + tz()) * 1000);
    const h = d.getUTCHours(), m = d.getUTCMinutes();
    const base = (h % 12 || 12) + (m || withMinutes ? ':' + String(m).padStart(2, '0') : '');
    return base + (h < 12 ? ' AM' : ' PM');
  }
  async function getJson(path) {
    const r = await fetch(path);
    if (r.status === 401) { location.href = '/login'; throw new Error('signed out'); }
    if (!r.ok) throw new Error((await r.json().catch(() => ({}))).detail || 'HTTP ' + r.status);
    return r.json();
  }
  const deviceSn = () => status?.device?.device_sn || null;
  const snQuery = () => (deviceSn() ? '?device_sn=' + encodeURIComponent(deviceSn()) : '');

  // ---------- theme and navigation ----------
  function applyTheme(theme) {
    document.documentElement.dataset.theme = theme;
    const dark = theme === 'dark';
    $('theme-toggle').setAttribute('aria-pressed', String(dark));
    $('theme-toggle').textContent = dark ? 'Light mode' : 'Dark mode';
  }
  $('theme-toggle').addEventListener('click', () => {
    const next = document.documentElement.dataset.theme === 'dark' ? 'light' : 'dark';
    try { localStorage.setItem('jackery_theme', next); } catch (e) { /* private mode */ }
    applyTheme(next);
  });
  applyTheme(document.documentElement.dataset.theme || 'light');

  // Pages V2 has not rebuilt yet show the classic screens in a frame.
  const CLASSIC = {
    history: { tabs: 'energy,forecast', first: 'energy', title: 'History' },
    rules: { tabs: 'automation', first: 'automation', title: 'Rules & plugs' },
    settings: { tabs: 'settings,device,logs', first: 'settings', title: 'Settings' },
  };
  // Native pages register here (v2_history.js etc.); a registered page
  // replaces its framed classic screen.
  const pages = {};
  let framed = null;
  let current = null;
  function route() {
    const name = location.hash.slice(1);
    const page = name === 'charging' || pages[name] || CLASSIC[name] ? name : 'live';
    const classic = CLASSIC[page] && !pages[page];
    for (const node of document.querySelectorAll('main > [id^="page-"]')) {
      node.hidden = node.id !== (classic ? 'page-classic' : 'page-' + page);
    }
    if (classic && framed !== page) {
      framed = page;
      const c = CLASSIC[page];
      $('classic-frame').title = c.title;
      $('classic-frame').src = '/classic?embed=1&tabs=' + c.tabs + '#' + c.first;
    }
    for (const a of document.querySelectorAll('.nav-item[data-page]')) {
      if (a.dataset.page === page) a.setAttribute('aria-current', 'page');
      else a.removeAttribute('aria-current');
    }
    if (current !== page) window.scrollTo(0, 0);
    current = page;
    drawCharts();
    if (pages[page]) pages[page].show();
  }
  window.addEventListener('hashchange', route);

  // The power-flow picture has two arrangements: a wide one for a card in a
  // row of cards, and a tall one for the open-phone layout, where the card
  // fills one half of the screen from top to bottom.
  const FLOW = {
    wide: { box: '0 0 360 236', solar: [62, 56], grid: [62, 180], battery: [180, 118], home: [298, 118] },
    // Across the top of Live on a wide screen: the same picture, spread out.
    banner: { box: '0 0 760 236', solar: [70, 56], grid: [70, 180], battery: [380, 118], home: [690, 118] },
    tall: { box: '0 0 220 348', solar: [46, 60], grid: [174, 60], battery: [110, 172], home: [110, 284] },
  };
  let flowShape = 'wide';
  function flowLayout() {
    const root = document.documentElement;
    const rail = root.classList.contains('app-rail');
    const shape = rail && !root.classList.contains('fold-h') && window.matchMedia('(min-width: 761px)').matches ? 'tall'
      : !rail && window.matchMedia('(min-width: 1120px)').matches ? 'banner' : 'wide';
    if (shape === flowShape) return;
    flowShape = shape;
    const at = FLOW[shape], [bx, by] = at.battery, tall = shape === 'tall';
    const set = (id, attrs) => { for (const [k, v] of Object.entries(attrs)) $(id).setAttribute(k, v); };
    $('flow').setAttribute('viewBox', at.box);
    for (const name of ['solar', 'grid', 'home']) {
      const [x, y] = at[name];
      set('flow-node-' + name, { cx: x, cy: y });
      set('flow-icon-' + name, { transform: 'translate(' + (x - 12) + ' ' + (y - 12) + ')' });
      // Under the battery, the home's labels go below it, clear of the line.
      const below = tall && name === 'home';
      set('flow-name-' + name, { x, y: below ? y + 44 : y - 36 });
      set('now-' + name, { x, y: below ? y + 62 : y + 46 });
      set('flow-line-' + name, { x1: x, y1: y, x2: bx, y2: by });
      const d = name === 'home' ? 'M ' + bx + ' ' + by + ' L ' + x + ' ' + y : 'M ' + x + ' ' + y + ' L ' + bx + ' ' + by;
      $('flow-path-' + name).setAttribute('d', d);
    }
    set('flow-node-battery', { cx: bx, cy: by });
    // Between the two lines coming down from solar and grid there is no
    // room above the battery, so its name moves beside it.
    set('flow-name-battery', tall ? { x: bx - 50, y: by + 4, 'text-anchor': 'end' } : { x: bx, y: by - 50, 'text-anchor': 'middle' });
    set('flow-soc', { x: bx, y: by + 7 });
  }
  window.addEventListener('resize', flowLayout);
  flowLayout();

  // ---------- live readings ----------
  // What the battery gains or loses: what comes in on the left of the
  // picture less what the home takes on the right, from the figures as
  // shown, so the three always add up. While the grid charges this unit it
  // also carries the home, and the Grid figure includes that share; taking
  // the home's use from the battery's own input counted it twice.
  // (The unit's car port, when something is plugged into it, is a third
  // way in that the picture does not draw.)
  function batteryNet(solar, grid, home, input, car) {
    const inflow = solar == null && grid == null ? (input ?? 0)
      : Math.round(solar ?? 0) + Math.round(grid ?? 0) + Math.round(car ?? 0);
    return inflow - Math.round(home ?? 0);
  }

  // The power card's heading: live, or how old its numbers are. Pure
  // (tests/dashboard_stuck_data.test.js).
  function nowTitle(stuck, clock) {
    if (!stuck) return 'Right now';
    return stuck.last_real_ts ? 'Last real reading, ' + clock(stuck.last_real_ts, true) : 'Old reading';
  }

  // What the connection adds to "Needs attention", or null. Pure.
  function connectionNote(status) {
    if (!status || status.connection_status === 'connected') return null;
    if (status.data_stuck && status.data_stuck.cause === 'no_readings') {
      return ['alert', 'No live readings', (status.connection_error || '') +
        ' The levels, power and cost on this page are from before then. Automatic charging waits until readings are back.'];
    }
    if (status.data_stuck) return ['warn', 'Jackery’s cloud is stuck', (status.connection_error || '') +
      ' The levels, power and cost on this page are from before then. The app does not learn from readings of this time.'];
    return ['alert', 'Not connected to the Jackery', status.connection_error || 'Readings on this page may be out of date.'];
  }

  function renderStatus() {
    if (!status) return;
    const t = status.telemetry || {};
    const connected = status.connection_status === 'connected';
    $('conn-dot').classList.toggle('ok', connected);
    const stuck = status.data_stuck;
    $('conn-text').textContent = stuck ? 'Old data' : connected ? 'Connected' : (status.connection_status || 'Disconnected');
    $('now-title').textContent = nowTitle(stuck, clock);
    $('bat-title').textContent = !stuck ? 'Battery' : stuck.last_real_ts
      ? 'Battery at ' + clock(stuck.last_real_ts, true) : 'Battery, old reading';

    const soc = num(t.system_soc_pct) ?? num(t.battery_percent);
    const capacity = num(t.capacity_wh);
    $('bat-pct').textContent = pct(soc);
    $('bat-kwh').textContent = soc != null && capacity
      ? (soc / 100 * capacity / 1000).toFixed(1) + ' of ' + (capacity / 1000).toFixed(1) + ' kWh' : '';
    $('bat-fill').style.width = (soc ?? 0) + '%';

    const toFull = num(t.time_to_full_h), toEmpty = num(t.time_remaining_h);
    const hours = (h) => (h < 1 ? Math.round(h * 60) + ' min' : h.toFixed(1) + ' hours');
    $('bat-time').textContent = stuck ? '—' : toFull ? 'Full in ' + hours(toFull) : toEmpty ? 'Empty in ' + hours(toEmpty) : 'Holding steady';

    const solar = num(t.solar_input_w), grid = num(t.grid_w) ?? num(t.ac_input_w), home = num(t.output_power_w);
    $('now-solar').textContent = watts(solar);
    $('now-grid').textContent = watts(grid);
    $('now-home').textContent = watts(home);
    for (const [id, v] of [['now-solar', solar], ['now-grid', grid], ['now-home', home]]) {
      $(id).classList.toggle('zero', !v);
    }
    // Dots travel only on lines carrying power; more watts, faster dot.
    for (const [name, w] of [['solar', solar], ['grid', grid], ['home', home]]) {
      const on = (w ?? 0) > 5 && !stuck;      // nothing moves on old numbers
      $('flow-line-' + name).classList.toggle('on', on);
      const dot = $('flow-dot-' + name);
      dot.setAttribute('visibility', on ? 'visible' : 'hidden');
      if (on) dot.firstElementChild.setAttribute('dur', Math.max(0.7, 3.2 - w / 1200).toFixed(2) + 's');
    }
    $('flow-soc').textContent = pct(soc);
    // Today's solar and home energy ride on the live status, so they keep
    // counting between plan checks.
    const today = (status.energy || {}).today || {}, saved = (status.energy || {}).today_savings || {};
    const kwh = (wh) => (num(wh) == null ? '—' : (wh / 1000).toFixed(2) + ' kWh');
    // The unit sits beside the number in small type so the pair fits a narrow tile.
    $('solar-kwh').replaceChildren(...(num(today.solar_wh) == null ? ['—']
      : [(today.solar_wh / 1000).toFixed(2), el('i', { text: 'kWh' })]));
    $('solar-saved').textContent = num(saved.solar_value) == null ? '' : 'worth ' + usd(saved.solar_value) + ' at grid rates';
    $('home-kwh').textContent = kwh(today.output_wh);
    const net = batteryNet(solar, grid, home, num(t.input_power_w), num(t.car_input_w));
    const filling = net > 20 && !stuck, draining = net < -20 && !stuck;
    $('now-net').classList.toggle('filling', filling);
    $('now-net-text').textContent = stuck ? 'No live data, so charging can’t be seen here' : filling ? 'Battery filling' : draining ? 'Battery draining' : 'Battery holding steady';
    $('now-net-w').textContent = filling || draining ? (net > 0 ? '+' : '−') + watts(Math.abs(net)) : '';

    renderPacks(t);
    renderOutputs(t);
    renderDevices();
  }

  function renderPacks(t) {
    const packs = status.battery_packs || [];
    $('packs').hidden = !packs.length;
    if (!packs.length) return;
    const list = $('packs-list');
    list.replaceChildren(el('div', { class: 'row' }, el('span', { text: 'Main unit' }), el('b', { text: pct(t.main_soc_pct) })));
    packs.forEach((p, i) => list.append(
      el('div', { class: 'row' }, el('span', { text: 'Pack ' + (i + 1) }), el('b', { text: pct(p.rb) }))));
  }

  function renderOutputs(t) {
    const box = $('outputs');
    if (!box.childElementCount) {
      for (const [port, label] of PORTS) {
        const btn = el('button', { type: 'button', class: 'switch', role: 'switch', 'aria-label': label, 'data-port': port });
        btn.addEventListener('click', () => toggleOutput(port, label, btn));
        box.append(el('div', { class: 'row' }, el('span', { text: label }), btn));
      }
    }
    for (const btn of box.querySelectorAll('.switch')) {
      const port = btn.dataset.port;
      if (pendingPorts.has(port)) continue;
      btn.setAttribute('aria-checked', String(!!t[port + '_on']));
      btn.disabled = !!status.device?.read_only;
    }
  }

  async function toggleOutput(port, label, btn) {
    const on = btn.getAttribute('aria-checked') !== 'true';
    if (port === 'ac' && !on && !confirm('Turn AC outlets off? This cuts power to everything plugged into the Jackery.')) return;
    pendingPorts.add(port);
    btn.disabled = true;
    $('outputs-msg').textContent = 'Turning ' + label + (on ? ' on…' : ' off…');
    try {
      const r = await fetch('/api/set_output', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ port, on, device_sn: deviceSn() }),
      });
      if (!r.ok) throw new Error((await r.json().catch(() => ({}))).detail || 'HTTP ' + r.status);
      btn.setAttribute('aria-checked', String(on));
      $('outputs-msg').textContent = label + ' turned ' + (on ? 'on.' : 'off.');
    } catch (e) {
      $('outputs-msg').textContent = 'Could not change ' + label + ': ' + e.message;
    } finally {
      btn.disabled = false;
      // Let the device report the new state before telemetry overwrites the switch.
      setTimeout(() => pendingPorts.delete(port), 6000);
    }
  }

  function renderDevices() {
    const select = $('device');
    let devices = status.cloud?.devices || [];
    if (!devices.length && status.device) devices = [{ device_id: '', name: status.device.name }];
    const selected = String(status.cloud?.selected_device_id ?? '');
    if (select.childElementCount !== devices.length) {
      select.replaceChildren(...devices.map((d) => el('option', { value: String(d.device_id), text: d.name })));
    }
    if (document.activeElement !== select) select.value = selected;
  }
  $('device').addEventListener('change', async (e) => {
    await fetch('/api/view/select_device', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ device_id: e.target.value }),
    }).catch(() => {});
    location.reload();
  });

  // ---------- overview: headline, battery marks, cost, charging page ----------
  function renderOverview() {
    const o = overview;
    if (!o) return;
    const h = o.headline;
    $('hl-badge').className = 'badge ' + h.tone;
    $('hl-badge').textContent = { ok: 'On track', warn: 'Heads up', alert: 'Needs attention', info: 'Manual' }[h.tone] || '';
    $('hl-title').textContent = h.title;
    $('hl-detail').textContent = h.detail || '';
    $('clock').textContent = 'Plan checked at ' + (o.decided_at ? clock(o.decided_at, true) : '—');

    for (const [key, label] of [['reserve', 'Reserve'], ['target', 'Sunrise target']]) {
      const v = num(o.battery[key + '_pct']);
      $('bat-' + key).hidden = $('bat-' + key + '-label').hidden = v == null;
      if (v == null) continue;
      $('bat-' + key).style.left = $('bat-' + key + '-label').style.left = v + '%';
      $('bat-' + key + '-label').textContent = label + ' ' + Math.round(v) + '%';
    }

    $('bat-low').textContent = pct(o.plan.min_soc_pct);
    $('bat-sunrise').textContent = pct(o.plan.sunrise_soc_pct);
    if (o.plan.sunrise_ts) $('bat-sunrise-label').textContent = 'At sunrise, ' + clock(o.plan.sunrise_ts);
    // The two rows above already include the planned grid charge. Say so,
    // and show where the battery would be at sunrise without it.
    const planned = o.plan.minutes > 0 && num(o.plan.no_charge_sunrise_soc_pct) != null;
    const b0 = o.plan.blocks[0];
    $('bat-nocharge-row').hidden = !planned;
    if (planned) {
      $('bat-nocharge-label').textContent = o.plan.blocks.length === 1 && !o.plan.charging_now
        ? 'Without the ' + clock(b0.start) + ' – ' + clock(b0.end) + ' charge'
        : 'Without the planned charging';
      $('bat-nocharge').textContent = pct(o.plan.no_charge_sunrise_soc_pct);
    }

    const g = o.grid_today;
    $('cost-total').textContent = usd(g.cost);
    $('cost-kwh').textContent = g.kwh.toFixed(2) + ' kWh';
    $('cost-tiers').replaceChildren(...g.tiers.map((t) => el('div', { class: 'row' },
      el('span', { text: TIER_NAME[t.tier] + ', ' + usd(t.rate) }),
      el('b', { class: t.kwh ? '' : 'zero', text: t.kwh.toFixed(2) + ' kWh' }))));

    renderCharging(o);
    renderAttention();
    drawCharts();
  }

  // The charge check line: [tone, title, detail]. Pure
  // (tests/dashboard_full_charge.test.js).
  function verificationCheck(ver) {
    const v = ver && ver.status;
    if (v === 'not_charging') return ['alert', 'Plug is on but the battery is not charging', 'Check the charger cable and the garage plug.'];
    if (v === 'telemetry_unavailable') return ['warn', 'Charging can’t be confirmed right now', 'No new readings are arriving from the battery. Its own screen shows whether it is charging.'];
    if (v === 'charging') return ['ok', 'Charging confirmed', 'The battery is taking power while the plug is on.'];
    if (v === 'pending' && ver.waiting_on === 'weak_sunlight') return ['warn', 'Plug is on, waiting for the battery to start', 'In weak morning or evening light the battery can take a while to accept power. Nothing needs fixing.'];
    // During the charge to 100% the battery takes the sun first: 0 W from the grid is expected.
    if (v === 'solar') return ['ok', 'Plug is on, the sun is charging the battery', 'During the charge to 100% the battery takes the sun first, so the grid input reads 0 W for now. Nothing needs fixing.'];
    return ['ok', 'Charge check is ready', 'Each charge is confirmed by watching the battery take power.'];
  }

  // The hold line among the checks: [tone, title, detail]. Pure
  // (tests/dashboard_manual_hold.test.js). `l` is the overview's laundry
  // block. A hold by the "Hold charging now" switch is not laundry: no
  // appliance is running and nothing ends by itself.
  function laundryCheck(l, clock) {
    if (!l.enabled) return ['warn', 'Laundry hold is off', 'Charging is not paused while the washer or dryer runs.'];
    if (l.blocked && l.manual_hold) return ['warn', 'Grid charging on hold: "Hold charging now" is on', 'Charging stays off until you turn that off in Rules & plugs.'];
    if (l.blocked) return ['warn', 'Grid charging on hold for laundry', l.expected_finish_ts
      ? 'Charging is held while ' + l.names + ' runs, expected to finish around ' + clock(l.expected_finish_ts) + '.'
      : 'Charging is held while ' + l.names + ' runs.'];
    if (l.monitoring_degraded) return ['warn', 'Laundry status is uncertain', 'The washer or dryer is not reporting reliably.'];
    return ['ok', 'Laundry is clear', 'Charging is held whenever the washer or dryer runs.'];
  }

  // The "Next charge" card when it is the periodic full charge to 100%:
  // { title, note } or null. Pure (tests/dashboard_full_charge.test.js).
  function fullChargeNext(p, clock) {
    const fc = p.full_charge, next = p.blocks[0];
    if (!fc) return null;
    const note = 'One long charge to 100% so the packs balance; it stops when the battery is full.';
    if (fc.state === 'charging' && p.charging_now) {
      return { title: 'Charging to 100% now' + (p.charging_until_ts ? ', until about ' + clock(p.charging_until_ts) : ''), note };
    }
    if (fc.state === 'scheduled' && fc.starts_ts && next && next.start >= fc.starts_ts - 90) {
      return { title: 'Charging to 100% from ' + clock(fc.starts_ts), note };
    }
    return null;
  }

  function renderCharging(o) {
    const p = o.plan, next = p.blocks[0];
    $('charging-sub').textContent = o.mode === 'active'
      ? 'Automatic grid charging · plan checked at ' + clock(o.decided_at, true) : 'Automatic charging is off';
    if (p.charging_now) $('next-title').textContent = p.charging_until_ts ? 'Charging now, until ' + clock(p.charging_until_ts) : 'Charging now';
    else if (next) $('next-title').textContent = clock(next.start) + ' – ' + clock(next.end);
    else $('next-title').textContent = 'No grid charging planned';
    const more = p.blocks.length > 1 ? ' across ' + p.blocks.length + ' blocks' : '';
    $('next-detail').textContent = p.minutes
      ? (p.minutes / 60).toFixed(1) + ' hours planned' + more + '. About ' + p.est_kwh + ' kWh, about ' + usd(p.est_cost) + '.'
      : '';
    const full = fullChargeNext(p, clock);
    if (full) {
      $('next-title').textContent = full.title;
      $('next-detail').textContent = full.note + ($('next-detail').textContent ? ' ' + $('next-detail').textContent : '');
    }
    $('stat-now').textContent = pct(o.battery.soc_pct);
    // The card reads as before and after: how low the battery would get
    // without this charge, and where the charge leaves it at sunrise.
    $('stat-low').textContent = pct(p.no_charge_min_soc_pct ?? p.min_soc_pct);
    $('stat-sunrise').textContent = pct(p.sunrise_soc_pct);

    const checks = [laundryCheck(o.laundry, clock)];
    checks.push(verificationCheck(o.verification));
    const reserve = num(o.battery.reserve_pct), low = num(p.min_soc_pct);
    // Same test as the headline: the reserve is only at risk when the
    // projected low falls below it. A plan that merely misses the sunrise
    // target is a lesser warning, not a reserve problem.
    const belowReserve = low != null && reserve != null && low < reserve;
    const sunrise = num(p.sunrise_soc_pct), target = num(o.battery.target_pct);
    if (p.feasible === false && belowReserve) checks.push(['alert', 'Reserve at risk',
      'The battery is projected to fall to ' + pct(low) + ', below the ' + pct(reserve) + ' reserve.']);
    else if (p.feasible === false) checks.push(['warn', 'Sunrise target will be missed',
      (sunrise != null && target != null
        ? 'The plan reaches ' + sunrise.toFixed(1) + '% by sunrise, short of the ' + pct(target) + ' target.'
        : 'The plan cannot reach the sunrise target.')
      + (low != null && reserve != null ? ' The projected low of ' + pct(low) + ' stays above the ' + pct(reserve) + ' reserve.' : '')]);
    else if (low != null && reserve != null) checks.push(['ok', 'Reserve is safe',
      'The projected low of ' + pct(low) + ' stays above the ' + pct(reserve) + ' reserve.']);
    $('protections').replaceChildren(...checks.map(([tone, title, text]) => el('div', { class: 'check ' + tone },
      el('i', { 'aria-hidden': 'true', text: tone === 'ok' ? '✓' : '!' }),
      el('div', {}, el('b', { text: title }), el('span', { text: text })))));

    renderStrip(o);

    $('activity').replaceChildren(...(o.activity.length ? o.activity.map((e) => el('div', { class: 'event' },
      el('time', { text: clock(e.ts, true) }),
      el('div', {}, el('b', { text: e.title }), el('span', { text: e.detail }))))
      : [el('p', { class: 'muted', text: 'Nothing changed in the last 24 hours.' })]));

    const c = o.config;
    const rows = [
      ['Battery level wanted at sunrise', pct(c.target_sunrise_soc_pct)],
      ['Never go below', pct(c.reserve_soc_pct)],
      ['Charger plug', c.kasa_device_host || 'Not set'],
      ['Circuit limit', watts(c.ac_supply_limit_w)],
      ...(num(c.measured_supply_w) != null ? [['Measured from the outlet while charging', watts(c.measured_supply_w)]] : []),
      ['Hold charging during laundry', c.lg_interlock_enabled ? 'On' : 'Off'],
      ['Measured charging power', watts(c.max_charge_w)],
    ];
    $('settings-list').replaceChildren(...rows.map(([k, val]) =>
      el('div', { class: 'row' }, el('span', { text: k }), el('b', { text: val }))));
  }

  function renderStrip(o) {
    const start = o.now, end = o.now + 24 * 3600, span = end - start;
    const segs = o.rates.map((s) => ({ ...s, start: Math.max(s.start, start), end: Math.min(s.end, end) }))
      .filter((s) => s.end > s.start);
    $('strip').replaceChildren(...segs.map((s) => {
      const d = el('div', { class: s.tier, text: (s.end - s.start) / span > 0.12 ? TIER_NAME[s.tier] + ' ' + usd(s.rate) : usd(s.rate) });
      d.style.flex = String(s.end - s.start);
      return d;
    }));
    $('strip-charge').replaceChildren(...o.plan.blocks.filter((b) => b.start < end).map((b) => {
      const d = el('div', { title: 'Charging ' + clock(b.start) + ' – ' + clock(b.end) });
      d.style.left = (Math.max(b.start, start) - start) / span * 100 + '%';
      d.style.width = (Math.min(b.end, end) - Math.max(b.start, start)) / span * 100 + '%';
      return d;
    }));
    const ticks = [start];
    for (let t = Math.ceil(start / 21600) * 21600 - (tz() % 21600); t < end; t += 21600) {
      if (t - start > 5400 && end - t > 5400) ticks.push(t);
    }
    ticks.push(end);
    $('strip-axis').replaceChildren(...ticks.map((t) => {
      const s = el('span', { text: clock(t) });
      s.style.left = (t - start) / span * 100 + '%';
      return s;
    }));
  }

  function renderAttention() {
    const notes = [];
    const connection = connectionNote(status);
    if (connection) notes.push(connection);
    if (overview && overview.plan.feasible === false) {
      for (const w of overview.plan.warnings) notes.push(['alert', 'Charging plan', w]);
    }
    for (const w of attention.lg) notes.push(['warn', 'Laundry monitoring', w]);
    if (attention.forecast && attention.forecast.status === 'drifting') {
      notes.push(['warn', 'Forecast running too ' + attention.forecast.direction, attention.forecast.message]);
    }
    const r = attention.review;
    if (r && (r.status === 'error' || r.status === 'failed')) {
      notes.push(['warn', 'The AI review could not run', (r.error || r.message || 'It failed the last time it ran.') +
        ' You can change the AI provider under Settings.']);
    }
    $('attention').replaceChildren(...(notes.length
      ? notes.map(([tone, title, text]) => el('div', { class: 'note ' + tone }, el('b', { text: title }), el('span', { text: text })))
      : [el('p', { class: 'muted', text: 'Nothing needs your attention.' })]));
  }

  // ---------- charts ----------
  function frame(svg, x0, x1, yMax, yLabel) {
    svg.replaceChildren();
    const W = svg.clientWidth || 800, H = 260;
    svg.setAttribute('viewBox', '0 0 ' + W + ' ' + H);
    const box = { l: 56, r: W - 12, t: 12, b: H - 44 };
    const X = (ts) => box.l + (ts - x0) / (x1 - x0) * (box.r - box.l);
    const Y = (v) => box.b - v / yMax * (box.b - box.t);
    return { svg, W, H, box, X, Y, yMax, yLabel, x0, x1 };
  }
  function axes(f, stepH) {
    for (let i = 0; i <= 4; i++) {
      const v = f.yMax * i / 4;
      f.svg.append(svgEl('line', { class: i ? 'gridline' : 'axis', x1: f.box.l, x2: f.box.r, y1: f.Y(v), y2: f.Y(v) }));
      f.svg.append(svgEl('text', { x: f.box.l - 8, y: f.Y(v) + 4, 'text-anchor': 'end' }, f.yLabel(v)));
    }
    if (!stepH) return;            // caller draws its own x labels
    const step = stepH * 3600 * (f.W < 520 ? 2 : 1);
    const offset = tz() % step;
    for (let t = Math.ceil((f.x0 + offset) / step) * step - offset; t <= f.x1; t += step) {
      f.svg.append(xLabel(f, f.X(t), clock(t)));
    }
  }
  // A label under the x axis, kept inside the chart at either end.
  function xLabel(f, x, text, cls) {
    const anchor = x > f.box.r - 26 ? 'end' : x < f.box.l + 26 ? 'start' : 'middle';
    return svgEl('text', { class: cls || '', x: anchor === 'end' ? Math.min(x + 12, f.W - 2) : x, y: f.H - 8, 'text-anchor': anchor }, text);
  }
  // Smallest axis top that covers `peak` and splits into four round steps.
  function niceMax(peak) {
    for (let scale = 0.01; scale < 1e7; scale *= 10) {
      for (const step of [1, 2, 2.5, 5]) if (step * scale * 4 >= peak) return step * scale * 4;
    }
    return peak;
  }
  const path = (f, rows, key) => rows.filter((r) => num(r[key]) != null)
    .map((r) => f.X(r.ts).toFixed(1) + ',' + f.Y(Math.min(r[key], f.yMax)).toFixed(1)).join(' ');

  const nearest = (rows, ts) => rows.reduce((best, r) => (!best || Math.abs(r.ts - ts) < Math.abs(best.ts - ts) ? r : best), null);
  // Point at a chart (mouse or finger) to read the values at that time.
  // `lookup(x)` gets the chart's x value under the pointer and returns
  // { ts, lines, y?, x?, title? } or null; `x` and `title` are for charts whose
  // x axis is not a time of day. The chart is redrawn on
  // every refresh, so the listeners are attached once per svg and always call
  // the lookup of the latest drawing.
  function hover(f, lookup) {
    const svg = f.svg;
    const show = (ev) => {
      const h = svg._hover;
      svg.querySelector('.tip')?.remove();
      if (!h || !ev) return;
      const rect = svg.getBoundingClientRect();
      const x = (ev.clientX - rect.left) * h.f.W / rect.width;
      if (x < h.f.box.l || x > h.f.box.r) return;
      const hit = h.lookup(h.f.x0 + (x - h.f.box.l) / (h.f.box.r - h.f.box.l) * (h.f.x1 - h.f.x0));
      if (!hit) return;
      const lines = [hit.title ?? clock(hit.ts, true), ...hit.lines];
      const px = h.f.X(hit.x ?? hit.ts), w = Math.max(...lines.map((s) => s.length)) * 7 + 20, ht = lines.length * 18 + 10;
      const left = px + 10 + w > h.f.box.r ? px - 10 - w : px + 10;
      const g = svgEl('g', { class: 'tip' },
        svgEl('line', { x1: px, x2: px, y1: h.f.box.t, y2: h.f.box.b }));
      if (hit.y != null) g.append(svgEl('circle', { cx: px, cy: hit.y, r: 4 }));
      g.append(svgEl('rect', { x: left, y: h.f.box.t + 4, width: w, height: ht, rx: 6 }));
      lines.forEach((s, i) => g.append(svgEl('text', { class: i ? '' : 'when', x: left + 10, y: h.f.box.t + 22 + i * 18 }, s)));
      svg.append(g);
    };
    if (!svg._hover) {
      svg.addEventListener('pointermove', show);
      svg.addEventListener('pointerdown', show);
      svg.addEventListener('pointerleave', () => show(null));
    }
    svg._hover = { f, lookup };
  }

  function drawBattery() {
    const svg = $('chart-battery');
    if (!overview || !svg.clientWidth) return;
    const o = overview, now = o.now;
    const f = frame(svg, now - 6 * 3600, now + 18 * 3600, 100, (v) => v + '%');
    for (const s of o.rates) {
      if (s.tier === 'low' || s.end <= f.x0 || s.start >= f.x1) continue;
      const a = f.X(Math.max(s.start, f.x0)), b = f.X(Math.min(s.end, f.x1));
      svg.append(svgEl('rect', { class: 'band-' + s.tier, x: a, y: f.box.t, width: b - a, height: f.box.b - f.box.t }));
    }
    axes(f, 3);
    for (const [key, label] of [['target', 'Sunrise target'], ['reserve', 'Reserve']]) {
      const v = num(o.battery[key + '_pct']);
      if (v == null) continue;
      svg.append(svgEl('line', { class: 'ref', x1: f.box.l, x2: f.box.r, y1: f.Y(v), y2: f.Y(v) }));
      svg.append(svgEl('text', { x: f.box.l + 6, y: f.Y(v) - 5 }, label + ' ' + Math.round(v) + '%'));
    }
    // Grid charging: measured (past samples with AC input) and planned blocks.
    const bars = o.plan.blocks.map((b) => [Math.max(b.start, now), b.end]);
    let run = null;
    for (const r of history6) {
      if ((r.ac_input_w || 0) > 50) run = run ? [run[0], r.ts] : [r.ts, r.ts];
      else if (run) { bars.push(run); run = null; }
    }
    if (run) bars.push(run);
    for (const [a, b] of bars) {
      const xa = f.X(Math.max(a, f.x0)), xb = f.X(Math.min(b, f.x1));
      if (xb > xa) svg.append(svgEl('rect', { class: 'charge', x: xa, y: f.box.b + 4, width: Math.max(2, xb - xa), height: 10, rx: 3 }));
    }
    // Whole-system level (main unit plus packs), the same number as "Now".
    const measured = history6.filter((r) => r.ts <= now)
      .map((r) => ({ ts: r.ts, soc: num(r.system_soc) ?? num(r.battery_pct), ac: r.ac_input_w || 0 }));
    svg.append(svgEl('polyline', { class: 'measured', points: path(f, measured, 'soc') }));
    const proj = o.projection.filter((p) => p.ts <= f.x1);
    svg.append(svgEl('polyline', { class: 'forecast', points: path(f, proj, 'soc') }));
    const soc = num(o.battery.soc_pct);
    svg.append(svgEl('line', { class: 'now-line', x1: f.X(now), x2: f.X(now), y1: f.box.t, y2: f.box.b }));
    if (soc != null) {
      svg.append(svgEl('circle', { class: 'now-dot', cx: f.X(now), cy: f.Y(soc), r: 5 }));
      svg.append(svgEl('text', { class: 'lbl', x: f.X(now) + 8, y: f.Y(soc) - 10 }, 'Now ' + Math.round(soc) + '%'));
    }
    const sunrise = o.plan.sunrise_ts;
    if (sunrise && sunrise < f.x1 && num(o.plan.sunrise_soc_pct) != null) {
      const nearEdge = f.X(sunrise) > f.box.r - 50;
      svg.append(svgEl('circle', { class: 'now-dot', cx: f.X(sunrise), cy: f.Y(o.plan.sunrise_soc_pct), r: 4 }));
      svg.append(svgEl('text', { class: 'lbl', x: f.X(sunrise) - (nearEdge ? 8 : 0), y: f.Y(o.plan.sunrise_soc_pct) - 12, 'text-anchor': nearEdge ? 'end' : 'middle' },
        'Sunrise ' + Math.round(o.plan.sunrise_soc_pct) + '%'));
    }
    hover(f, (ts) => {
      if (ts <= now) {
        const r = nearest(measured.filter((m) => m.soc != null), ts);
        if (!r) return null;
        const lines = ['Measured ' + Math.round(r.soc) + '%'];
        if (r.ac > 50) lines.push('Grid charging ' + watts(r.ac));
        return { ts: r.ts, y: f.Y(r.soc), lines };
      }
      const i = proj.findIndex((p) => p.ts >= ts);
      if (i < 1) return null;
      const a = proj[i - 1], b = proj[i];
      const soc = a.soc + (b.soc - a.soc) * (ts - a.ts) / (b.ts - a.ts);
      const lines = ['Forecast ' + Math.round(soc) + '%'];
      if (o.plan.blocks.some((k) => k.start <= ts && ts < k.end)) lines.push('Grid charging planned');
      return { ts, y: f.Y(soc), lines };
    });
  }

  function drawPower() {
    const svg = $('chart-power');
    if (!svg.clientWidth) return;
    if (!powerRows.length) {
      svg.replaceChildren(svgEl('text', { class: 'empty', x: '50%', y: '50%', 'text-anchor': 'middle' }, 'No readings in this range yet.'));
      return;
    }
    // Grid is everything bought: battery charging plus home use the grid carries meanwhile.
    const gridW = (r) => r.grid_w ?? r.ac_input_w ?? 0;
    const peak = Math.max(500, ...powerRows.map((r) => Math.max(r.solar_w || 0, gridW(r), r.output_w || 0)));
    const yMax = niceMax(peak);
    const x1 = powerRows[powerRows.length - 1].ts;
    const f = frame(svg, x1 - powerHours * 3600, x1, yMax, (v) => (v >= 1000 ? (v / 1000) + ' kW' : v + ' W'));
    axes(f, powerHours === 1 ? 0.25 : powerHours === 6 ? 1 : 4);
    svg.append(svgEl('polyline', { class: 's-home', points: path(f, powerRows, 'output_w') }));
    svg.append(svgEl('polyline', { class: 's-grid', points: path(f, powerRows.map((r) => ({ ts: r.ts, w: gridW(r) })), 'w') }));
    svg.append(svgEl('polyline', { class: 's-solar', points: path(f, powerRows, 'solar_w') }));
    hover(f, (ts) => {
      const r = nearest(powerRows, ts);
      return r && { ts: r.ts, lines: ['Solar ' + watts(r.solar_w || 0), 'Grid ' + watts(gridW(r)), 'Home ' + watts(r.output_w || 0)] };
    });
  }
  function drawCharts() { drawBattery(); drawPower(); if (pages[current]?.draw) pages[current].draw(); }
  let resizeTimer = null;
  window.addEventListener('resize', () => { clearTimeout(resizeTimer); resizeTimer = setTimeout(drawCharts, 150); });

  for (const btn of document.querySelectorAll('.seg button[data-hours]')) {
    btn.addEventListener('click', () => {
      powerHours = Number(btn.dataset.hours);
      for (const b of document.querySelectorAll('.seg button[data-hours]')) b.setAttribute('aria-pressed', String(b === btn));
      loadHistory();
    });
  }

  // ---------- loading ----------
  // A page left open across a deploy would keep running old code against a
  // new server. Reload when the server reports a different build, unless the
  // user is in the middle of typing; then offer it instead.
  const BUILD = document.querySelector('meta[name="ui-build"]')?.content || '';
  const typing = () => /^(INPUT|SELECT|TEXTAREA)$/.test(document.activeElement?.tagName || '');
  function checkBuild(serverBuild) {
    if (!serverBuild || !BUILD || BUILD === '__UI_BUILD__' || serverBuild === BUILD) return;
    // Reload at most once per build, so a cache that keeps handing back the
    // old shell cannot trap the page in a reload loop.
    let tried = null;
    try { tried = sessionStorage.getItem('jackery_reloaded_for'); } catch (e) { /* private mode */ }
    if (typing() || tried === serverBuild) { $('update-bar').hidden = false; return; }
    try { sessionStorage.setItem('jackery_reloaded_for', serverBuild); } catch (e) { $('update-bar').hidden = false; return; }
    location.reload();
  }
  $('update-now').addEventListener('click', () => location.reload());

  async function loadOverview() {
    if (!deviceSn()) return;
    try {
      overview = await getJson('/api/v2/overview' + snQuery());
      checkBuild(overview.ui_build);
      renderOverview();
    } catch (e) {
      $('hl-badge').className = 'badge warn';
      $('hl-badge').textContent = 'Unavailable';
      $('hl-title').textContent = 'The charging plan is not available.';
      $('hl-detail').textContent = e.message;
      signIn.check();           // the live connection can outlast the sign-in
    }
    getJson('/api/algorithm/review_status' + snQuery()).then((r) => { attention.review = r; renderAttention(); }).catch(() => {});
    getJson('/api/forecast/health' + snQuery()).then((r) => { attention.forecast = r; renderAttention(); }).catch(() => {});
    getJson('/api/lg_thinq/status').then((r) => { attention.lg = r.protection_enabled ? r.warnings || [] : []; renderAttention(); }).catch(() => {});
  }
  async function loadHistory() {
    if (!deviceSn()) return;
    const sn = '&device_sn=' + encodeURIComponent(deviceSn());
    try {
      history6 = (await getJson('/api/energy/history?hours=6' + sn)).history || [];
      powerRows = powerHours === 6 ? history6 : (await getJson('/api/energy/history?hours=' + powerHours + sn)).history || [];
      drawCharts();
    } catch (e) { /* keep the last drawing */ }
  }

  function applyStatus(data) {
    const firstDevice = !deviceSn();
    const previous = deviceSn();
    status = data;
    renderStatus();
    renderAttention();
    if (firstDevice || previous !== deviceSn()) {
      loadOverview(); loadHistory();
      if (pages[current]) pages[current].show(true);
    }
  }
  // Away from home the page sits behind Cloudflare's sign-in, which runs out
  // while the page stays open. From then on every request is answered with a
  // redirect to a sign-in page on another site. The page's own requests and
  // its live connection cannot follow that, so they fail until the page is
  // loaded again, which does reach the sign-in (the iPhone app opens its own
  // for it). `redirect: 'manual'` tells this apart from a lost network or a
  // restarting monitor, where a reload would only lose the page.
  function signInWatch({ request, visible, busy, reload, now, kept }) {
    const AGAIN_MS = 60000;
    // Kept across the reload: were the page ever to load again without a
    // sign-in, it must not go round in circles.
    let askedAt = kept.read();
    if (askedAt !== null && !(now() - askedAt < AGAIN_MS)) askedAt = null;
    async function check() {
      if (askedAt !== null || !visible() || busy()) return;
      let answer;
      try { answer = await request('/api/auth/me', { redirect: 'manual', cache: 'no-store' }); } catch (e) { return; }
      if (answer.type !== 'opaqueredirect' || askedAt !== null || !visible() || busy()) return;
      askedAt = now();
      kept.write(askedAt);
      reload();
    }
    return {
      check,
      connected() { askedAt = null; kept.write(null); },
      // A sign-in that was cancelled is asked for again the next time the
      // page is opened, not over and over while it stays on screen.
      shown() {
        if (askedAt !== null && now() - askedAt > AGAIN_MS) askedAt = null;
        return check();
      },
    };
  }
  // On screen for a second first: the page wakes before the iPhone app is in
  // front, and iOS refuses a sign-in sheet asked for that early.
  const SETTLE_MS = 1000;
  let shownAt = -Infinity;
  const signIn = signInWatch({
    request: (url, options) => fetch(url, options),
    visible: () => document.visibilityState === 'visible' && Date.now() - shownAt >= SETTLE_MS,
    // Writing something. A tick box or menu keeps the focus after it is used,
    // with nothing left to lose.
    busy: () => {
      const field = document.activeElement;
      return field?.tagName === 'TEXTAREA' || (field?.tagName === 'INPUT' && !/^(checkbox|radio|button|submit)$/.test(field.type));
    },
    reload: () => location.reload(),
    now: () => Date.now(),
    kept: {
      read() { try { return Number(sessionStorage.getItem('jackery_sign_in_asked')) || null; } catch (e) { return null; } },
      write(at) {
        try {
          if (at === null) sessionStorage.removeItem('jackery_sign_in_asked');
          else sessionStorage.setItem('jackery_sign_in_asked', String(at));
        } catch (e) { /* private mode */ }
      },
    },
  });
  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState !== 'visible') return;
    shownAt = Date.now();
    setTimeout(() => signIn.shown(), SETTLE_MS + 50);
  });

  function connect() {
    const ws = new WebSocket((location.protocol === 'https:' ? 'wss://' : 'ws://') + location.host + '/ws');
    ws.onmessage = (ev) => {
      let msg;
      try { msg = JSON.parse(ev.data); } catch (e) { return; }
      if (msg.type === 'snapshot' || msg.type === 'telemetry' || msg.type === 'status') applyStatus(msg.data);
    };
    ws.onopen = () => signIn.connected();
    ws.onclose = () => {
      $('conn-dot').classList.remove('ok');
      $('conn-text').textContent = 'Reconnecting…';
      signIn.check();
      setTimeout(connect, 3000);
    };
  }

  // Shared with the per-page scripts loaded after this one.
  window.V2 = {
    $, el, svgEl, num, pct, watts, usd, clock, tz, getJson, deviceSn, frame, axes, path, niceMax, xLabel, hover, nearest,
    status: () => status,
    register(name, page) { pages[name] = page; if (location.hash.slice(1) === name) route(); },
  };

  route();
  getJson('/api/status').then(applyStatus).catch(() => {});
  connect();
  setInterval(loadOverview, OVERVIEW_MS);
  setInterval(loadHistory, HISTORY_MS);
  if ('serviceWorker' in navigator) navigator.serviceWorker.register('/sw.js').catch(() => {});
})();
