"""Periodic full charge: take the battery to 100% now and then so the packs balance.

The BMS balances the expansion packs only at a genuine full charge. With
`full_charge_enabled` set, the battery must reach 100% at least every
`full_charge_every_months` calendar months. Solar does it when the
forecast says it can; otherwise the grid does it in one continuous run,
timed to end around the next sunrise. Car charging from excess solar is held
off while a full charge is due or running (server.py `_balance_due_for`); with
the setting on, that replaces the excess-solar controller's own balance rule.
In test mode it only works out what it would do.

Everything here is a pure function of its inputs except the small state file
at the end (the run in progress and the last failed attempt), so the server,
the tests and the closed-loop harness share one definition of "full", "due"
and "what to do now".
"""

from __future__ import annotations

import bisect
import calendar
import json
import logging
import math
import os
import threading
from collections.abc import Callable, Iterable, Sequence
from datetime import datetime, timedelta, timezone, tzinfo
from itertools import pairwise
from typing import Any

log = logging.getLogger("full_charge")

DEFAULT_EVERY_MONTHS = 3
MIN_EVERY_MONTHS, MAX_EVERY_MONTHS = 1, 12

# "Full" is measured, not modelled. The main unit's SOC is a whole percent and
# the packs report whole percents too; main and all five packs read a clean
# 100 on 2026-10-16, so 100 means 100 (no rounding up from 99.5).
FULL_PCT = 100.0
# A pack counts for a moment if it reported within this many seconds of it.
# Pack snapshots are stored at most every five minutes, so this spans two.
PACK_WINDOW_S = 600
# Main alone is not "full": on 2026-12-03 main read 99% while the packs read
# 78/89/99/85/80. So every pack seen in the day before a moment needs a fresh
# reading at it, and a device that had packs in the week before needs at
# least one: a gap in pack data never leaves main to decide on its own.
PACK_EXPECT_S = 24 * 3600
PACK_MEMORY_S = 7 * 86400
# The BMS has finished when, with grid charging on, main and every pack are
# at 99% or more and the unit has taken under 50 W in all (grid and sun) for
# 20 minutes, after it took real charging power (BMS_DRAW_W) earlier in the
# same stretch of grid charging: a charger slow to start (plug on, AC 0 for
# up to 70 minutes, seen live) has not finished anything.
BMS_DONE_PCT = 99.0
BMS_DONE_W = 50.0
BMS_DONE_S = 20 * 60
BMS_DRAW_W = 200.0
# Pack readings are stored about every five minutes; none for this long
# while a run charges means the packs went quiet, and 100% cannot be
# confirmed (see decide's `packs_quiet_since`).
PACK_QUIET_S = 30 * 60
# Grid charging counts as on for this long after each executed ON command
# (the planner repeats it every tick, at most five minutes apart, while a
# charge runs), and until the next OFF decision. Ticks that stop, or a plug
# switched off by the laundry interlock without a decision, end it.
GRID_ON_FRESH_S = 900
# Full moments closer together than this belong to one full charge.
EPISODE_GAP_S = 6 * 3600
# How far back the last full charge is looked for: the longest interval plus a month.
LOOKBACK_DAYS = 400

# Solar first: wait for the sun when the no-grid forecast reaches 100%
# within this long.
SOLAR_HORIZON_S = 36 * 3600
FORECAST_FULL_PCT = 99.95       # forecast SOC is rounded to 0.1

# Time for the BMS to finish the last few percent on top of the steady
# charging rate. Stated constant until a past grid full charge measures it
# (top_off_allowance_h). The forecaster climbs straight to 100% with no
# slowdown, so solar first also wants the forecast to stay at 100% this long.
TOP_OFF_ALLOWANCE_H = 3.0
TOP_OFF_FROM_PCT = 95.0
MAX_TOP_OFF_ALLOWANCE_H = 8.0

# Safety bound on one grid run, and the wait before the next attempt. Time
# on a laundry or manual hold does not count, and the bound grows by 1.5x
# what a hold drained (and by nothing else). A run gets at least
# RUN_SPARE_H beyond its estimate: on 2026-10-16 the packs reached 100% one
# after another over about 6 h, which a run from 97% (estimate about 3.4 h)
# would not get from 1.5x alone.
MAX_RUN_S = 36 * 3600
RUN_OVERRUN_FACTOR = 1.5
RUN_SPARE_H = 8.0
RETRY_AFTER_S = 7 * 86400

# A plan older than this no longer says where the full charge stands.
PLAN_FRESH_S = 15 * 60
# With no grid run possible (grid charging off, test mode, no plug), the car
# is held at most this many days of each due period unless the excess-solar
# settings give their own `balance_max_window_days`.
NO_GRID_CAR_HOLD_DAYS = 7

STATES = ("idle", "waiting_for_sun", "scheduled", "charging", "could_not_finish")


# ---------- "full" ----------
def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) else None


class _Packs:
    """Pack readings indexed by time for "what did each pack say around t"."""

    def __init__(self, packs: Iterable[tuple[float, str, float | None]]):
        rows = sorted((float(ts), str(sn), _number(soc)) for ts, sn, soc in packs
                      if _number(ts) is not None and sn)
        self.rows = rows
        self.times = [row[0] for row in rows]
        self.seen: dict[str, list[float]] = {}
        for stamp, sn, _soc in rows:
            self.seen.setdefault(sn, []).append(stamp)

    def _between(self, start: float, end: float):
        return self.rows[bisect.bisect_left(self.times, start):bisect.bisect_right(self.times, end)]

    def at(self, ts: float) -> tuple[bool, list[float]]:
        """(the device has packs at ts, a reading per pack that must be full).

        Each pack gives its reading nearest ts within PACK_WINDOW_S. A pack
        seen in the PACK_EXPECT_S before ts with no reading that close gives
        -1 (not full), and so does a reading with no SOC. The device has
        packs when any pack reported in the PACK_MEMORY_S before ts."""
        nearest: dict[str, tuple[float, float]] = {}
        for stamp, sn, soc in self._between(ts - PACK_WINDOW_S, ts + PACK_WINDOW_S):
            gap = abs(stamp - ts)
            if sn not in nearest or gap < nearest[sn][0]:
                nearest[sn] = (gap, -1.0 if soc is None else soc)
        known = False
        socs: list[float] = []
        for sn, stamps in self.seen.items():
            i = bisect.bisect_right(stamps, ts + PACK_WINDOW_S) - 1
            if i < 0:
                continue
            known = known or stamps[i] >= ts - PACK_MEMORY_S
            if sn in nearest:
                socs.append(nearest[sn][1])
            elif stamps[i] >= ts - PACK_EXPECT_S:
                socs.append(-1.0)       # expected, but no fresh reading
        return known, socs


def _packs_at_least(known: bool, socs: list[float], level: float) -> bool:
    if not known:
        return True                     # a unit without packs: main alone decides
    return bool(socs) and min(socs) >= level - 1e-9


def grid_on_spans(commands: Iterable[tuple[float, str]],
                  fresh_s: float = GRID_ON_FRESH_S) -> list[tuple[float, float]]:
    """(start, end) spans in which grid charging was on, from (decided_at,
    action) rows: executed ON commands and OFF decisions. Each ON keeps it on
    for `fresh_s` (the next tick repeats it) unless an OFF comes first."""
    spans: list[tuple[float, float]] = []
    span_start: float | None = None
    last_on = 0.0
    for decided_at, action in sorted(set(commands)):
        if span_start is not None and decided_at > last_on + fresh_s:
            spans.append((span_start, last_on + fresh_s))
            span_start = None
        if action == "on":
            span_start = decided_at if span_start is None else span_start
            last_on = decided_at
        elif action == "off" and span_start is not None:
            spans.append((span_start, decided_at))
            span_start = None
    if span_start is not None:
        spans.append((span_start, last_on + fresh_s))
    return [(float(start), float(end)) for start, end in spans]


def full_moments(minutes: Sequence[tuple[float, float | None, float | None]],
                 packs: Iterable[tuple[float, str, float | None]],
                 grid_on: Sequence[tuple[float, float]] = ()) -> list[int]:
    """Minute timestamps at which the battery counts as full, ascending.

    `minutes` are (bucket_ts, main_pct, input_w) rows, where input_w is all
    the unit takes in (grid and sun), `packs` are (ts, pack_sn, soc_pct) rows
    (with each pack's last reading before the stretch, see _Packs.at) and
    `grid_on` the (start, end) spans in which grid charging was on. A minute
    is full when main and every pack read 100%, or when it ends BMS_DONE_S
    of grid charging in which main and every pack stayed at 99% or more
    while the unit took under 50 W, after it took BMS_DRAW_W or more in an
    earlier minute of the same grid-charging span.
    """
    index = _Packs(packs)
    spans = sorted((float(a), float(b)) for a, b in grid_on)
    starts = [a for a, _ in spans]

    def span_of(ts: float) -> int | None:
        i = bisect.bisect_right(starts, ts) - 1
        return i if i >= 0 and spans[i][0] <= ts < spans[i][1] else None

    found: list[int] = []
    run_from: float | None = None
    previous: float | None = None
    drew_in: int | None = None          # the grid-charging span in which the charger last drew power
    for row in sorted(minutes, key=lambda r: r[0]):
        ts, main, input_w = float(row[0]), _number(row[1]), _number(row[2])
        if main is None:
            run_from = previous = None
            continue
        span = span_of(ts)
        if span is not None and input_w is not None and input_w >= BMS_DRAW_W:
            drew_in = span
        known, socs = index.at(ts)
        full = main >= FULL_PCT - 1e-9 and _packs_at_least(known, socs, FULL_PCT)
        bms = (main >= BMS_DONE_PCT and input_w is not None and input_w < BMS_DONE_W
               and span is not None and drew_in == span and _packs_at_least(known, socs, BMS_DONE_PCT))
        if bms and (run_from is None or previous is None or ts - previous > 60):
            run_from = ts
        elif not bms:
            run_from = None
        previous = ts
        if full or (run_from is not None and ts - run_from >= BMS_DONE_S - 60):
            found.append(int(ts))
    return found


def open_draw_ts(minutes: Sequence[tuple[float, float | None, float | None]],
                 grid_on: Sequence[tuple[float, float]], until: float) -> float | None:
    """The latest minute in which the charger took BMS_DRAW_W or more inside
    the grid-charging span still on at `until`; None when grid charging is
    not on then, or has not drawn that much in this span.

    A history scan that reads only the newest rows starts its next scan
    there, so the BMS-finished rule still sees the draw that came before a
    long, slow top-off, as a scan of the whole history does."""
    current = [(start, end) for start, end in grid_on if start <= until < end]
    if not current:
        return None
    start, end = current[-1]
    draws = [float(row[0]) for row in minutes
             if start <= float(row[0]) < end and (_number(row[2]) or 0.0) >= BMS_DRAW_W]
    return max(draws) if draws else None


def charger_idle_since(minutes: Sequence[tuple[float, float | None, float | None]],
                       since_ts: float) -> float | None:
    """Start of the stretch, up to the last minute, in which the battery has
    stopped taking charge from the grid: main at 99% or more and under 50 W
    in all, after a minute (since `since_ts`, the run charging) in which it
    took BMS_DRAW_W or more. None when the latest minute is not like that.

    `minutes` are (bucket_ts, main_pct, input_w) rows of a run that is
    charging (not on hold): the BMS-finished rule without the packs, for
    when the pack readings have stopped (see decide's `packs_quiet_since`)."""
    rows = sorted((float(ts), _number(main), _number(input_w)) for ts, main, input_w in minutes
                  if _number(ts) is not None and float(ts) >= since_ts)
    start: float | None = None
    i = len(rows) - 1
    while i >= 0:                       # the idle stretch, newest first, minute after minute
        ts, main, input_w = rows[i]
        idle = (main is not None and main >= BMS_DONE_PCT
                and input_w is not None and input_w < BMS_DONE_W)
        if not idle or (start is not None and start - ts > 120):
            break
        start = ts
        i -= 1
    if start is None:
        return None
    drew = any(input_w is not None and input_w >= BMS_DRAW_W for _ts, _main, input_w in rows[:i + 1])
    return start if drew else None


def episodes(moments: Iterable[int], gap_s: int = EPISODE_GAP_S) -> list[tuple[int, int]]:
    """Full moments grouped into full charges: (first moment, last moment)."""
    return add_moments([], moments, gap_s)


def add_moments(found: Iterable[tuple[int, int]], moments: Iterable[int],
                gap_s: int = EPISODE_GAP_S) -> list[tuple[int, int]]:
    """Full charges already known, with newly found full moments added."""
    spans = sorted([list(span) for span in found] + [[ts, ts] for ts in set(moments)])
    out: list[list[int]] = []
    for start, end in spans:
        if out and start - out[-1][1] <= gap_s:
            out[-1][1] = max(out[-1][1], end)
        else:
            out.append([start, end])
    return [(start, end) for start, end in out]


# ---------- due ----------
def add_months(ts: float, months: int, tz: tzinfo) -> float:
    """The same local wall-clock time `months` calendar months later.

    A day the target month does not have becomes its last day (Jan 31 + 1
    month = Feb 28 or 29). With a real time zone the result follows daylight
    saving: Oct 16 15:29 PDT + 3 months is Jan 16 15:29 PST."""
    local = datetime.fromtimestamp(ts, tz)
    years, month0 = divmod(local.month - 1 + int(months), 12)
    year, month = local.year + years, month0 + 1
    day = min(local.day, calendar.monthrange(year, month)[1])
    wall = datetime(year, month, day, local.hour, local.minute, local.second,
                    local.microsecond, tzinfo=tz)
    return wall.timestamp()


def due_info(*, enabled: bool, every_months: int, last_full_ts: float | None,
             failed_ts: float | None, now: float, tz: tzinfo) -> dict[str, Any]:
    """When the next full charge is due and whether it is due now.

    No full charge in history means due at once. A failed attempt with no
    full charge since moves the due date to RETRY_AFTER_S after it."""
    base = add_months(last_full_ts, every_months, tz) if last_full_ts is not None else None
    retry = (failed_ts + RETRY_AFTER_S
             if failed_ts is not None and (last_full_ts is None or failed_ts > last_full_ts) else None)
    candidates = [value for value in (base, retry) if value is not None]
    due_ts = max(candidates) if candidates else None
    return {
        "enabled": bool(enabled),
        "every_months": int(every_months),
        "last_full_ts": last_full_ts,
        "due_ts": due_ts,
        "due": bool(enabled) and (due_ts is None or now >= due_ts),
        "retry_ts": retry if retry is not None and now < retry else None,
    }


# ---------- solar first ----------
def solar_full_ts(forecast_hours: Sequence[dict[str, Any]], now: float,
                  horizon_s: float = SOLAR_HORIZON_S, hold_s: float = 0.0) -> int | None:
    """End of the first forecast interval in which the no-grid forecast reaches
    100%, within `horizon_s` of now, and stays there for `hold_s` after it
    (the sun still has to carry the BMS through its slow last percent, which
    the forecaster does not model); None when it does not."""
    points = sorted((ts, soc) for ts, soc in (
        (_number(hour.get("ts")), _number(hour.get("predicted_soc"))) for hour in forecast_hours or [])
        if ts is not None and soc is not None and ts > now)
    for i, (ts, soc) in enumerate(points):
        if ts > now + horizon_s:
            break
        if soc < FORECAST_FULL_PCT:
            continue
        if hold_s <= 0:
            return int(ts)
        for later, later_soc in points[i + 1:]:
            if later_soc < FORECAST_FULL_PCT:
                break
            if later >= ts + hold_s:
                return int(ts)
    return None


def sun_missed(sun_wait_ts: float | None, now: float, allowance_h: float) -> bool:
    """The sun was waited for (`sun_wait_ts`, the first day the forecast said it
    would fill the battery) and that day passed, top-off allowance included,
    without a full charge: the grid does it from now on."""
    return sun_wait_ts is not None and now > sun_wait_ts + max(0.0, allowance_h) * 3600.0


# ---------- how long the grid needs ----------
def stored_charge_w(power_w: float, efficiency: float, *, bypass: bool,
                    supply_limit_w: float | None, home_w: float) -> float:
    """Watts that end up stored while the grid charges, as the planner models it.

    On a bypass unit the outlet carries the home as well, so the battery gets
    what the home leaves of the supply, up to the charging power. Otherwise
    the home draws from the battery while it charges."""
    if bypass:
        battery = power_w if supply_limit_w is None else min(power_w, max(0.0, supply_limit_w - home_w))
        return max(0.0, battery) * efficiency
    net = power_w - home_w
    return net * efficiency if net > 0 else 0.0


def hours_needed(soc_pct: float, capacity_wh: float, stored_w: float,
                 allowance_h: float) -> float | None:
    """Hours of grid charging from `soc_pct` to 100%, BMS top-off included;
    None when charging cannot gain anything."""
    if stored_w <= 0 or capacity_wh <= 0:
        return None
    missing_wh = max(0.0, FULL_PCT - soc_pct) / 100.0 * capacity_wh
    return missing_wh / stored_w + max(0.0, allowance_h)


def top_off_allowance_h(rows: Sequence[dict[str, Any]], *, full_ts: float,
                        capacity_wh: float, stored_w: float) -> float | None:
    """Extra hours the last grid full charge took from 95% to full, beyond the
    steady rate; None when that charge cannot tell (solar in it, gaps, or it
    did not start from below 95% on the grid).

    `rows` are minute rows before `full_ts` with ts, soc (system SOC),
    ac_input_w and solar_w."""
    if stored_w <= 0 or capacity_wh <= 0:
        return None
    approach = sorted((r for r in rows if _number(r.get("ts")) is not None
                       and _number(r.get("soc")) is not None and r["ts"] <= full_ts),
                      key=lambda r: r["ts"])
    below = [i for i, r in enumerate(approach) if r["soc"] < TOP_OFF_FROM_PCT]
    if not below or below[-1] + 1 >= len(approach):
        return None
    segment = approach[below[-1] + 1:]
    start = segment[0]
    times = [start["ts"], *(r["ts"] for r in segment[1:]), full_ts]
    if any(later - earlier > 900 for earlier, later in pairwise(times)):
        return None
    if (_number(start.get("ac_input_w")) or 0) <= BMS_DONE_W:
        return None                     # not charging from the grid at the crossing
    if any((_number(r.get("solar_w")) or 0) > 50 for r in segment):
        return None                     # the sun helped: not a grid measurement
    observed_h = (full_ts - start["ts"]) / 3600.0
    steady_h = (FULL_PCT - start["soc"]) / 100.0 * capacity_wh / stored_w
    return round(max(0.0, min(MAX_TOP_OFF_ALLOWANCE_H, observed_h - steady_h)), 2)


def grid_start_ts(now: float, sunrise_ts: float | None, estimate_h: float) -> float:
    """Start so the run ends at the next sunrise, or now when that has passed
    (also when the run needs longer than is left before sunrise)."""
    if sunrise_ts is None:
        return now
    return max(now, sunrise_ts - estimate_h * 3600.0)


def soc_curve(now: float, soc_pct: float, forecast_hours: Sequence[dict[str, Any]] | None):
    """SOC over time without grid charging: from `soc_pct` now, changing as
    the no-grid forecast's predicted_soc (interval ends) changes, linear in
    between and flat after its last hour. Only the forecast's changes are
    used, so a forecast made from a slightly different SOC still fits."""
    forecast: list[tuple[float, float]] = []
    for ts, soc in sorted((ts, soc) for ts, soc in (
            (_number(hour.get("ts")), _number(hour.get("predicted_soc"))) for hour in forecast_hours or [])
            if ts is not None and soc is not None and ts > now):
        if not forecast or ts > forecast[-1][0]:
            forecast.append((ts, soc))
    points = [(float(now), float(soc_pct))]
    if forecast:
        (t1, s1), (t2, s2) = forecast[0], forecast[1] if len(forecast) > 1 else forecast[0]
        slope = (s2 - s1) / (t2 - t1) if t2 > t1 else 0.0
        shift = float(soc_pct) - (s1 - slope * (t1 - now))
        points += [(ts, max(0.0, min(FULL_PCT, soc + shift))) for ts, soc in forecast]
    times = [ts for ts, _ in points]

    def at(ts: float) -> float:
        i = max(0, bisect.bisect_right(times, ts) - 1)
        if i >= len(points) - 1:
            return points[-1][1]
        (t0, s0), (t1, s1) = points[i], points[i + 1]
        return s0 + (s1 - s0) * (ts - t0) / (t1 - t0)

    return at


def planned_start(*, now: float, sunrise_ts: float | None, soc_pct: float,
                  hours_for, forecast_hours: Sequence[dict[str, Any]] | None = None,
                  step_s: float = 300.0) -> tuple[float, float | None]:
    """(start, hours the run needs from that start).

    The latest start from which a run still ends by sunrise, counting from
    the SOC the battery will have by then: while it waits the home drains
    it about as fast as the grid would fill it, so each hour of waiting adds
    about an hour to the run. Now when that start has passed (also when
    the run needs longer than is left before sunrise). `hours_for(soc)` is
    hours_needed for that SOC."""
    here = hours_for(soc_pct)
    if here is None or sunrise_ts is None or now + here * 3600.0 >= sunrise_ts:
        return now, here
    soc_at = soc_curve(now, soc_pct, forecast_hours)

    def ends_in_time(start: float) -> bool:
        hours = hours_for(soc_at(start))
        return hours is not None and start + hours * 3600.0 <= sunrise_ts

    best, candidate = now, now
    while candidate + step_s <= sunrise_ts:
        candidate += step_s
        if ends_in_time(candidate):
            best = candidate
    low, high = best, min(best + step_s, float(sunrise_ts))
    for _ in range(12):
        middle = (low + high) / 2
        low, high = (middle, high) if ends_in_time(middle) else (low, middle)
    return low, hours_for(soc_at(low))


def run_limit_s(estimate_h: float | None) -> float:
    """How long a run may charge without reaching full: 1.5x its estimate
    but at least RUN_SPARE_H more than it, and never over 36 h."""
    if estimate_h is None or estimate_h <= 0:
        return MAX_RUN_S
    return min(MAX_RUN_S, max(RUN_OVERRUN_FACTOR * estimate_h, estimate_h + RUN_SPARE_H) * 3600.0)


def run_bound_s(run: dict[str, Any]) -> float:
    """Seconds of charging a run may take without reaching full: run_limit_s
    of its estimate, or more once a hold that drained the battery has grown
    it (`bound_s`, see rebased_after_hold)."""
    bound = _number(run.get("bound_s"))
    return bound if bound is not None else run_limit_s(_number(run.get("estimate_h")))


def run_charging_s(run: dict[str, Any], now: float) -> float:
    """Seconds a run has been charging: since it started, less time on hold."""
    held = _number(run.get("held_s")) or 0.0
    since = _number(run.get("held_since"))
    if since is not None:
        held += max(0.0, now - since)
    return now - float(run["started_ts"]) - held


def with_hold(run: dict[str, Any], now: float, hold: bool) -> dict[str, Any]:
    """The run with a hold's start or end recorded (unchanged otherwise).
    The end also stamps `resumed_ts`, from which charging is watched again."""
    since = _number(run.get("held_since"))
    if hold and since is None:
        return {**run, "held_since": now}
    if not hold and since is not None:
        return {**run, "held_s": (_number(run.get("held_s")) or 0.0) + max(0.0, now - since),
                "held_since": None, "resumed_ts": now}
    return run


def held_with_need(run: dict[str, Any], need_h: float | None) -> dict[str, Any]:
    """A run on hold, with the hours it needed to reach full when the hold
    began (`held_need_h`, recorded once per hold; at the first tick that
    knows it, should the hold's first tick not)."""
    if need_h is None or _number(run.get("held_need_h")) is not None:
        return run
    return {**run, "held_need_h": round(need_h, 3)}


def rebased_after_hold(run: dict[str, Any], need_h: float | None) -> dict[str, Any]:
    """A run whose hold has just ended, with its safety bound grown by what
    the hold cost: the home drained the battery meanwhile (a two-day manual
    hold empties it), so the run may charge RUN_OVERRUN_FACTOR times the
    extra hours it now needs (`need_h` against `held_need_h`) longer, past
    MAX_RUN_S if it must. A hold that drained nothing adds nothing, so holds
    that keep coming never keep a run that cannot reach full going."""
    before = _number(run.get("held_need_h"))
    rest = {key: value for key, value in run.items() if key != "held_need_h"}
    if need_h is None or before is None:
        return rest
    grown = max(0.0, need_h - before) * RUN_OVERRUN_FACTOR * 3600.0
    return {**rest, "bound_s": round(run_bound_s(run) + grown, 1), "need_after_hold_h": round(need_h, 2)}


def reached_full(run: dict[str, Any] | None, last_full_ts: float | None) -> bool:
    """The run's battery has been full since it started."""
    return run is not None and last_full_ts is not None and last_full_ts >= float(run["started_ts"])


def no_grid_hold_ends_ts(due_since: float | None, now: float, every_months: int, hold_days: float,
                         tz: tzinfo) -> float | None:
    """When the car hold of the current due period ends where no grid run can
    happen: `hold_days` after the period began. A period lasts
    `every_months`; one that passes without a full charge starts the next."""
    if due_since is None:
        return None
    start = float(due_since)
    for _ in range(1200):
        following = add_months(start, every_months, tz)
        if following > now or following <= start:
            break
        start = following
    return start + max(0.0, float(hold_days)) * 86400.0


# ---------- the decision ----------
def _day(ts: float, tz: tzinfo) -> str:
    return datetime.fromtimestamp(ts, tz).strftime("%A")


def _date(ts: float, tz: tzinfo) -> str:
    local = datetime.fromtimestamp(ts, tz)
    return f"{local.strftime('%b')} {local.day}"


def _clock(ts: float, tz: tzinfo) -> str:
    local = datetime.fromtimestamp(ts, tz)
    hour = local.hour % 12 or 12
    suffix = "AM" if local.hour < 12 else "PM"
    return f"{hour} {suffix}" if local.minute == 0 else f"{hour}:{local.minute:02d} {suffix}"


def _hours_text(hours: float) -> str:
    return f"{hours:.0f} h" if hours >= 10 else f"{hours:.1f} h"


def _base(info: dict[str, Any], failed_ts: float | None) -> dict[str, Any]:
    return {
        **{key: info[key] for key in ("enabled", "every_months", "last_full_ts", "due_ts", "due")},
        "state": "idle", "starts_ts": None, "estimate_h": None, "reason": "",
        "sun_ts": None, "failed_ts": failed_ts if info["retry_ts"] else None,
        "stopping": False, "car_released": False, "paused": False, "dry_run": False,
        "plug_left_on": False, "plug_off_unconfirmed": False,
    }


NO_GRID_REASON = "full charge due: grid charging is not on, so it waits for the sun"
CAR_RELEASED_REASON = "full charge due: grid charging is off, so the car is charging again"
HOLD_CAR_RELEASED_REASON = "full charge due: grid charging is on hold, so the car is charging again"
PAUSED_REASON = "full charge paused by the hold; it carries on when the hold ends"
DRY_RUN_NOTE = " (test mode: nothing is switched)"
PACKS_MISSING_TITLE = "Full charge stopped: 100% could not be confirmed (pack readings missing)"
NOT_FULL_TITLE = "Full charge stopped: could not reach 100%"
HANDED_OVER_NOTE = "; grid charging carries on as planned"
LEFT_ACTIVE_REASON = ("full charge ended: grid charging left automatic mode, so the full charge "
                      "switched its grid plug off")
PLUG_STILL_ON_REASON = ("full charge ended as grid charging left automatic mode, but the grid plug did "
                        "not switch off: it is still on, so car charging waits until it is off")


def _no_grid(out: dict[str, Any], now: float, car_hold_ends_ts: float | None,
             reason: str = NO_GRID_REASON) -> dict[str, Any]:
    """Due with no grid run possible: wait for the sun, holding the car only
    until `car_hold_ends_ts`."""
    released = car_hold_ends_ts is not None and now >= car_hold_ends_ts
    out.update(state="waiting_for_sun", car_released=released,
               reason=CAR_RELEASED_REASON if released else reason)
    return out


def handed_over(run: dict[str, Any] | None) -> bool:
    return run is not None and _number(run.get("handed_over_ts")) is not None


def off_pending_since(run: dict[str, Any] | None) -> float | None:
    """When the first OFF the plug did not confirm was sent for an ended run
    (the server stamps it); None before that."""
    return None if run is None else _number(run.get("off_pending_since"))


def gave_up(run: dict[str, Any] | None) -> bool:
    """The run has given up (`failed_ts` in it) and waits for its OFF."""
    return run is not None and _number(run.get("failed_ts")) is not None


def packs_went_quiet(reason: str | None) -> bool:
    """A failure (or its retry wording) that is about pack readings that
    stopped, not a battery that could not reach 100%."""
    return bool(reason) and ("packs have not reported" in reason or "pack readings missing" in reason)


def failure_title(reason: str | None) -> str:
    """The Activity and alert title of a failed full charge, truthfully."""
    return PACKS_MISSING_TITLE if packs_went_quiet(reason) else NOT_FULL_TITLE


def _retry_reason(retry_ts: float, tz: tzinfo, failed_reason: str | None) -> str:
    """While a failed attempt waits to be retried: what happened, truthfully
    (pack readings missing is not "could not reach 100%")."""
    if packs_went_quiet(failed_reason):
        return f"full charge could not confirm 100% (pack readings missing); trying again on {_date(retry_ts, tz)}"
    return f"full charge could not reach 100%; trying again on {_date(retry_ts, tz)}"


def _stop_reason(*, now: float, tz: tzinfo, charged_s: float, packs_quiet_since: float | None,
                 idle: bool) -> str:
    retry = _date(now + RETRY_AFTER_S, tz)
    if packs_quiet_since is not None:
        quiet = f"the packs have not reported since {_clock(packs_quiet_since, tz)}"
        if idle:
            return (f"full charge stopped: the battery stopped taking charge, but {quiet}, so 100% "
                    f"could not be confirmed; trying again on {retry}")
        return (f"full charge stopped: {quiet}, so 100% could not be confirmed in "
                f"{_hours_text(charged_s / 3600)} of charging; trying again on {retry}")
    return (f"full charge stopped: could not reach 100% in {_hours_text(charged_s / 3600)} of "
            f"charging; trying again on {retry}")


def decide(*, now: float, tz: tzinfo, enabled: bool, every_months: int,
           last_full_ts: float | None, failed_ts: float | None,
           run: dict[str, Any] | None, soc_pct: float | None, capacity_wh: float | None,
           stored_w: float, allowance_h: float, sunrise_ts: float | None,
           solar_ts: int | None, ceiling_pct: float | None, grid_available: bool,
           planner_on: bool = False, pause_until: float | None = None,
           hold: bool = False, forecast_hours: Sequence[dict[str, Any]] | None = None,
           sun_was_missed: bool = False, car_hold_ends_ts: float | None = None,
           planner_wants: bool = False, dry_run: bool = False,
           packs_quiet_since: float | None = None,
           charger_idle_since: float | None = None,
           failed_reason: str | None = None) -> dict[str, Any]:
    """What the full charge needs now.

    Returns the status shown everywhere (`state` is one of STATES) plus:
      action: "on" when the full charge has the plug (one run until full),
              "off" when it stops or pauses a run, None to leave the plug
              to the normal planner.
      run:    the run in progress after this decision (None when there is none).
      event:  "started", "completed", "failed" or "handed_over" when this
              decision starts a run, switches the plug off at full, gives
              the run up (switching the plug off), or gives it up while the
              planner wants to charge (the plug stays on: one run, never
              off and on again minutes apart). An ended run stays
              (`stopping`, the car still held) until the caller has an OFF
              confirmed and clears it; the OFF is sent again until then.

    `planner_on` (the planner is charging or wants to) starts a due grid run
    at once, so two charges never sit minutes apart; `planner_wants` (the
    planner's own plan is ON now) hands the plug over when a run gives up.
    `pause_until` (an hour after the plug was last switched off) holds a new
    start back so no pause is shorter than an hour. `hold` (laundry or
    manual) pauses a run without ending it; its time does not count toward
    the safety bound, and when it ends the bound grows by what the hold
    drained (rebased_after_hold). `forecast_hours` (the no-grid
    forecast) gives the SOC the battery will have when a scheduled run
    starts. `sun_was_missed`: the sun was waited for once this due period
    and did not finish it. `grid_available` is False when no grid run can
    happen (grid charging off, no plug); the car is then held only until
    `car_hold_ends_ts`, which a long manual hold also sets. `dry_run` (test
    mode) works out what it would do and does nothing: no run, no plug, no
    car hold. `packs_quiet_since` (the last pack reading, when the packs
    stopped reporting during a run) and `charger_idle_since` (see
    charger_idle_since) end a run that cannot confirm 100% once the battery
    has stopped taking charge, with a reason that says so. `failed_reason`
    is the last failed attempt's, for the wording while it waits.
    """
    info = due_info(enabled=enabled, every_months=every_months, last_full_ts=last_full_ts,
                    failed_ts=failed_ts, now=now, tz=tz)
    out = {**_base(info, failed_ts), "action": None, "run": None, "event": None}
    if not enabled:
        out["reason"] = "full charge off"
        return out
    if handed_over(run):
        # Given up while the planner wanted to charge: the planner has the
        # plug; the car waits until it is off.
        out.update(state="could_not_finish", stopping=True, run=run,
                   reason=(run.get("failed_reason") or "full charge stopped") + HANDED_OVER_NOTE)
        return out
    if run is not None and reached_full(run, last_full_ts):
        out.update(action="off", run=run, event="completed", stopping=True,
                   reason="full charge done: the battery reached 100%, so grid charging stops here")
        return out
    if gave_up(run):
        failed_at = float(run["failed_ts"])
        out.update(state="could_not_finish", due=False, action="off", event="failed", run=run,
                   stopping=True, failed_ts=failed_at, due_ts=failed_at + RETRY_AFTER_S,
                   reason=run.get("failed_reason") or "full charge stopped")
        return out
    if info["retry_ts"] is not None:
        out.update(state="could_not_finish", reason=_retry_reason(info["retry_ts"], tz, failed_reason))
        return out
    if not info["due"]:
        out["reason"] = f"full charge next due {_date(info['due_ts'], tz)}"
        return out

    def hours_for(soc: float) -> float | None:
        return hours_needed(soc, capacity_wh or 0.0, stored_w, allowance_h)

    if run is not None:
        resumed = not hold and _number(run.get("held_since")) is not None
        run = with_hold(run, now, hold)
        need_now = hours_for(soc_pct) if soc_pct is not None and capacity_wh else None
        if hold:
            run = held_with_need(run, need_now)
        elif resumed:
            run = rebased_after_hold(run, need_now)
        started = float(run["started_ts"])
        estimate = _number(run.get("estimate_h"))
        charged_s = run_charging_s(run, now)
        out.update(starts_ts=started, estimate_h=estimate)
        watched_from = max(started, _number(run.get("resumed_ts")) or started)
        idle = (not hold and packs_quiet_since is not None and charger_idle_since is not None
                and charger_idle_since >= watched_from and now - charger_idle_since >= BMS_DONE_S)
        if idle or charged_s >= run_bound_s(run):
            reason = _stop_reason(now=now, tz=tz, charged_s=charged_s,
                                  packs_quiet_since=packs_quiet_since, idle=idle)
            ended = {**run, "failed_ts": now, "failed_reason": reason}
            out.update(state="could_not_finish", due=False, failed_ts=now, due_ts=now + RETRY_AFTER_S,
                       stopping=True, reason=reason)
            if planner_wants and not hold:
                out.update(event="handed_over", run={**ended, "handed_over_ts": now},
                           reason=reason + HANDED_OVER_NOTE)
            else:
                out.update(event="failed", action="off", run=ended)
            return out
        out.update(state="charging", run=run)
        if hold:
            released = car_hold_ends_ts is not None and now >= car_hold_ends_ts
            out.update(action="off", paused=True, car_released=released,
                       reason=HOLD_CAR_RELEASED_REASON if released else PAUSED_REASON)
        else:
            out.update(action="on", reason=(
                "full charge: charging to 100% to balance the packs, one run until the battery is full"
                + (f" (started {_clock(started, tz)}, about {_hours_text(estimate)})" if estimate else "")))
        return out
    # A learned ceiling below 100% is what an imbalance teaches the
    # forecaster: the sun is not trusted to finish, the grid does it.
    low_ceiling = ceiling_pct is not None and ceiling_pct < FULL_PCT - 0.5
    if solar_ts is not None and not low_ceiling and not sun_was_missed:
        out.update(state="waiting_for_sun", sun_ts=solar_ts,
                   reason=f"full charge due: waiting for the sun on {_day(solar_ts, tz)}")
        if dry_run:
            out.update(dry_run=True, reason=out["reason"] + DRY_RUN_NOTE)
        elif not grid_available:
            out["car_released"] = car_hold_ends_ts is not None and now >= car_hold_ends_ts
            if out["car_released"]:
                out["reason"] = CAR_RELEASED_REASON
        return out
    if dry_run and (soc_pct is None or not capacity_wh):
        out.update(state="scheduled", dry_run=True,
                   reason="full charge due: the start time is worked out at the next plan check" + DRY_RUN_NOTE)
        return out
    if not dry_run and (not grid_available or soc_pct is None or not capacity_wh):
        return _no_grid(out, now, car_hold_ends_ts)
    if hours_for(soc_pct) is None:
        out.update(state="could_not_finish", dry_run=dry_run,
                   reason="full charge cannot reach 100%: the grid charge does not exceed what the home uses")
        return out
    if planner_on:
        start, estimate = now, hours_for(soc_pct)
    else:
        start, estimate = planned_start(now=now, sunrise_ts=sunrise_ts, soc_pct=soc_pct,
                                        hours_for=hours_for, forecast_hours=forecast_hours)
        if pause_until is not None and pause_until > start:
            start = pause_until
            estimate = hours_for(soc_curve(now, soc_pct, forecast_hours)(start))
    estimate = round(float(estimate if estimate is not None else hours_for(soc_pct)), 2)
    why = (f"; the battery has been topping out at {ceiling_pct:.0f}%, so the grid does it"
           if low_ceiling and solar_ts is not None else "")
    out["estimate_h"] = estimate
    if dry_run:
        out.update(state="scheduled", starts_ts=max(start, now), dry_run=True, reason=(
            f"full charge due: would charge to 100% from {_clock(max(start, now), tz)}, "
            f"about {_hours_text(estimate)}{why}{DRY_RUN_NOTE}"))
        return out
    if start <= now and not hold:
        new_run = {"started_ts": now, "estimate_h": estimate, "start_soc_pct": soc_pct}
        out.update(state="charging", starts_ts=now, action="on", run=new_run, event="started",
                   reason=(f"full charge: charging to 100% to balance the packs, one run until the "
                           f"battery is full (about {_hours_text(estimate)}){why}"))
        return out
    out.update(state="scheduled", starts_ts=max(start, now), reason=(
        f"full charge due: charging to 100% from {_clock(max(start, now), tz)}, "
        f"about {_hours_text(estimate)}" + ("; waiting for the hold to end" if start <= now else "") + why))
    if start <= now and car_hold_ends_ts is not None and now >= car_hold_ends_ts:
        out.update(car_released=True, reason=HOLD_CAR_RELEASED_REASON)
    return out


def standing(*, now: float, tz: tzinfo, enabled: bool, every_months: int,
             last_full_ts: float | None, failed_ts: float | None, run: dict[str, Any] | None,
             planned: dict[str, Any] | None, grid_available: bool,
             car_hold_ends_ts: float | None = None, dry_run: bool = False,
             failed_reason: str | None = None,
             plug_left_on_until: float | None = None,
             plug_off_unconfirmed: bool = False) -> dict[str, Any]:
    """The status without a forecast: for the car hold, the pages and alerts.

    `planned` is the latest `decide` result for this device (with
    `planned_at`); it supplies the state of a due full charge (waiting for
    the sun, scheduled, not possible) while it is current: made in the last
    PLAN_FRESH_S while the same due date applied. `plug_left_on_until`: a run
    was cut short (grid charging switched to test mode or off, or its plug
    removed) while the grid plug's last executed command was ON; until then
    (a week at most) the car waits as for a run stopping (`plug_left_on`),
    test mode included, since the plug may still be charging.
    `plug_off_unconfirmed`: grid charging left automatic mode during the
    full charge's own run, and the one OFF that ended it was not confirmed
    (or had no plug to go to) while the last executed command is ON: the
    car waits for as long as that is so (`plug_left_on` too), with no week's
    limit; the "Grid plug did not switch off" alert tells the owner."""
    info = due_info(enabled=enabled, every_months=every_months, last_full_ts=last_full_ts,
                    failed_ts=failed_ts, now=now, tz=tz)
    out = _base(info, failed_ts)
    fresh = bool(planned and planned.get("due") and planned.get("due_ts") == info["due_ts"]
                 and 0 <= now - (_number(planned.get("planned_at")) or -math.inf) <= PLAN_FRESH_S)
    if not enabled:
        out["reason"] = "full charge off"
    elif handed_over(run):
        out.update(state="could_not_finish", stopping=True,
                   reason=(run.get("failed_reason") or "full charge stopped") + HANDED_OVER_NOTE)
    elif run is not None and reached_full(run, last_full_ts):
        # Full, and the plug is being switched off: the car waits for that.
        out.update(stopping=True, reason="full charge done: the battery reached 100%; grid charging is switching off")
    elif gave_up(run):
        failed_at = float(run["failed_ts"])
        out.update(state="could_not_finish", due=False, stopping=True, failed_ts=failed_at,
                   due_ts=failed_at + RETRY_AFTER_S, reason=run.get("failed_reason") or "full charge stopped")
    elif info["retry_ts"] is not None:
        out.update(state="could_not_finish", reason=_retry_reason(info["retry_ts"], tz, failed_reason))
    elif not info["due"]:
        out["reason"] = f"full charge next due {_date(info['due_ts'], tz)}"
    elif run is not None:
        estimate = _number(run.get("estimate_h"))
        paused = _number(run.get("held_since")) is not None
        released = paused and car_hold_ends_ts is not None and now >= car_hold_ends_ts
        out.update(state="charging", starts_ts=float(run["started_ts"]), estimate_h=estimate,
                   paused=paused, car_released=released,
                   reason=(HOLD_CAR_RELEASED_REASON if released else PAUSED_REASON if paused
                           else "full charge: charging to 100% to balance the packs"))
    elif dry_run:
        if fresh and planned.get("state") in ("waiting_for_sun", "scheduled", "could_not_finish"):
            out.update({key: planned.get(key) for key in ("state", "starts_ts", "estimate_h", "reason", "sun_ts")})
        else:
            out.update(state="scheduled",
                       reason="full charge due: the start time is worked out at the next plan check" + DRY_RUN_NOTE)
        out["dry_run"] = True
    elif not grid_available:
        sun = planned.get("sun_ts") if fresh and planned.get("state") == "waiting_for_sun" else None
        if sun:
            out.update(sun_ts=sun)
        _no_grid(out, now, car_hold_ends_ts,
                 f"full charge due: waiting for the sun on {_day(sun, tz)}" if sun else NO_GRID_REASON)
    elif fresh and planned.get("state") in ("waiting_for_sun", "scheduled", "could_not_finish"):
        out.update({key: planned.get(key) for key in ("state", "starts_ts", "estimate_h", "reason", "sun_ts")})
        if (out["state"] == "scheduled" and car_hold_ends_ts is not None and now >= car_hold_ends_ts
                and planned.get("car_released")):
            out.update(car_released=True, reason=HOLD_CAR_RELEASED_REASON)
    else:
        out.update(state="scheduled", reason="full charge due: the start time is worked out at the next plan check")
    if enabled and plug_off_unconfirmed:
        out.update(stopping=True, plug_left_on=True, plug_off_unconfirmed=True, car_released=False,
                   reason=PLUG_STILL_ON_REASON)
    elif enabled and plug_left_on_until is not None and now < plug_left_on_until:
        out.update(stopping=True, plug_left_on=True, car_released=False, reason=(
            "full charge cut short with the grid plug on; car charging waits until automatic grid "
            f"charging switches the plug off, or until {_date(plug_left_on_until, tz)}"))
    return out


def holds_car(status: dict[str, Any] | None) -> bool:
    """Car charging from excess solar waits while a full charge is due or
    running, and until the plug is off after it (`stopping`); not once a
    due period without a grid run (or under a long manual hold) has used its
    days (`car_released`), and in test mode (`dry_run`) only while a run cut
    short may have left the grid plug on (`plug_left_on`)."""
    if not status:
        return False
    if status.get("plug_left_on"):
        return True
    if status.get("dry_run"):
        return False
    if status.get("stopping"):
        return True
    return bool(status.get("enabled") and status.get("due") and not status.get("car_released")
                and status.get("state") in ("waiting_for_sun", "scheduled", "charging"))


PUBLIC_KEYS = ("enabled", "every_months", "last_full_ts", "due_ts", "due", "state", "starts_ts",
               "estimate_h", "reason", "sun_ts", "failed_ts", "completed_ts", "car_released",
               "stopping", "paused", "dry_run", "plug_left_on", "plug_off_unconfirmed")


def public(status: dict[str, Any]) -> dict[str, Any]:
    """The fields the pages and the API show."""
    return {key: status.get(key) for key in PUBLIC_KEYS}


def fixed_zone(offset_seconds: int | None) -> tzinfo:
    return timezone(timedelta(seconds=int(offset_seconds or 0)))


# ---------- the state file: the run in progress and the last failure ----------
_lock = threading.Lock()


def _state_file() -> str:
    return os.environ.get("JACKERY_FULL_CHARGE_STATE_FILE", "/data/full_charge_state.json")


def _read_all() -> dict[str, Any]:
    try:
        with open(_state_file()) as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _normal(entry: Any) -> dict[str, Any]:
    entry = entry if isinstance(entry, dict) else {}
    run = entry.get("run")
    if not (isinstance(run, dict) and _number(run.get("started_ts")) is not None):
        run = None
    return {
        "run": run,
        "failed_ts": _number(entry.get("failed_ts")),
        "failed_reason": entry.get("failed_reason") if isinstance(entry.get("failed_reason"), str) else None,
        "ended_ts": _number(entry.get("ended_ts")),
        "completed_ts": _number(entry.get("completed_ts")),
        "due_since": _number(entry.get("due_since")),
        "sun_wait_ts": _number(entry.get("sun_wait_ts")),
        "plug_left_on_ts": _number(entry.get("plug_left_on_ts")),
        "plug_off_unconfirmed_ts": _number(entry.get("plug_off_unconfirmed_ts")),
    }


def load_state(device_sn: str) -> dict[str, Any]:
    with _lock:
        return _normal(_read_all().get(device_sn))


def save_state(device_sn: str, entry: dict[str, Any]) -> None:
    update_state(device_sn, entry)


def update_state(device_sn: str, changes: dict[str, Any] | None = None, *,
                 clear_run_started: float | None = None,
                 mutate: Callable[[dict[str, Any]], dict[str, Any]] | None = None) -> dict[str, Any]:
    """Change some fields of a device's entry in one locked read-modify-write,
    so the planner tick and the pages never undo each other's changes.

    `mutate(entry)` works further changes out from the entry as it is stored
    now, under the same lock (a change decided from an older read could undo
    one made meanwhile); nothing is written when there are no changes.
    With `clear_run_started`, a change to "run" (clearing it, or recording a
    hold in it) only applies to the run that started then; a run started
    meanwhile, or none, is kept. Returns the entry as stored."""
    path = _state_file()
    with _lock:
        data = _read_all()
        entry = _normal(data.get(device_sn))
        changes = dict(changes or {})
        if mutate is not None:
            changes.update(mutate(dict(entry)) or {})
            if not changes:
                return entry
        if clear_run_started is not None and "run" in changes:
            current = entry["run"]
            if current is None or current.get("started_ts") != clear_run_started:
                if current is not None or changes["run"] is not None:
                    changes.pop("run")
                    changes.pop("ended_ts", None)
        entry.update(changes)
        data[device_sn] = entry
        try:
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            tmp = path + ".tmp"
            with open(tmp, "w") as handle:
                json.dump(data, handle, indent=2, sort_keys=True)
            os.replace(tmp, path)
        except OSError as error:
            log.warning("full charge state not saved: %s", error)
        return entry
